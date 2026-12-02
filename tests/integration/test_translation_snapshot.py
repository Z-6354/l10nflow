import base64
import gzip
import json
import subprocess
import time
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import yaml

from l10n_platform.adapters.github.trusted_hosted_workflow import render_hosted_workflow
from l10n_platform.adapters.sources.git_https import GitHttpsSource, command_runner
from l10n_platform.adapters.updates import source_rules
from l10n_platform.application.candidate_commit import CATALOGS, write_candidate
from l10n_platform.application.candidate_delivery import GithubCandidateDelivery
from l10n_platform.application.source_workspace import materialize
from l10n_platform.application.windows_build import WindowsBuild, WindowsBuildRepository
from l10n_platform.domain.errors import DomainError
from l10n_platform.settings import Settings
from l10n_platform.storage.models import Project


@pytest.mark.parametrize("legacy_lock", [False, True])
def test_scoped_fetch_and_patch_only_delivery_rebuild_orphan(
    app, project, tmp_path, monkeypatch, legacy_lock
):
    upstream = tmp_path / "upstream"
    build = tmp_path / "build.git"
    scoped = tmp_path / "scoped.git"
    scoped.mkdir()
    env = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}

    def git(*args, cwd=upstream):
        return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()

    git("init", str(upstream), cwd=tmp_path)
    git("init", "--bare", str(build), cwd=tmp_path)
    git("config", "uploadpack.allowFilter", "true")
    git("config", "uploadpack.allowAnySHA1InWant", "true")
    git("config", "user.name", "Source")
    git("config", "user.email", "source@example.invalid")
    catalog, target = next(iter(CATALOGS.items()))
    (upstream / catalog).parent.mkdir(parents=True)
    (upstream / catalog).write_text('{"aaaaaaaa":"Settings"}')
    (upstream / "unrelated.txt").write_text("unrelated source blob")
    config = "electron-builder.json"
    upstream_url = "https://github.com/example/upstream"
    (upstream / config).write_text(
        json.dumps(
            {
                "homepage": upstream_url,
                "publish": {"provider": "github", "owner": "example", "repo": "upstream"},
            }
        )
    )
    git("add", ".")
    git("commit", "-m", "Parent")
    parent = git("rev-parse", "HEAD")
    workflow = upstream / ".github/workflows/upstream.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text("upstream workflow")
    git("add", ".")
    git("commit", "-m", "Locked release")
    git("tag", "-a", "v1", "-m", "Release")
    head = git("rev-parse", "HEAD")
    unrelated = git("rev-parse", "HEAD:unrelated.txt")
    source_url = "https://github.com/example/upstream.git"
    build_url = "https://github.com/example/build.git"
    urls = {source_url: upstream.as_uri(), build_url: build.as_uri()}

    def runner(args, **kwargs):
        return command_runner(
            [urls.get(arg, arg) for arg in args],
            **{**kwargs, "env": {**kwargs["env"], "GIT_ALLOW_PROTOCOL": "file"}},
        )

    network = SimpleNamespace(egresses=lambda: [SimpleNamespace(proxy=None)])
    transport = GitHttpsSource(tmp_path, network, runner=runner)
    transport.fetch_release(scoped, source_url, "v1", head, paths=[catalog, target, config])
    assert git("rev-parse", "--is-shallow-repository", cwd=scoped) == "true"
    local = git("cat-file", "--batch-all-objects", "--batch-check=%(objectname)", cwd=scoped)
    assert parent not in local and unrelated not in local
    root = materialize(scoped, head, tmp_path / "extraction", paths=[catalog, config], scoped=True)
    assert json.loads((root / catalog).read_text()) == {"aaaaaaaa": "Settings"}
    assert not (root / "unrelated.txt").exists()

    files = {}
    feed_url = "https://updates.example/api/public/v1/projects/demo/updates/windows"
    detected = source_rules.scan(root)
    assert [(row["rule"], row["path"]) for row in detected] == [("electron-publish", config)]
    timestamp = int(time.time())
    target_repo = WindowsBuildRepository("example", "build", 101, 102)
    settings = Settings(
        workspace_root=tmp_path,
        git_timeout_seconds=10,
        **(
            {}
            if legacy_lock
            else {
                "git_commit_author_name": "Review Fixture 复核",
                "git_commit_author_email": "review-fixture@example.invalid",
                "max_patch_bytes": 1024,
                "max_patch_expanded_bytes": 2048,
                "max_patch_files": 2,
            }
        ),
    )
    expected = write_candidate(
        scoped,
        head,
        {catalog: {"aaaaaaaa": "设置"}},
        timestamp,
        rendered=files,
        strip_workflows=True,
        orphan=True,
        detected_update_sources=detected,
        electron_update_url=feed_url,
        settings=settings,
    )
    assert git("rev-list", "--parents", "-n1", expected, cwd=scoped) == expected
    local = git("cat-file", "--batch-all-objects", "--batch-check=%(objectname)", cwd=scoped)
    assert unrelated not in local

    pid = project["project_id"]
    with app.state.sessions.begin() as db:
        row = db.get(Project, pid)
        row.slug = "demo"
        row.enabled = True
        row.upstream_url = upstream_url
        row.build_repository = {**asdict(target_repo), "installation_verified": True}
    delivery = GithubCandidateDelivery(app.state.sessions, None, settings)

    def guard():
        pass

    commit = delivery.freeze_patch(pid, head, expected, timestamp, files, guard)
    patch = commit["_translation_patch"]
    if legacy_lock:
        del commit["patch_lock"]["snapshot_policy"]
    service = WindowsBuild(
        SimpleNamespace(network=network),
        settings,
        target_repo,
        None,
        source_factory=lambda *args, **kwargs: GitHttpsSource(*args, **kwargs, runner=runner),
    )
    monkeypatch.setattr(
        service, "_authorize", lambda *args, **kwargs: ("example/build", "fixture", {})
    )
    options = {"version": "1.0.1", "run_id": str(uuid4()), "source_ids": {99}, "guard": guard}
    submitted = service.stage_patch(commit, patch, **options)
    assert service.stage_patch(commit, patch, **options) == submitted
    lock = submitted["patch_lock"]
    patch_ref = submitted["candidate_ref"]
    assert git("rev-list", "--parents", "-n1", patch_ref, cwd=build) == lock["patch_commit"]
    assert git("ls-tree", "-r", "--name-only", patch_ref, cwd=build) == "translations.json.gz"
    run = subprocess.run

    def fixture_run(args, **kwargs):
        return run(
            [urls.get(arg, arg) for arg in args],
            **{**kwargs, "env": {**kwargs["env"], **env, "GIT_ALLOW_PROTOCOL": "file"}},
        )

    workflow = render_hosted_workflow("windows", settings.toolchains)
    job = yaml.load(workflow, Loader=yaml.BaseLoader)["jobs"]["snapshot"]
    command = job["steps"][0]["run"]
    first, *script, last = command.splitlines()
    assert (first, last) == ("python3 - <<'PY'", "PY")
    snapshot_script = compile("\n".join(script), "trusted-snapshot", "exec")

    def rebuild(workspace: Path, patch_lock: dict):
        workspace.mkdir()
        with monkeypatch.context() as actions:
            actions.chdir(workspace)
            actions.setenv("PATCH_LOCK", json.dumps(patch_lock))
            actions.setenv("CANDIDATE_SHA", expected)
            actions.setenv("GITHUB_REPOSITORY", "example/build")
            actions.setenv("SNAPSHOT_TOKEN", "fixture")
            actions.setattr(subprocess, "run", fixture_run)
            exec(snapshot_script, {})

    if not legacy_lock:
        compressed = base64.b64decode(patch)
        policy = lock["snapshot_policy"]
        assert policy == {
            "git_commit_author_name": "Review Fixture 复核",
            "git_commit_author_email": "review-fixture@example.invalid",
            "max_patch_bytes": 1024,
            "max_patch_expanded_bytes": 2048,
            "max_patch_files": 2,
        }
        for field, size, message in (
            ("max_patch_bytes", len(compressed), "Patch exceeds size limit"),
            ("max_patch_expanded_bytes", len(gzip.decompress(compressed)), "Expanded patch"),
            ("max_patch_files", len(files), "Invalid patch file list"),
        ):
            tighter = settings.model_copy(update={field: size - 1})
            limited_delivery = GithubCandidateDelivery(app.state.sessions, None, tighter)
            with pytest.raises(DomainError, match="SOURCE_LIMIT_EXCEEDED"):
                limited_delivery.freeze_patch(pid, head, expected, timestamp, files, guard)
            with pytest.raises(SystemExit, match=message):
                rebuild(tmp_path / field, {**lock, "snapshot_policy": {**policy, field: size - 1}})
    rebuild(tmp_path / "actions", lock)
    ref = "refs/heads/projects/demo"
    assert git("show", "-s", "--format=%an <%ae>%n%cn <%ce>", ref, cwd=build) == "\n".join(
        [f"{settings.git_commit_author_name} <{settings.git_commit_author_email}>"] * 2
    )
    assert git("rev-list", "--parents", "-n1", ref, cwd=build) == expected
    assert git("show", f"{ref}:unrelated.txt", cwd=build) == "unrelated source blob"
    assert json.loads(git("show", f"{ref}:{target}", cwd=build)) == {"aaaaaaaa": "设置"}
    assert json.loads(git("show", f"{ref}:{config}", cwd=build)) == {
        "homepage": upstream_url,
        "publish": {"provider": "generic", "url": feed_url},
    }
    assert json.loads((root / config).read_text())["publish"]["provider"] == "github"
    assert ".github/workflows/upstream.yml" not in git(
        "ls-tree", "-r", "--name-only", ref, cwd=build
    )
