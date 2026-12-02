import json
import subprocess
import time
from unittest.mock import Mock

import pytest

from l10n_platform.adapters.github.trusted_windows_workflow import WORKFLOW_PATH, render_workflow
from l10n_platform.adapters.sources.git_https import GitHttpsSource
from l10n_platform.application.candidate_commit import write_candidate
from l10n_platform.application.candidate_delivery import GithubCandidateDelivery
from l10n_platform.application.windows_build import WindowsBuild, WindowsBuildRepository
from l10n_platform.domain.errors import DomainError
from l10n_platform.settings import Settings
from l10n_platform.storage.models import Project, Run, RunStep, new_id

EN = "apps/desktop/src/i18n/translations/en.json"
ZH = "apps/desktop/src/i18n/translations/zh.json"


@pytest.fixture
def candidate_repo(tmp_path):
    upstream = tmp_path / "upstream"
    upstream.mkdir()

    def git(*args, cwd=upstream):
        return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()

    git("init", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    (upstream / EN).parent.mkdir(parents=True)
    (upstream / EN).write_text('{"aaaaaaaa":"Old","bbbbbbbb":"Save"}', encoding="utf-8")
    (upstream / ZH).write_text('{"aaaaaaaa":"旧译文"}', encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "upstream")
    head = git("rev-parse", "HEAD")
    mirror = tmp_path / "mirror.git"
    git("clone", "--bare", str(upstream), str(mirror))
    return mirror, head, git


def test_candidate_is_reproducible_and_only_writes_approved_catalog(candidate_repo):
    mirror, head, git = candidate_repo
    translations = {EN: {"bbbbbbbb": "保存"}}
    args = (mirror, head, translations, 1700000000)
    candidate = write_candidate(*args)
    assert write_candidate(*args) == candidate
    assert git("rev-parse", "HEAD", cwd=mirror) == head
    assert git("rev-parse", f"{candidate}^", cwd=mirror) == head
    assert git("diff", "--name-only", head, candidate, cwd=mirror) == ZH
    assert json.loads(git("show", f"{candidate}:{ZH}", cwd=mirror)) == {
        "aaaaaaaa": "旧译文",
        "bbbbbbbb": "保存",
    }


def test_candidate_commit_encoding_is_independent_of_local_config(candidate_repo):
    mirror, head, git = candidate_repo
    args = (mirror, head, {EN: {"bbbbbbbb": "保存"}}, 1700000000)
    candidate = write_candidate(*args)
    git("config", "i18n.commitEncoding", "ISO-8859-1", cwd=mirror)
    assert write_candidate(*args) == candidate
    headers = git("cat-file", "commit", candidate, cwd=mirror).split("\n\n", 1)[0]
    assert not any(line.startswith("encoding ") for line in headers.splitlines())


@pytest.mark.parametrize(
    "catalogs,code",
    [
        ({".github/workflows/release.yml": {"bbbbbbbb": "保存"}}, "SOURCE_INVALID"),
        ({EN: {"cccccccc": "不在原文里"}}, "SOURCE_CONFLICT"),
    ],
)
def test_candidate_rejects_unapproved_paths_and_unknown_runtime_keys(
    candidate_repo, catalogs, code
):
    mirror, head, _ = candidate_repo
    with pytest.raises(DomainError) as caught:
        write_candidate(mirror, head, catalogs, 1700000000)
    assert caught.value.code == code


@pytest.mark.parametrize(
    "delivery_state", ["lost_receipt", "empty_readback", "revoked", "revoked_before_commit"]
)
def test_delivery_writes_only_one_verified_ref_and_recovers_lost_receipt(
    app, admin, m1, candidate_repo, delivery_state
):
    project_id = m1["project"]["project_id"]
    response = admin.post(
        f"/api/admin/v1/projects/{project_id}/repository",
        json={"connection_id": m1["connection_id"]},
    )
    assert response.status_code == 202, response.text
    assert app.state.project_service.step(response.json()["data"]["id"])
    with app.state.sessions.begin() as db:
        db.get(Project, project_id).enabled = True

    mirror, head, git = candidate_repo
    sha = write_candidate(mirror, head, {EN: {"bbbbbbbb": "保存"}}, 1700000000)
    competing = write_candidate(mirror, sha, {EN: {"bbbbbbbb": "另一个译文"}}, 1700000000)
    run_id = new_id()
    ref = f"refs/heads/l10nflow/candidate/{run_id}"
    target = m1["target"]
    main_before = git("rev-parse", "main", cwd=target)
    original_factory = app.state.project_service.source_factory
    after_push = False
    empty_once = delivery_state == "empty_readback"

    def source_factory(*args, **kwargs):
        if delivery_state == "revoked":
            response = admin.delete(f"/api/admin/v1/github/connections/{m1['connection_id']}")
            assert response.status_code == 204, response.text
        source = original_factory(*args, **kwargs)
        underlying = source.run

        def run(arguments, **options):
            nonlocal after_push, empty_once
            result = underlying(arguments, **options)
            if arguments[0] == "push":
                after_push = True
                if delivery_state == "lost_receipt":
                    raise DomainError(
                        "NETWORK_UNAVAILABLE", 503, "test lost receipt", retryable=True
                    )
            if arguments[0] == "ls-remote" and after_push and empty_once:
                empty_once = False
                return ""
            return result

        source.run = run
        return source

    delivery = GithubCandidateDelivery(
        app.state.sessions, app.state.github, app.state.settings, source_factory=source_factory
    )
    if delivery_state == "revoked":
        with pytest.raises(DomainError) as caught:
            delivery.push(project_id, run_id, mirror, sha, lambda: None)
        assert caught.value.code == "CREDENTIAL_REVOKED"
        assert git("for-each-ref", "--format=%(refname)", ref, cwd=target) == ""
        assert not any(ref in str(argv) for argv, _ in m1["commands"])
        return
    if delivery_state == "empty_readback":
        with pytest.raises(DomainError) as caught:
            delivery.push(project_id, run_id, mirror, sha, lambda: None)
        assert caught.value.code == "NETWORK_UNAVAILABLE"
        assert caught.value.retryable
    receipt = delivery.push(project_id, run_id, mirror, sha, lambda: None)
    assert {k: v for k, v in receipt.items() if not k.startswith("_")} == {
        "candidate_sha": sha,
        "candidate_ref": ref,
        "github_repo_id": 999,
    }
    now = int(time.time())
    step_id = new_id()
    with app.state.sessions.begin() as db:
        db.add(
            Run(
                id=run_id,
                project_id=project_id,
                state="RUNNING",
                phase="COMMIT",
                lease_token=1,
                lease_expires_at=now + 300,
                created_at=now,
                updated_at=now,
            )
        )
        db.flush()
        db.add(
            RunStep(
                id=step_id,
                project_id=project_id,
                run_id=run_id,
                name="COMMIT",
                position=4,
                state="RUNNING",
                created_at=now,
                updated_at=now,
            )
        )
    app.state.runs.candidate_delivery = delivery
    if delivery_state == "revoked_before_commit":
        assert (
            admin.delete(f"/api/admin/v1/github/connections/{m1['connection_id']}").status_code
            == 204
        )
        with pytest.raises(DomainError) as caught:
            app.state.runs._complete_step(run_id, 1, step_id, receipt)
        assert caught.value.code == "CREDENTIAL_REVOKED"
        with app.state.sessions() as db:
            step = db.get(RunStep, step_id)
            assert step.state == "RUNNING" and step.result is None
        assert git("rev-parse", ref, cwd=target) == sha  # GitHub already accepted the push.
        return
    app.state.runs._complete_step(run_id, 1, step_id, receipt)
    with app.state.sessions() as db:
        step = db.get(RunStep, step_id)
        assert step.state == "SUCCEEDED"
        assert "_delivery_destination" not in step.result
    assert delivery.push(project_id, run_id, mirror, sha, lambda: None) == receipt
    with pytest.raises(DomainError) as caught:
        delivery.push(project_id, run_id, mirror, competing, lambda: None)
    assert caught.value.code == "SOURCE_CONFLICT"
    assert git("rev-parse", ref, cwd=target) == sha
    assert git("rev-parse", "main", cwd=target) == main_before
    pushes = [argv for argv, _ in m1["commands"] if argv[1] == "push" and f"{sha}:{ref}" in argv]
    assert len(pushes) == 1
    assert f"--force-with-lease={ref}:" in pushes[0]


def test_windows_candidate_replaces_upstream_workflows_without_changing_upstream(candidate_repo):
    mirror, _, git = candidate_repo
    for relative in (
        ".github/workflows/release.yml",
        ".GitHub/Workflows/other.yml",
        ".github/workflows/:(glob)*.yml",
        ".github/dependabot.yml",
    ):
        path = mirror.parent / "upstream" / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("upstream content", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "upstream workflows")
    head = git("rev-parse", "HEAD")
    git("fetch", str(mirror.parent / "upstream"), "main", cwd=mirror)
    args = (mirror, head, {EN: {"bbbbbbbb": "保存"}}, 1700000000)
    candidate = write_candidate(*args, windows_version="0.1.11")
    assert write_candidate(*args, windows_version="0.1.11") == candidate
    paths = git("ls-tree", "-r", "--name-only", candidate, cwd=mirror).splitlines()
    assert [path for path in paths if path.casefold().startswith(".github/workflows/")] == [
        WORKFLOW_PATH
    ]
    assert (
        git("show", f"{candidate}:{WORKFLOW_PATH}", cwd=mirror) == render_workflow("0.1.11").strip()
    )
    assert git("show", f"{candidate}:.github/dependabot.yml", cwd=mirror) == "upstream content"
    assert git("show", f"{head}:.github/workflows/release.yml", cwd=mirror) == "upstream content"


@pytest.mark.parametrize("version", ["0.1.11\n", "0.1.70000", "0.1.11-rc1", "' ; echo unsafe"])
def test_workflow_template_rejects_non_numeric_versions(version):
    with pytest.raises(DomainError) as error:
        render_workflow(version)
    assert error.value.code == "BUILD_INVALID"


def test_dedicated_windows_handoff_pins_candidate_ref_version_and_repository(
    candidate_repo, tmp_path
):
    mirror, head, git = candidate_repo
    target = tmp_path / "dedicated.git"
    git("init", "--bare", str(target))
    client = Mock()
    client.verify_repository.return_value = "repository-token"
    info = {
        "id": 23,
        "full_name": "owner/builds",
        "private": True,
        "archived": False,
        "disabled": False,
        "default_branch": "main",
    }
    listing = {"total_count": 1, "workflows": [{"id": 8, "state": "active", "path": WORKFLOW_PATH}]}
    client.json.side_effect = [
        info,
        {"sha": "a" * 40},
        None,
        {"total_count": 0, "workflows": []},
        info,
        {"sha": "a" * 40},
        None,
        listing,
    ]
    collection = Mock()
    collection.collect.return_value = {"state": "VERIFIED"}

    class LocalSource:
        def push_candidate(self, directory, url, token, run_id, candidate):
            assert url == "https://github.com/owner/builds.git"
            assert token == "repository-token"
            ref = f"refs/heads/l10nflow/candidate/{run_id}"
            git("push", str(target), f"{candidate}:{ref}", cwd=directory)
            return ref

    settings = Settings(workspace_root=tmp_path, git_timeout_seconds=10)
    service = WindowsBuild(
        client,
        settings,
        WindowsBuildRepository("owner", "builds", 23, 1),
        collection,
        source_factory=lambda *args, **kwargs: LocalSource(),
    )

    def guard():
        pass

    with pytest.raises(DomainError) as denied:
        service.submit(
            mirror,
            head,
            {EN: {"bbbbbbbb": "保存"}},
            1700000000,
            version="0.1.11",
            run_id=new_id(),
            source_ids={23},
            guard=guard,
        )
    assert denied.value.code == "CONFIG_INVALID"
    client.verify_repository.assert_not_called()
    submitted = service.submit(
        mirror,
        head,
        {EN: {"bbbbbbbb": "保存"}},
        1700000000,
        version="0.1.11",
        run_id=new_id(),
        source_ids={22},
        guard=guard,
    )
    candidate = submitted["candidate_sha"]
    assert git("rev-parse", submitted["candidate_ref"], cwd=target) == candidate
    assert (
        git("show", f"{candidate}:{WORKFLOW_PATH}", cwd=target) == render_workflow("0.1.11").strip()
    )
    assert submitted["workflow_id"] is None
    assert client.verify_repository.call_args.kwargs["permissions"] == {
        "contents": "write",
        "workflows": "write",
        "actions": "read",
    }
    bound = service.collect(submitted, job_id="job", source_ids={22}, guard=guard, authorize=Mock())
    assert bound == {"state": "WAITING", "workflow_id": 8}
    collection.collect.assert_not_called()
    submitted["workflow_id"] = bound["workflow_id"]
    assert client.verify_repository.call_args.kwargs["permissions"] == {
        "contents": "read",
        "actions": "read",
    }
    client.json.side_effect = [info, {"sha": "a" * 40}, None, listing]
    assert service.collect(
        submitted, job_id="job", source_ids={22}, guard=guard, authorize=Mock()
    ) == {"state": "VERIFIED"}
    args, kwargs = collection.collect.call_args
    assert (args[0].repo_id, args[0].workflow_id) == (23, 8)
    assert (kwargs["candidate_sha"], kwargs["ref"], kwargs["version"]) == (
        candidate,
        submitted["candidate_ref"],
        "0.1.11",
    )

    other = {"total_count": 1, "workflows": [{"id": 9, "state": "active", "path": WORKFLOW_PATH}]}
    client.json.side_effect = [info, {"sha": "a" * 40}, None, other]
    with pytest.raises(DomainError) as denied:
        service.collect(submitted, job_id="job", source_ids={22}, guard=guard, authorize=Mock())
    assert denied.value.code == "SOURCE_CONFLICT"
    assert collection.collect.call_count == 1


@pytest.mark.parametrize(
    "scope",
    [
        None,
        ("other-project", "22222222-2222-2222-2222-222222222222"),
        ("11111111-1111-1111-1111-111111111111", "other-run"),
    ],
)
def test_public_windows_target_rejects_unapproved_scope_before_external_calls(tmp_path, scope):
    client, source = Mock(), Mock()
    settings = Settings(
        windows_public_acceptance_repo_id=23,
        windows_public_acceptance_project_id="11111111-1111-1111-1111-111111111111",
        windows_public_acceptance_run_id="22222222-2222-2222-2222-222222222222",
    )
    service = WindowsBuild(
        client,
        settings,
        WindowsBuildRepository("owner", "builds", 23, 1),
        Mock(),
        source_factory=source,
    )
    service.public_scope = scope
    with pytest.raises(DomainError) as error:
        service.submit(
            tmp_path,
            "a" * 40,
            {},
            1700000000,
            version="1.0.2",
            run_id=new_id(),
            source_ids={22},
            guard=Mock(),
        )
    assert error.value.code == "DESTINATION_DENIED"
    assert client.mock_calls == [] and source.mock_calls == []


def test_public_windows_target_accepts_only_its_exact_pinned_scope():
    client = Mock()
    settings = Settings(
        windows_public_acceptance_repo_id=23,
        windows_public_acceptance_project_id="11111111-1111-1111-1111-111111111111",
        windows_public_acceptance_run_id="22222222-2222-2222-2222-222222222222",
    )
    service = WindowsBuild(
        client, settings, WindowsBuildRepository("owner", "builds", 23, 1), Mock()
    )
    service.public_scope = (
        "11111111-1111-1111-1111-111111111111",
        "22222222-2222-2222-2222-222222222222",
    )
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
        None,
        {"total_count": 0, "workflows": []},
    ]
    _, _, preflight = service._authorize({22}, Mock(), submitting=True)
    assert preflight["repository_id"] == 23
    assert client.verify_repository.call_args.kwargs["allow_public"] is True


def test_windows_packager_adjustment_lives_in_the_build_commit(candidate_repo, monkeypatch):
    from l10n_platform.application import candidate_commit

    mirror, _, git = candidate_repo
    upstream = mirror.parent / "upstream"
    script = upstream / candidate_commit.WINDOWS_PACKAGER
    script.parent.mkdir()
    original = "export const WINDOWS_PACKAGED_PAYLOAD_FILE_LIMIT = 80;\n"
    script.write_text(original)
    git("add", ".")
    git("commit", "-m", "Add packaging script")
    head = git("rev-parse", "HEAD")
    git("fetch", str(upstream), "main", cwd=mirror)
    args = (mirror, head, {EN: {"bbbbbbbb": "保存"}}, 1700000000)
    unknown = write_candidate(*args, windows_packager_policy="reviewed-packager-v1")
    assert (
        git("show", f"{unknown}:{candidate_commit.WINDOWS_PACKAGER}", cwd=mirror)
        == original.strip()
    )
    blob = git("rev-parse", f"{head}:{candidate_commit.WINDOWS_PACKAGER}", cwd=mirror)
    monkeypatch.setitem(
        candidate_commit.WINDOWS_PACKAGER_LIMITS, "reviewed-packager-v1", {blob: (80, 100)}
    )
    adjusted = write_candidate(*args, windows_packager_policy="reviewed-packager-v1")
    assert adjusted == write_candidate(*args, windows_packager_policy="reviewed-packager-v1")
    assert git(
        "show", f"{adjusted}:{candidate_commit.WINDOWS_PACKAGER}", cwd=mirror
    ) == original.strip().replace("80", "100")
    assert (
        git("show", f"{head}:{candidate_commit.WINDOWS_PACKAGER}", cwd=mirror) == original.strip()
    )


def test_windows_packager_policies_keep_v2_limit_and_admit_v013_payload_in_v3(tmp_path):
    from l10n_platform.application import candidate_commit

    packager = candidate_commit.WINDOWS_PACKAGER
    blob = "b6bb677fb41b2c5bcc6d1527e970df8a3fdfe224"
    git = Mock(side_effect=[f"100644 blob {blob}\t{packager}", "patched-blob", ""])
    original = "export const WINDOWS_PACKAGED_PAYLOAD_FILE_LIMIT = 80;\n"
    read_blob = Mock(return_value=original)

    candidate_commit._apply_windows_compatibility(
        git, read_blob, "source-head", tmp_path, "reviewed-packager-v1"
    )
    read_blob.assert_not_called()

    git.side_effect = [f"100644 blob {blob}\t{packager}", "patched-blob", ""]
    candidate_commit._apply_windows_compatibility(
        git, read_blob, "source-head", tmp_path, "reviewed-packager-v2"
    )
    read_blob.assert_called_once_with(blob)
    assert (tmp_path / "windows-packager.ts").read_text() == original.replace("80", "104")
    git.assert_called_with(
        "update-index", "--add", "--cacheinfo", f"100644,patched-blob,{packager}"
    )

    assert candidate_commit.CURRENT_WINDOWS_PACKAGER_POLICY == "reviewed-packager-v3"
    old, new = candidate_commit.WINDOWS_PACKAGER_LIMITS["reviewed-packager-v3"][blob]
    assert old == 80 and 104 < 105 <= new == 128 < 129
    git.side_effect = [f"100644 blob {blob}\t{packager}", "patched-blob", ""]
    candidate_commit._apply_windows_compatibility(
        git, read_blob, "source-head", tmp_path, candidate_commit.CURRENT_WINDOWS_PACKAGER_POLICY
    )
    assert (tmp_path / "windows-packager.ts").read_text() == original.replace("80", "128")
    assert candidate_commit.WINDOWS_PACKAGER_LIMITS["reviewed-packager-v3"][
        "9d34e2412b327f03f20f88385ee835209ffa3b6b"
    ] == (80, 100)


def test_upgraded_worker_recovers_old_candidate_already_pushed(candidate_repo, monkeypatch):
    from l10n_platform.application import candidate_commit

    mirror, _, git = candidate_repo
    script_path = candidate_commit.WINDOWS_PACKAGER
    script = mirror.parent / "upstream" / script_path
    script.parent.mkdir()
    script.write_text("export const WINDOWS_PACKAGED_PAYLOAD_FILE_LIMIT = 80;\n", encoding="utf-8")
    git("add", script_path)
    git("commit", "-m", "Add upstream packager")
    head = git("rev-parse", "HEAD")
    git("fetch", str(mirror.parent / "upstream"), "main", cwd=mirror)
    blob = git("rev-parse", f"{head}:{script_path}", cwd=mirror)
    monkeypatch.setitem(
        candidate_commit.WINDOWS_PACKAGER_LIMITS, "reviewed-packager-v1", {blob: (80, 100)}
    )

    args = (mirror, head, {EN: {"bbbbbbbb": "保存"}}, 1700000000)
    legacy = write_candidate(*args, strip_workflows=True)
    reviewed = write_candidate(
        *args, strip_workflows=True, windows_packager_policy="reviewed-packager-v1"
    )
    assert legacy != reviewed
    run_id = new_id()
    ref = f"refs/heads/l10nflow/candidate/{run_id}"
    remote = mirror.parent / "remote.git"
    git("init", "--bare", str(remote))
    git("push", str(remote), f"{legacy}:{ref}", cwd=mirror)

    destination = "https://github.com/owner/builds.git"
    source = GitHttpsSource(mirror.parent, Mock(), timeout=10)
    git_calls = []

    def local_git(argv, *, cwd=None, token=None, target=None):
        assert target == destination and token == "fixture-token"
        git_calls.append(argv[0])
        return git(*(str(remote) if arg == destination else arg for arg in argv), cwd=cwd or mirror)

    monkeypatch.setattr(source, "run", local_git)
    service = WindowsBuild(
        Mock(),
        Settings(workspace_root=mirror.parent, git_timeout_seconds=10),
        WindowsBuildRepository("owner", "builds", 23, 1),
        Mock(),
        source_factory=lambda *args, **kwargs: source,
    )
    monkeypatch.setattr(
        service,
        "_authorize",
        lambda *args, **kwargs: (
            "owner/builds",
            "fixture-token",
            {"workflow_id": 8},
        ),
    )
    submission = dict(
        version="1.0.2", run_id=run_id, source_ids={22}, guard=Mock(), explicit_dispatch=True
    )
    recovered = service.submit(*args, **submission, candidate_policy=None)
    assert (recovered["candidate_sha"], recovered["candidate_ref"]) == (legacy, ref)
    with pytest.raises(DomainError) as conflict:
        service.submit(*args, **submission, candidate_policy="reviewed-packager-v1")
    assert conflict.value.code == "SOURCE_CONFLICT"
    assert git_calls == ["ls-remote", "ls-remote"]
    assert git("rev-parse", ref, cwd=remote) == legacy
