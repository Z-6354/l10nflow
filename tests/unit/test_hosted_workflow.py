import os
import subprocess
import sys
from types import SimpleNamespace

import pytest
import yaml

from l10n_platform.adapters.github.build_repository import PREVIOUS_DISPATCH_BLOBS
from l10n_platform.adapters.github.trusted_hosted_workflow import (
    BUILD_ARCHES,
    BUILD_KINDS,
    WORKFLOWS,
    output_name,
)
from l10n_platform.application.windows_build import build_update_inputs
from l10n_platform.policies import RELEASE
from l10n_platform.release.service import initialize_signing_key


def test_hosted_platforms_rebuild_snapshots_before_read_only_builds():
    assert set(WORKFLOWS) == {"web", "windows", "linux", "android"}
    for workflow in WORKFLOWS.values():
        document = yaml.load(workflow, Loader=yaml.BaseLoader)
        inputs = document["on"]["workflow_dispatch"]["inputs"]
        assert inputs["patch_lock"]["default"] == ""
        jobs = document["jobs"]
        assert document["permissions"] == {"contents": "read"}
        assert jobs["snapshot"]["permissions"] == {"contents": "write"}
        assert jobs["build"]["needs"] == "snapshot"
        assert "permissions" not in jobs["build"]
        assert "SNAPSHOT_TOKEN" not in str(jobs["build"])


def test_android_hosted_workflow_is_pinned_and_uses_apk_validation():
    workflow = WORKFLOWS["android"]
    assert "ubuntu-24.04" in workflow
    assert "timeout-minutes: 90" in workflow
    assert "timeout-minutes: 45" in WORKFLOWS["web"]
    assert "timeout-minutes: 45" in WORKFLOWS["linux"]
    assert "java-version: '21'" in workflow
    assert "pnpm exec expo prebuild --platform android --no-install" in workflow
    assert "corepack pnpm install" not in workflow
    assert "setup-android@v3" not in workflow
    assert "build-tools;37.0.0" in workflow
    assert "--no-daemon" in workflow
    assert "build-tools" in workflow
    assert "apksigner verify" in workflow
    assert "-PreactNativeArchitectures=arm64-v8a" in workflow
    assert "${{ inputs.r2_upload_ticket == '' || inputs.r2_callback_url == '' }}" in workflow
    assert "${{ inputs.r2_upload_ticket != '' && inputs.r2_callback_url != '' }}" in workflow
    assert "8d26db921c052c99a2c2e31f807085c73e68352d" in PREVIOUS_DISPATCH_BLOBS
    assert "c2995a5adcf35e3675508ff9309aca367b926449" in PREVIOUS_DISPATCH_BLOBS
    assert BUILD_ARCHES["android"] == "arm64-v8a"
    assert BUILD_KINDS["android"] == "installer"
    assert output_name("android", "1.0.1") == "app-release.apk"


@pytest.mark.parametrize("platform", ["windows", "linux"])
def test_hosted_desktop_injects_generic_feed_into_packager(platform, tmp_path):
    document = yaml.load(WORKFLOWS[platform], Loader=yaml.BaseLoader)
    step = next(
        step
        for step in document["jobs"]["build"]["steps"]
        if "L10NFLOW_UPDATE_URL" in step.get("env", {})
    )
    assert step["env"]["L10NFLOW_UPDATE_URL"] == "${{ inputs.update_url }}"
    run = step["run"]
    if platform == "windows":
        script = run.split("@'\n", 1)[1].split("\n'@ | python -I -", 1)[0]
    else:
        script = run.split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    path = tmp_path / "scripts/build-desktop-artifact.ts"
    path.parent.mkdir()
    unrelated = 'const repo = "https://github.com/upstream/project";'
    path.write_text(
        unrelated + "\nconst publishConfig = yield* resolveGitHubPublishConfig(updateChannel);\n"
    )
    inputs = build_update_inputs(
        SimpleNamespace(public_base_url="https://l10n.example/base/"),
        platform,
        "my-app",
        "project-id",
        "1.0.2",
    )
    url = f"https://l10n.example/base/api/public/v1/projects/my-app/updates/{platform}"
    assert inputs == {"update_url": url}
    env = {**os.environ, "L10NFLOW_UPDATE_URL": url}
    subprocess.run([sys.executable, "-I", "-c", script], cwd=tmp_path, env=env, check=True)
    assert path.read_text() == (
        unrelated
        + '\nconst publishConfig = { provider: "generic" as const, '
        + f'url: "{url}", channel: "latest" }};\n'
    )


def test_android_workflow_executes_native_patch_after_prebuild(tmp_path):
    document = yaml.load(WORKFLOWS["android"], Loader=yaml.BaseLoader)
    step = next(
        step
        for step in document["jobs"]["build"]["steps"]
        if step.get("name") == "Build signed Android APK"
    )
    assert step["env"]["T3CODE_MOBILE_UPDATES_ENABLED"] == "0"
    assert step["env"]["T3CODE_MOBILE_VERSION"] == "${{ inputs.installer_version }}"
    for suffix in ("url", "public_key", "project_id"):
        assert (
            step["env"]["L10NFLOW_UPDATE_" + suffix.upper()]
            == "${{ inputs.update_" + suffix + " }}"
        )
    prebuild, body = step["run"].split("<<'PY'\n", 1)
    script, gradle = body.split("\nPY\n", 1)
    assert "pnpm exec expo prebuild --platform android" in prebuild
    assert "./gradlew :app:assembleRelease" in gradle
    manifest = tmp_path / "android/app/src/main/AndroidManifest.xml"
    manifest.parent.mkdir(parents=True)
    manifest.write_text("""<manifest xmlns:android="http://schemas.android.com/apk/res/android">
      <application android:label="@string/app_name">
        <meta-data android:name="expo.modules.updates.ENABLED" android:value="true"/>
        <meta-data android:name="expo.modules.updates.EXPO_UPDATE_URL" android:value="https://u.expo.dev/old"/>
        <activity android:name=".MainActivity">
          <intent-filter>
            <action android:name="android.intent.action.MAIN"/>
            <category android:name="android.intent.category.LAUNCHER"/>
          </intent-filter>
        </activity>
      </application>
    </manifest>""")
    kotlin = manifest.parent / "java/example/MainActivity.kt"
    kotlin.parent.mkdir(parents=True)
    kotlin.write_text(
        "package example\nclass MainActivity {\n"
        "  override fun onCreate(savedInstanceState: Bundle?) {\n"
        "    super.onCreate(null)\n  }\n}\n"
    )
    build = tmp_path / "android/app/build.gradle"
    build.write_text(
        'android {\n    defaultConfig {\n        versionCode 1\n        versionName "1.0"\n'
        "    }\n}\ndependencies {\n}\n"
    )
    key_file = tmp_path / "signer.pem"
    initialize_signing_key(key_file)
    policy = RELEASE.platforms["android"]
    version = f"{policy.version_series or RELEASE.version_series}.2"
    inputs = build_update_inputs(
        SimpleNamespace(public_base_url="https://l10n.example/base/", signing_key_file=key_file),
        "android",
        "my-app",
        "project-id",
        version,
    )
    url = (
        "https://l10n.example/base/api/public/v1/projects/my-app"
        f"/channels/android/{policy.channel_arch}/stable.json"
    )
    assert inputs["update_url"] == url
    assert inputs["update_public_key"].startswith("-----BEGIN PUBLIC KEY-----")
    env = {
        **os.environ,
        "BUILD_VERSION": version,
        **{"L10NFLOW_" + name.upper(): value for name, value in inputs.items()},
    }
    for _ in range(2):
        subprocess.run(
            [sys.executable, "-I", "-"], cwd=tmp_path, env=env, input=script, text=True, check=True
        )
    assert kotlin.read_text().count("L10nFlowUpdate.check(this)") == 1
    assert 'android:value="false"' in manifest.read_text()
    assert "u.expo.dev" not in manifest.read_text()
    assert 'android:authorities="${applicationId}.l10nflow.updates"' in manifest.read_text()
    assert (
        build.read_text().count('implementation("com.google.crypto.tink:tink-android:1.18.0")') == 1
    )
    assert "versionCode 2" in build.read_text()
    assert f'versionName "{version}"' in build.read_text()
    config = (manifest.parent / "res/values/l10nflow_update.xml").read_text()
    assert url in config
    assert "project-id" in config
    assert f'name="l10nflow_channel_arch" translatable="false">{policy.channel_arch}<' in config
    checker = manifest.parent / "java/com/l10nflow/update/L10nFlowUpdate.kt"
    assert 'signed.getString("arch") != context.resources.getString(arch)' in checker.read_text()
    assert inputs["update_public_key"].strip() in config
