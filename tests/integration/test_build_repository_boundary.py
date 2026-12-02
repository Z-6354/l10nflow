import base64
import hashlib
from unittest.mock import Mock

import pytest

from l10n_platform.adapters.github.build_repository import (
    REGISTER_WORKFLOW,
    check_build_repository,
    register_dispatch_workflow,
)
from l10n_platform.adapters.github.trusted_windows_workflow import DISPATCH_WORKFLOW, WORKFLOW_PATH
from l10n_platform.application import windows_build
from l10n_platform.domain.errors import DomainError
from l10n_platform.release.service import initialize_signing_key
from l10n_platform.settings import Settings


@pytest.fixture
def repository():
    client = Mock()
    info = {
        "id": 23,
        "full_name": "owner/builds",
        "private": True,
        "archived": False,
        "disabled": False,
        "default_branch": "main",
    }
    listing = {"total_count": 1, "workflows": [{"path": WORKFLOW_PATH, "id": 8, "state": "active"}]}
    client.json.side_effect = [info, {"sha": "a" * 40}, None, listing]
    return client, info, listing


def check(client, *, source_ids=(4, 5)):
    return check_build_repository(
        client, "Owner/Builds", "test-token", repository_id=23, source_repository_ids=source_ids
    )


def test_dedicated_build_repository_is_locked_to_observed_default_commit(repository):
    client, _, _ = repository
    assert check(client) == {"repository_id": 23, "default_branch_sha": "a" * 40, "workflow_id": 8}
    assert (
        client.json.call_args_list[1].args[1] == "/repos/owner/builds/commits/refs%2Fheads%2Fmain"
    )
    assert client.json.call_args_list[2].args[1] == (
        "/repos/owner/builds/contents/.github/workflows?ref=" + "a" * 40
    )


def test_localization_mirror_is_not_a_build_repository(repository):
    client, _, _ = repository
    with pytest.raises(DomainError) as denied:
        check(client, source_ids=(23,))
    assert denied.value.code == "CONFIG_INVALID"
    client.json.assert_not_called()


@pytest.mark.parametrize("where", ["default", "registered", "public", "replaced", "candidate_main"])
def test_build_repository_rejects_untrusted_workflows_or_identity(repository, where):
    client, info, listing = repository
    if where == "default":
        client.json.side_effect = [info, {"sha": "a" * 40}, [{"name": "release.yml"}]]
    elif where == "registered":
        listing["workflows"] = [{"path": ".github/workflows/release.yml", "state": "active"}]
    elif where == "public":
        info["private"] = False
    elif where == "replaced":
        info["id"] = 99
    elif where == "candidate_main":
        info["default_branch"] = "l10nflow/candidate/example"
    with pytest.raises(DomainError) as denied:
        check(client)
    assert denied.value.code == "CONFIG_BLOCKED"


@pytest.mark.parametrize(
    "total,rows",
    [
        (0, []),
        (2, []),
        (True, [{"path": WORKFLOW_PATH, "id": 8, "state": "active"}]),
        (2, [{"path": WORKFLOW_PATH, "id": 8, "state": "active"}] * 2),
    ],
)
def test_repository_preflight_requires_a_complete_unambiguous_workflow_listing(
    repository, total, rows
):
    client, _, listing = repository
    listing.update(total_count=total, workflows=rows)
    if total == 0:
        assert check(client)["repository_id"] == 23
    else:
        with pytest.raises(DomainError) as denied:
            check(client)
        assert denied.value.code == "CONFIG_BLOCKED"
    assert (
        client.json.call_args.args[1] == "/repos/owner/builds/actions/workflows?per_page=100&page=1"
    )


def test_dispatch_bootstrap_accepts_only_its_exact_blob_and_never_overwrites(repository):
    client, info, listing = repository
    content = DISPATCH_WORKFLOW.encode()
    sha = hashlib.sha1(f"blob {len(content)}\0".encode() + content).hexdigest()
    entry = {"type": "file", "sha": sha, "path": WORKFLOW_PATH}

    def preflight(paths):
        client.json.side_effect = [info, {"sha": "a" * 40}, paths, listing]
        return check_build_repository(
            client,
            "owner/builds",
            "test-token",
            repository_id=23,
            source_repository_ids={4},
            allow_dispatch=True,
        )

    previous = {**entry, "sha": "b961ee73db54237265a7013b64afd46a9ddd99fe"}
    assert preflight([previous])["dispatch_registered"] is False
    previous["sha"] = "ffb33c3c97ff2e507a9d4ffe8fabf885442e3c41"
    assert preflight([previous])["dispatch_registered"] is False
    previous["sha"] = "8dd6604ceb533cd1e14c1dc4f01efbe038358d85"
    assert preflight([previous])["dispatch_registered"] is False
    previous["sha"] = "d4351c57ce1a69d539509011c6cea96cfd1f4d85"
    assert preflight([previous])["dispatch_upgrade_allowed"] is True
    assert DISPATCH_WORKFLOW.count("working-directory: ${{ env.L10NFLOW_BUILD_ROOT }}") == 2
    assert "Apply locked acceptance payload limit" not in DISPATCH_WORKFLOW
    assert "Set-Location -LiteralPath $root" in DISPATCH_WORKFLOW
    assert "$path = Join-Path $env:L10NFLOW_BUILD_ROOT" in DISPATCH_WORKFLOW
    assert "actions/checkout" not in DISPATCH_WORKFLOW
    assert "checkout --detach --no-recurse-submodules FETCH_HEAD" in DISPATCH_WORKFLOW
    assert DISPATCH_WORKFLOW.index("core.longpaths") < DISPATCH_WORKFLOW.index("git checkout")
    ready = preflight([entry])
    assert ready["dispatch_registered"] is True
    client.reset_mock()
    guard = Mock()
    register_dispatch_workflow(client, "owner/builds", "test-token", ready, guard=guard)
    client.json.assert_not_called()
    with pytest.raises(DomainError):
        preflight([{**entry, "sha": "b" * 40}])
    pending = preflight(None)
    assert not pending["dispatch_registered"]
    stale = {"errors": [{"type": "STALE_DATA"}], "data": {"createCommitOnBranch": None}}
    client.json.side_effect = [
        stale,
        {"data": {"createCommitOnBranch": {"commit": {"oid": "c" * 40}}}},
    ]
    with pytest.raises(DomainError) as denied:
        register_dispatch_workflow(client, "owner/builds", "test-token", pending, guard=guard)
    assert denied.value.code == "CONFIG_BLOCKED"
    assert (
        register_dispatch_workflow(client, "owner/builds", "test-token", pending, guard=guard)
        == "c" * 40
    )
    request = client.json.call_args
    assert request.args == ("POST", "/graphql", "test-token")
    mutation = request.kwargs["body"]["variables"]["input"]
    assert mutation["branch"] == {"repositoryNameWithOwner": "owner/builds", "branchName": "main"}
    assert mutation["expectedHeadOid"] == "a" * 40
    (file,) = mutation["fileChanges"]["additions"]
    assert file["path"] == WORKFLOW_PATH
    assert base64.b64decode(file["contents"]) == content
    assert guard.call_count == 4


def test_override_upgrades_a_preexisting_reviewed_workflow(repository):
    client, info, listing = repository
    settings = Settings(toolchains={"windows_runner": "windows-2025"}, _env_file=None)
    sha = "02d4e19fc5084f73603e42b21a15c4a2cd0c0783"

    def check_blob(blob):
        client.json.side_effect = [
            info,
            {"sha": "a" * 40},
            [{"type": "file", "sha": blob, "path": WORKFLOW_PATH}],
            listing,
        ]
        return check_build_repository(
            client,
            "owner/builds",
            "test-token",
            repository_id=23,
            source_repository_ids={4},
            allow_dispatch=True,
            settings=settings,
        )

    preflight = check_blob(sha)
    assert preflight["dispatch_upgrade_allowed"] and not preflight["dispatch_registered"]
    client.json.side_effect = [{"data": {"createCommitOnBranch": {"commit": {"oid": "c" * 40}}}}]
    register_dispatch_workflow(
        client, "owner/builds", "test-token", preflight, guard=Mock(), settings=settings
    )
    request = client.json.call_args.kwargs["body"]
    assert request["query"] == REGISTER_WORKFLOW
    (file,) = request["variables"]["input"]["fileChanges"]["additions"]
    content = base64.b64decode(file["contents"])
    assert b"runs-on: windows-2025" in content
    new_sha = hashlib.sha1(f"blob {len(content)}\0".encode() + content).hexdigest()
    assert check_blob(new_sha)["dispatch_registered"]
    with pytest.raises(DomainError, match="CONFIG_BLOCKED"):
        check_blob("d" * 40)


@pytest.mark.parametrize("invalid", [None, "unknown-path", "wrong-blob", "duplicate-id"])
def test_dispatch_preflight_checks_every_allowlisted_workflow(repository, invalid):
    client, info, listing = repository
    linux_path = ".github/workflows/l10nflow-linux.yml"
    workflows = {WORKFLOW_PATH: DISPATCH_WORKFLOW, linux_path: "linux template"}
    entries = []
    rows = []
    for identifier, (path, text) in enumerate(workflows.items(), start=8):
        content = text.encode()
        sha = hashlib.sha1(f"blob {len(content)}\0".encode() + content).hexdigest()
        entries.append({"path": path, "sha": sha, "type": "file"})
        rows.append({"path": path, "id": identifier, "state": "active"})
    if invalid == "unknown-path":
        entries[-1]["path"] = ".github/workflows/unknown.yml"
    elif invalid == "wrong-blob":
        entries[-1]["sha"] = entries[0]["sha"]
    elif invalid == "duplicate-id":
        rows[-1]["id"] = rows[0]["id"]
    listing.update(total_count=len(rows), workflows=rows)
    client.json.side_effect = [info, {"sha": "a" * 40}, entries, listing]

    def preflight():
        return check_build_repository(
            client,
            "owner/builds",
            "token",
            repository_id=23,
            source_repository_ids={4},
            allow_dispatch=True,
            workflow=workflows[linux_path],
            workflow_path=linux_path,
            trusted_workflows=workflows,
        )

    if invalid:
        with pytest.raises(DomainError, match="CONFIG_BLOCKED"):
            preflight()
    else:
        result = preflight()
        assert result["workflow_id"] == 9
        assert result["dispatch_registered"] is True


@pytest.mark.parametrize("wrong_path", [False, True])
@pytest.mark.parametrize(
    "blob", ["8334d2560c027919c58b89b9046cc3de67e76ce9", "608dae57784693dd89b2f03c34d0a3377156486f"]
)
@pytest.mark.parametrize("multi_platform", [False, True])
def test_previous_android_workflow_upgrades_only_for_its_platform(
    repository, wrong_path, blob, multi_platform
):
    client, info, listing = repository
    platform = "linux" if wrong_path else "android"
    target = windows_build.WindowsBuildRepository(
        "owner", "builds", 23, 24, multi_platform=multi_platform
    )
    builder = windows_build.WindowsBuild(client, Settings(), target, None, platform=platform)
    path = builder.workflow_path
    listing["workflows"][0]["path"] = path
    client.json.side_effect = [
        info,
        {"sha": "a" * 40},
        [{"path": path, "sha": blob, "type": "file"}],
        listing,
    ]

    def preflight():
        return builder._authorize({4}, Mock(), submitting=True, dispatch=True)[2]

    if wrong_path:
        with pytest.raises(DomainError, match="CONFIG_BLOCKED"):
            preflight()
    else:
        result = preflight()
        assert result["dispatch_upgrade_allowed"]
        assert not result["dispatch_registered"]


def test_android_dispatch_sends_only_public_update_config(tmp_path, monkeypatch):
    key_file = tmp_path / "release-signing.pem"
    initialize_signing_key(key_file)
    settings = Settings(
        signing_key_file=key_file,
        public_base_url="https://downloads.example.test",
        github_api_base_url="https://build-api.example.test/api/v3",
    )
    builder = windows_build.WindowsBuild(Mock(), settings, None, None, platform="android")
    monkeypatch.setattr(
        builder,
        "_authorize",
        lambda *args, **kwargs: (
            "owner/builds",
            "token",
            {"dispatch_registered": True, "workflow_id": 23},
        ),
    )
    monkeypatch.setattr(windows_build, "trusted_workflow_tag", lambda *a, **kw: "locked")
    version = "1.0.2"
    update = windows_build.build_update_inputs(settings, "android", "localized", "project", version)
    submitted = {"candidate_sha": "a" * 40, "installer_version": version}
    plan = {
        "dispatch_id": "b" * 32,
        "ref": "locked",
        "workflow_id": 23,
        "workflow_sha": "c" * 40,
        "update_inputs": update,
    }
    builder.dispatch(submitted, plan, {4}, Mock(), authorize_send=Mock(), rejected=Mock())
    request = builder.client.network.request.call_args
    assert request.args == (
        "POST",
        "https://build-api.example.test/api/v3/repos/owner/builds/actions/workflows/23/dispatches",
    )
    payload = request.kwargs["json"]
    assert payload == {"ref": "locked", "inputs": {**submitted, **update, "dispatch_id": "b" * 32}}
    assert payload["inputs"]["update_public_key"].startswith("-----BEGIN PUBLIC KEY-----")
    assert "PRIVATE KEY" not in repr(payload)


def test_public_acceptance_requires_explicit_override_and_cannot_be_a_source_repo(repository):
    client, info, listing = repository
    info.update(private=False, visibility="public")
    with pytest.raises(DomainError):
        check(client)
    client.json.side_effect = [info, {"sha": "a" * 40}, None, listing]
    with pytest.raises(DomainError):
        check_build_repository(
            client,
            "owner/builds",
            "token",
            repository_id=23,
            source_repository_ids={23},
            allow_public=True,
        )
    assert (
        check_build_repository(
            client,
            "owner/builds",
            "token",
            repository_id=23,
            source_repository_ids={4},
            allow_public=True,
        )["workflow_id"]
        == 8
    )


def test_toolchain_upgrade_keeps_registered_repo_eligible_and_rejects_unknown():
    import hashlib
    from unittest.mock import Mock

    from l10n_platform.adapters.github.build_repository import (
        WORKFLOW_PATHS,
        check_build_repository,
        trusted_workflows,
    )
    from l10n_platform.adapters.github.trusted_hosted_workflow import render_hosted_workflow
    from l10n_platform.domain.errors import DomainError
    from l10n_platform.settings import Settings
    from l10n_platform.toolchains import default_toolchains

    def blob_sha(text: str) -> str:
        raw = text.encode()
        return hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()

    def make_client(workflows: dict[str, str]):
        client = Mock()
        client.json.side_effect = [
            {
                "id": 23,
                "full_name": "owner/builds",
                "private": False,
                "visibility": "public",
                "archived": False,
                "disabled": False,
                "default_branch": "main",
            },
            {"sha": "a" * 40},
            [
                {"path": path, "sha": blob_sha(text), "type": "file"}
                for path, text in workflows.items()
            ],
            {
                "total_count": len(workflows),
                "workflows": [
                    {"path": path, "id": idx + 1, "state": "active"}
                    for idx, path in enumerate(workflows)
                ],
            },
        ]
        return client

    default_wfs = trusted_workflows(default_toolchains())
    upgraded_settings = Settings(toolchains={"android_arch": "x86_64"}, _env_file=None)
    result = check_build_repository(
        make_client(default_wfs),
        "owner/builds",
        "token",
        repository_id=23,
        source_repository_ids={4},
        allow_dispatch=True,
        allow_public=True,
        require_public=True,
        workflow=render_hosted_workflow("android", upgraded_settings.toolchains),
        workflow_path=WORKFLOW_PATHS["android"],
        trusted_workflows=trusted_workflows(upgraded_settings.toolchains),
        settings=upgraded_settings,
    )
    assert result["dispatch_upgrade_allowed"] is True

    custom_v1 = default_toolchains().model_copy(update={"windows_node": "24.1.0"})
    custom_v1_win = render_hosted_workflow("windows", custom_v1)
    custom_v2_settings = Settings(
        toolchains={"windows_node": "24.2.0"},
        legacy_workflow_blobs={"windows": [blob_sha(custom_v1_win)]},
        _env_file=None,
    )
    v1_wfs = {**default_wfs, WORKFLOW_PATHS["windows"]: custom_v1_win}
    assert (
        check_build_repository(
            make_client(v1_wfs),
            "owner/builds",
            "token",
            repository_id=23,
            source_repository_ids={4},
            allow_dispatch=True,
            allow_public=True,
            trusted_workflows=trusted_workflows(custom_v2_settings.toolchains),
            settings=custom_v2_settings,
        )["dispatch_upgrade_allowed"]
        is True
    )

    from l10n_platform.adapters.github.build_repository import (
        PREVIOUS_DISPATCH_BLOBS,
        PREVIOUS_WORKFLOWS,
        WORKFLOW_PATH,
    )

    android_v1 = default_toolchains().model_copy(update={"android_arch": "x86_64"})
    android_v1_wf = render_hosted_workflow("android", android_v1)
    android_v2_settings = Settings(
        toolchains={"android_arch": "armeabi-v7a"},
        legacy_workflow_blobs={"android": [blob_sha(android_v1_wf)]},
        _env_file=None,
    )
    single_android_wfs = {WORKFLOW_PATH: android_v1_wf}
    assert (
        check_build_repository(
            make_client(single_android_wfs),
            "owner/builds",
            "token",
            repository_id=23,
            source_repository_ids={4},
            allow_dispatch=True,
            allow_public=True,
            workflow=render_hosted_workflow("android", android_v2_settings.toolchains),
            workflow_path=WORKFLOW_PATH,
            previous_blobs=(
                PREVIOUS_DISPATCH_BLOBS
                | PREVIOUS_WORKFLOWS[WORKFLOW_PATHS["android"]]
                | set(android_v2_settings.legacy_workflow_blobs["android"])
            ),
            settings=android_v2_settings,
        )["dispatch_upgrade_allowed"]
        is True
    )

    unknown_wfs = {**default_wfs, WORKFLOW_PATHS["windows"]: "name: foreign\n"}
    with pytest.raises(DomainError) as exc:
        check_build_repository(
            make_client(unknown_wfs),
            "owner/builds",
            "token",
            repository_id=23,
            source_repository_ids={4},
            allow_dispatch=True,
            allow_public=True,
            trusted_workflows=trusted_workflows(custom_v2_settings.toolchains),
            settings=custom_v2_settings,
        )
    assert exc.value.code == "CONFIG_BLOCKED"
