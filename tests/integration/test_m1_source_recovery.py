import os
import shutil
import subprocess

import pytest
from pydantic import SecretStr, ValidationError

from l10n_platform.adapters.sources.git_https import GitHttpsSource, command_runner
from l10n_platform.application.project_service import T3_REFERENCE_GITLINKS
from l10n_platform.application.source_workspace import _scope_key, materialize
from l10n_platform.domain.errors import DomainError
from l10n_platform.settings import Settings
from l10n_platform.storage.models import Operation, RepositoryJob


@pytest.mark.parametrize("keep_local_cache", [True, False])
def test_recovery_uses_locked_local_or_destination_history_after_upstream_prunes(
    admin, app, m1, keep_local_cache
):
    original_factory = app.state.project_service.source_factory
    interrupt = [True]

    def factory(*args, **kwargs):
        source = original_factory(*args, **kwargs)
        push = source.import_and_verify

        def interrupted_push(*args):
            result = push(*args)
            if interrupt[0]:
                interrupt[0] = False
                raise DomainError("NETWORK_UNAVAILABLE", 503, "receipt lost", retryable=True)
            return result

        source.import_and_verify = interrupted_push
        return source

    app.state.project_service.source_factory = factory
    response = admin.post(
        f"/api/admin/v1/projects/{m1['project']['project_id']}/repository",
        json={"connection_id": m1["connection_id"]},
    )
    identity = response.json()["data"]["id"]
    original_sha = m1["git"]("rev-parse", "main")
    app.state.project_service.step(identity)
    with app.state.sessions.begin() as db:
        assert db.get(Operation, identity).state == "WAITING_NETWORK"
        db.get(RepositoryJob, identity).next_retry_at = 0
    # Really remove the old object graph from the isolated upstream.
    m1["git"]("checkout", "--orphan", "rewritten")
    m1["git"]("rm", "-rf", ".")
    (m1["source"] / "fresh.txt").write_text("unrelated upstream history\n")
    m1["git"]("add", ".")
    m1["git"]("commit", "-m", "rewrite upstream")
    m1["git"]("branch", "-D", "main", "feature")
    m1["git"]("tag", "-d", "v1.0.0")
    m1["git"]("reflog", "expire", "--expire=now", "--all")
    m1["git"]("gc", "--prune=now")
    with pytest.raises(subprocess.CalledProcessError):
        m1["git"]("cat-file", "-e", original_sha)
    if not keep_local_cache:
        # The root is a per-test tmp_path, never a real workspace.
        shutil.rmtree(app.state.settings.workspace_root)
    before = len(m1["commands"])
    app.state.project_service.step(identity)
    with app.state.sessions() as db:
        assert db.get(Operation, identity).state == "SUCCEEDED"
    assert m1["git"]("rev-parse", "main", cwd=m1["target"]) == original_sha
    recovery_commands = [args for args, _ in m1["commands"][before:] if args[1] == "clone"]
    assert not any("https://github.com/pingdotgg/t3code" in args for args in recovery_commands)
    if not keep_local_cache:
        assert any(
            "https://github.com/test-owner/t3code-localization.git" in args
            for args in recovery_commands
        )
    assert m1["fake"].creations == 1


def test_inspect_snapshot_preserves_submodule_gitlinks(tmp_path):
    source = GitHttpsSource(tmp_path, network=None)

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    git("init", "-b", "main")
    git(
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "--allow-empty",
        "-m",
        "base",
    )
    source.run = lambda args, **kwargs: command_runner(["git", *args], cwd=tmp_path)
    non_utf8 = os.fsdecode(b"ordinary-\xff.txt")
    (tmp_path / non_utf8).write_text("ordinary source", encoding="utf-8")
    git("add", "--", non_utf8)
    git(
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "-m",
        "raw path",
    )
    assert "submodules" not in source.inspect_snapshot(tmp_path)
    gitlink = "b" * 40
    path = ".repos/测试/module\twith\nnewline"
    git("update-index", "--add", "--cacheinfo", f"160000,{gitlink},{path}")
    git(
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "-m",
        "gitlink",
    )
    with pytest.raises(DomainError) as error:
        source.inspect_snapshot(tmp_path)
    assert error.value.code == "CAPABILITY_MISSING"
    source.allowed_gitlinks = frozenset({path})
    assert source.inspect_snapshot(tmp_path)["submodules"] == {path: gitlink}


def test_t3_import_preserves_reference_gitlinks_without_fetching(admin, app, m1, tmp_path):
    git = m1["git"]
    entries = {path: f"{index:040x}" for index, path in enumerate(sorted(T3_REFERENCE_GITLINKS), 1)}
    for path, sha in entries.items():
        git("update-index", "--add", "--cacheinfo", f"160000,{sha},{path}")
    catalog = m1["source"] / "apps/web/src/i18n/translations/en.json"
    catalog.parent.mkdir(parents=True)
    catalog.write_text('{"0c78b0e06b1fb829":"Hello"}', encoding="utf-8")
    git("add", "apps")
    git("commit", "-m", "Add reference pointers and catalog")
    head = git("rev-parse", "HEAD")
    response = admin.post(
        f"/api/admin/v1/projects/{m1['project']['project_id']}/repository",
        json={"connection_id": m1["connection_id"]},
    )
    assert response.status_code == 202, response.text
    operation_id = response.json()["data"]["id"]
    assert app.state.project_service.step(operation_id)
    with app.state.sessions() as db:
        job = db.get(RepositoryJob, operation_id)
        assert db.get(Operation, operation_id).state == "SUCCEEDED"
        assert job.source_snapshot["submodules"] == entries

    assert git("rev-parse", "refs/heads/main", cwd=m1["target"]) == head
    assert git("ls-tree", "-r", head, cwd=m1["target"]) == git("ls-tree", "-r", head)
    for path, sha in entries.items():
        assert git("ls-tree", head, path, cwd=m1["target"]) == f"160000 commit {sha}\t{path}"
        with pytest.raises(subprocess.CalledProcessError):
            git("cat-file", "-e", sha, cwd=m1["target"])
    assert not any(
        "submodule" in args or "--recurse-submodules" in args for args, _ in m1["commands"]
    )
    source = materialize(m1["target"], head, tmp_path / "materialized")
    assert (source / catalog.relative_to(m1["source"])).read_bytes() == catalog.read_bytes()
    for path in entries:
        assert not list((source / path).glob("*"))


def test_materialize_scopes_archive_to_extraction_paths(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    catalog = repo / "apps/web/src/i18n/translations/en.json"
    catalog.parent.mkdir(parents=True)
    catalog.write_text('{"0c78b0e06b1fb829":"Hello"}', encoding="utf-8")
    (repo / "outside.txt").write_text("not needed", encoding="utf-8")
    (repo / "link").symlink_to("outside.txt")
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-m",
            "catalog",
        ],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    source = materialize(
        repo / ".git",
        head,
        tmp_path / "sources",
        paths=("apps/web/src/i18n/translations", "apps/mobile/src/i18n/translations"),
    )
    assert (source / "apps/web/src/i18n/translations/en.json").read_bytes() == catalog.read_bytes()
    assert not (source / "apps/mobile").exists()
    assert not (source / "outside.txt").exists()
    assert not (source / "link").exists()
    other = materialize(
        repo / ".git",
        head,
        tmp_path / "sources",
        paths=("outside.txt",),
    )
    assert other != source
    assert (other / "outside.txt").exists()
    assert (source / "apps/web/src/i18n/translations/en.json").exists()
    with pytest.raises(DomainError) as error:
        materialize(repo / ".git", head, tmp_path / "sources", paths=("missing/path",))
    assert error.value.code == "SOURCE_INVALID"


def test_inspect_snapshot_rejects_invalid_gitlink(tmp_path):
    source = GitHttpsSource(tmp_path, network=None)
    head = "a" * 40

    def fake_run(args, **kwargs):
        if args[0] == "for-each-ref":
            return f"{head} refs/heads/main\n"
        if args[0] == "symbolic-ref":
            return "refs/heads/main\n"
        if args[0] == "cat-file":
            return ""
        if args[0] == "ls-tree":
            return "160000 commit not-a-sha\t.repos/x/sub\0"
        raise AssertionError(args)

    source.run = fake_run
    with pytest.raises(DomainError) as error:
        source.inspect_snapshot(tmp_path)
    assert error.value.code == "SOURCE_INVALID"


def test_invalid_git_timeout_and_lease_pair_rejected_without_secret_in_error():
    secret = "private-client-secret-must-not-be-displayed"
    with pytest.raises(ValidationError) as error:
        Settings(
            operation_lease_seconds=120,
            git_timeout_seconds=300,
            github_client_secret=SecretStr(secret),
        )
    assert secret not in str(error.value)
    assert (
        Settings(operation_lease_seconds=600, git_timeout_seconds=300).operation_lease_seconds
        == 600
    )
    large = Settings(operation_lease_seconds=3600, git_timeout_seconds=1800)
    assert (large.operation_lease_seconds, large.git_timeout_seconds) == (3600, 1800)


def test_scope_key_is_normalized_and_unambiguous():
    assert _scope_key(("b", "a", "a")) == _scope_key(("a", "b"))
    assert _scope_key(("a\nb",)) != _scope_key(("a", "b"))
    assert _scope_key(()) == ""
