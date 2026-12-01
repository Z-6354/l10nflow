import yaml

from l10n_platform.adapters.github.build_repository import PREVIOUS_DISPATCH_BLOBS
from l10n_platform.adapters.github.trusted_hosted_workflow import (
    BUILD_ARCHES,
    BUILD_KINDS,
    WORKFLOWS,
    output_name,
)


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
