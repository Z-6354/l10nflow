import hashlib
import json
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from l10n_platform.adapters.android_build import render_android_build
from l10n_platform.adapters.github.build_repository import REGISTER_WORKFLOW
from l10n_platform.adapters.github.trusted_hosted_workflow import render_hosted_workflow
from l10n_platform.adapters.github.trusted_snapshot import SNAPSHOT_SCRIPT
from l10n_platform.adapters.github.trusted_windows_workflow import render_workflow
from l10n_platform.adapters.updates.android_source import android_patch_script
from l10n_platform.settings import Settings
from l10n_platform.toolchains import default_toolchains

# Captured from the pre-extraction source at 2545aa4. Git uses these blob IDs in preflight.
WORKFLOW_BLOBS = {
    "windows": "02d4e19fc5084f73603e42b21a15c4a2cd0c0783",
    "linux": "14da69e0462f7002ecaf359fb83f423c32502d72",
    "web": "7ad649a3ae1d414a3130d7372b4838ab03f3388b",
    "android": "9c71af45699e3d837135e893f49118a52e92b0d4",
}


@pytest.mark.parametrize(("platform", "expected"), WORKFLOW_BLOBS.items())
def test_default_workflow_blob_matches_the_reviewed_baseline(platform, expected):
    content = render_hosted_workflow(platform, default_toolchains()).encode()
    assert hashlib.sha1(f"blob {len(content)}\0".encode() + content).hexdigest() == expected


def test_default_scripts_and_mutation_match_the_reviewed_baseline():
    windows_push = render_workflow("1.2.3", toolchains=default_toolchains())
    assert "T3CODE_DESKTOP_VERSION: '1.2.3'" in windows_push
    for content, digest in [
        (
            windows_push.replace(
                "T3CODE_DESKTOP_VERSION: '1.2.3'", "T3CODE_DESKTOP_VERSION: '__VERSION__'"
            ),
            "3ed4f9a35fdbd70ceef104c13f350dc318c4944d4a79f267458df49a19848bf0",
        ),
        (SNAPSHOT_SCRIPT, "070d947e1c94048d1a011be79fa837f3457abe090f03588b876249a17fcb780c"),
        (
            render_android_build(default_toolchains()),
            "30947e79aa56479eff19741ce92436ad7213c7883b7a4929a89c1a4803996e34",
        ),
        (REGISTER_WORKFLOW, "c9d43c2b8ac1a0291f193474a1ef32d398521a54d42deda6082ce8293dbfa904"),
    ]:
        assert hashlib.sha256(content.encode()).hexdigest() == digest


def test_toolchain_precedence_and_platform_rendering(tmp_path, monkeypatch):
    override = tmp_path / "toolchains.yaml"
    override.write_text(
        f"checkout_sha: '{'a' * 40}'\nsetup_node_sha: '{'b' * 40}'\n"
        f"upload_artifact_sha: '{'c' * 40}'\nsetup_java_ref: '{'d' * 40}'\n"
        "windows_runner: windows-2025\nhosted_runner: ubuntu-22.04\n"
        "snapshot_runner: ubuntu-24.04-arm\nwindows_timeout_minutes: 70\n"
        "snapshot_timeout_minutes: 21\nandroid_timeout_minutes: 100\n"
        "windows_node: '24.2.1'\nhosted_node: '23.1.2'\npnpm_version: '11.2.3'\n"
        "java_major: '21'\njava_distribution: zulu\nandroid_platform: android-38\n"
        "android_arch: x86_64\ntink_version: '1.19.0'\nandroid_build_tools: '38.0.0'\n"
        "android_ndk: '28.2.12345678'\nandroid_cmake: '3.31.0'\n"
        "kaggle_node: '24.21.0'\ngradle_workers: 3\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("L10NFLOW_TOOLCHAINS_CONFIG", override.name)
    monkeypatch.setenv("L10NFLOW_TOOLCHAINS__PNPM_VERSION", "12.9.1")
    toolchains = Settings(toolchains={"android_timeout_minutes": 105}, _env_file=None).toolchains
    push = render_workflow("1.2.3", toolchains=toolchains)
    dispatch = render_hosted_workflow("windows", toolchains)
    for windows in (push, dispatch):
        build = yaml.load(windows, Loader=yaml.BaseLoader)["jobs"]["build"]
        assert build["runs-on"] == "windows-2025"
        assert build["timeout-minutes"] == "70"
        assert f"actions/setup-node@{'b' * 40}" in windows
        assert f"actions/upload-artifact@{'c' * 40}" in windows
        assert "node-version: '24.2.1'" in windows
        assert "corepack pnpm@12.9.1" in windows
    assert f"actions/checkout@{'a' * 40}" in push

    workflow = render_hosted_workflow("android", toolchains)
    jobs = yaml.load(workflow, Loader=yaml.BaseLoader)["jobs"]
    assert jobs["snapshot"]["runs-on"] == "ubuntu-24.04-arm"
    assert jobs["snapshot"]["timeout-minutes"] == "21"
    assert jobs["build"]["runs-on"] == "ubuntu-22.04"
    assert jobs["build"]["timeout-minutes"] == "105"
    assert f"actions/setup-node@{'b' * 40}" in workflow
    assert f"actions/upload-artifact@{'c' * 40}" in workflow
    assert f"actions/setup-java@{'d' * 40}" in workflow
    assert "node-version: '23.1.2'" in workflow
    assert "npm install -g pnpm@12.9.1" in workflow
    assert "java-version: '21'" in workflow
    java = next(
        step
        for step in jobs["build"]["steps"]
        if step.get("uses", "").startswith("actions/setup-java@")
    )
    assert java["with"] == {"distribution": "zulu", "java-version": "21"}
    assert (
        '"platforms;android-38" "build-tools;38.0.0" "ndk;28.2.12345678" "cmake;3.31.0"' in workflow
    )
    assert "-PreactNativeArchitectures=x86_64 --no-daemon --max-workers=3" in workflow
    assert 'signed.getString("arch") != context.resources.getString(arch)' in workflow
    assert "tink-android:1.19.0" in workflow
    kaggle = render_android_build(toolchains)
    assert "v24.21.0/node-v24.21.0-linux-x64.tar.xz" in kaggle
    assert "build-tools/38.0.0/apksigner" in kaggle
    assert "-PreactNativeArchitectures=x86_64" in kaggle
    compile(kaggle, "build.py", "exec")
    compile(android_patch_script(toolchains), "patch.py", "exec")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("checkout_sha", "main"),
        ("hosted_node", "24\npermissions: write-all"),
        ("android_sdk_path", "/tmp/$(id)"),
        ("android_timeout_minutes", 0),
        ("previous_dispatch", ["0" * 40]),
    ],
)
def test_toolchain_overrides_reject_nonliteral_and_unknown_values(field, value):
    with pytest.raises(ValidationError, match=field):
        Settings(toolchains={field: value}, _env_file=None)


def test_wheel_from_sdist_can_render_from_installed_resources(tmp_path):
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is required to build the wheel and sdist")
    repo = Path(__file__).resolve().parents[2]
    dist = tmp_path / "dist"
    subprocess.run([uv, "build", "--offline", "--out-dir", dist], cwd=repo, check=True)
    (sdist,) = dist.glob("*.tar.gz")
    (wheel,) = dist.glob("*.whl")
    templates = sorted(path for path in (repo / "templates").rglob("*") if path.is_file())
    data = {
        "config/runtime.yaml": "_runtime.yaml",
        "config/toolchains.yaml": "_toolchains.yaml",
        "config/legacy-workflow-blobs.yaml": "_legacy-workflow-blobs.yaml",
        "config/windows-packager-blobs.yaml": "_windows-packager-blobs.yaml",
        **{
            path.relative_to(repo).as_posix(): f"_{path.relative_to(repo).as_posix()}"
            for path in templates
        },
    }
    with tarfile.open(sdist) as tar, zipfile.ZipFile(wheel) as archive:
        prefix = tar.getnames()[0].split("/", 1)[0]
        for source, packaged in data.items():
            expected = (repo / source).read_bytes()
            assert tar.extractfile(f"{prefix}/{source}").read() == expected
            assert archive.read(f"l10n_platform/{packaged}") == expected
        archive.extractall(tmp_path / "installed")
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            """
import hashlib
import json
import sys
from importlib.resources import files
from pathlib import Path
sys.path.insert(0, str(Path('installed').resolve()))
from l10n_platform.adapters.github.build_repository import TRUSTED_WORKFLOWS, REGISTER_WORKFLOW
from l10n_platform.settings import Settings
for packaged, digest in json.loads(sys.argv[2]).items():
    resource = files('l10n_platform').joinpath(*packaged.split('/'))
    assert hashlib.sha256(resource.read_bytes()).hexdigest() == digest, packaged
for path, template in TRUSTED_WORKFLOWS.items():
    platform = path.rsplit('l10nflow-', 1)[-1].split('.')[0]
    data = template.encode()
    blob = hashlib.sha1(f"blob {len(data)}\\0".encode() + data).hexdigest()
    assert blob == json.loads(sys.argv[1])[platform]
assert Settings(_env_file=None).toolchains.android_arch == 'arm64-v8a'
assert 'mutation RegisterWorkflow' in REGISTER_WORKFLOW
""",
            json.dumps(WORKFLOW_BLOBS),
            json.dumps(
                {
                    path: hashlib.sha256((repo / source).read_bytes()).hexdigest()
                    for source, path in data.items()
                }
            ),
        ],
        cwd=tmp_path,
        check=True,
    )

    # Replace an entry in the isolated installed resource, then import in a fresh process.
    allowlist = tmp_path / "installed/l10n_platform/_legacy-workflow-blobs.yaml"
    entries = yaml.safe_load(allowlist.read_text(encoding="utf-8"))
    previous = entries["windows"][0]
    replacement = "e" * 40
    entries["windows"][0] = replacement
    allowlist.write_text(yaml.safe_dump(entries), encoding="utf-8")
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            """
import sys
from pathlib import Path
from unittest.mock import Mock
sys.path.insert(0, str(Path('installed').resolve()))
from l10n_platform.adapters.github.build_repository import check_build_repository, WORKFLOW_PATH
from l10n_platform.domain.errors import DomainError
from l10n_platform.settings import Settings

def check(blob):
    client = Mock()
    client.json.side_effect = [
        {'id': 23, 'full_name': 'owner/builds', 'private': True, 'archived': False,
         'disabled': False, 'default_branch': 'main'},
        {'sha': 'a' * 40},
        [{'path': WORKFLOW_PATH, 'sha': blob, 'type': 'file'}],
        {'total_count': 1, 'workflows': [{'path': WORKFLOW_PATH, 'id': 8, 'state': 'active'}]},
    ]
    return check_build_repository(client, 'owner/builds', 'fixture', repository_id=23,
                                  source_repository_ids={4}, allow_dispatch=True,
                                  settings=Settings(_env_file=None))

assert check(sys.argv[1])['dispatch_upgrade_allowed']
try:
    check(sys.argv[2])
except DomainError as exc:
    assert exc.code == 'CONFIG_BLOCKED'
else:
    raise AssertionError('Removed legacy blob was accepted')
""",
            replacement,
            previous,
        ],
        cwd=tmp_path,
        check=True,
    )
