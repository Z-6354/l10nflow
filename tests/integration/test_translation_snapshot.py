import base64
import gzip
import hashlib
import json
import subprocess
import time
from types import SimpleNamespace
from uuid import uuid4

from l10n_platform.adapters.github.trusted_snapshot import SNAPSHOT_SCRIPT
from l10n_platform.adapters.sources.git_https import GitHttpsSource, command_runner
from l10n_platform.adapters.updates import source_rules
from l10n_platform.application.candidate_commit import CATALOGS, write_candidate
from l10n_platform.application.source_workspace import materialize
from l10n_platform.application.windows_build import WindowsBuild, WindowsBuildRepository
from l10n_platform.settings import Settings


def test_scoped_fetch_and_patch_only_delivery_rebuild_orphan(tmp_path, monkeypatch):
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
    )
    assert git("rev-list", "--parents", "-n1", expected, cwd=scoped) == expected
    local = git("cat-file", "--batch-all-objects", "--batch-check=%(objectname)", cwd=scoped)
    assert unrelated not in local
    patch = gzip.compress(json.dumps(files).encode(), mtime=0)
    run_id = str(uuid4())
    service = WindowsBuild(
        SimpleNamespace(network=network),
        Settings(workspace_root=tmp_path, git_timeout_seconds=10),
        WindowsBuildRepository("example", "build", 101, 102),
        None,
        source_factory=lambda *args, **kwargs: GitHttpsSource(*args, **kwargs, runner=runner),
    )
    monkeypatch.setattr(
        service, "_authorize", lambda *args, **kwargs: ("example/build", "fixture", {})
    )
    commit = {
        "candidate_sha": expected,
        "source_head": head,
        "patch_lock": {
            "source_repository": "example/upstream",
            "source_sha": head,
            "project_slug": "demo",
            "timestamp": timestamp,
            "patch_sha256": hashlib.sha256(patch).hexdigest(),
        },
    }
    options = {"version": "1.0.1", "run_id": run_id, "source_ids": {99}, "guard": lambda: None}
    submitted = service.stage_patch(commit, base64.b64encode(patch), **options)
    assert service.stage_patch(commit, base64.b64encode(patch), **options) == submitted
    lock = submitted["patch_lock"]
    patch_ref = submitted["candidate_ref"]
    assert git("rev-list", "--parents", "-n1", patch_ref, cwd=build) == lock["patch_commit"]
    assert git("ls-tree", "-r", "--name-only", patch_ref, cwd=build) == "translations.json.gz"
    assert len(patch) < 1024
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATCH_LOCK", json.dumps(lock))
    monkeypatch.setenv("CANDIDATE_SHA", expected)
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/build")
    monkeypatch.setenv("SNAPSHOT_TOKEN", "fixture")
    run = subprocess.run

    def fixture_run(args, **kwargs):
        return run(
            [urls.get(arg, arg) for arg in args],
            **{**kwargs, "env": {**kwargs["env"], **env, "GIT_ALLOW_PROTOCOL": "file"}},
        )

    with monkeypatch.context() as actions:
        actions.setattr(subprocess, "run", fixture_run)
        exec(compile(SNAPSHOT_SCRIPT, "trusted-snapshot", "exec"), {})
    ref = "refs/heads/projects/demo"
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
