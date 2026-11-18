import json
import os
import subprocess
from pathlib import Path

import pytest
from sqlalchemy import func, select

from l10n_platform.application import source_workspace
from l10n_platform.domain.catalog import ExtractedUnit, OccurrenceInput
from l10n_platform.domain.errors import DomainError
from l10n_platform.storage.models import (
    CatalogSnapshot,
    Project,
    RepositoryBinding,
    Run,
    Translation,
    new_id,
)
from l10n_platform.storage.transactions import write_transaction

PREFIX = "/api/admin/v1"


class FixtureExtractor:
    def __init__(self, units):
        self.units = units
        self.calls = []

    def extract(self, source_root, source_digest_value, platforms, adapter_revision="t3code-1.0.0"):
        self.calls.append((Path(source_root), list(platforms), source_digest_value))
        return self.units


def unit(source, context, key, platform="web"):
    return ExtractedUnit(
        source=source,
        context=context,
        format="plain",
        occurrences=[
            OccurrenceInput(platform=platform, path="src/locales/en.json", runtime_key=key)
        ],
    )


def git_environment():
    return {
        **os.environ,
        "GIT_AUTHOR_NAME": "Fixture",
        "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
        "GIT_COMMITTER_NAME": "Fixture",
        "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
    }


def git(*arguments, cwd):
    return subprocess.run(
        ["git", *arguments],
        cwd=cwd,
        env=git_environment(),
        check=True,
        text=True,
        capture_output=True,
    ).stdout.strip()


def make_mirror(tmp_path, settings, project_id):
    source = tmp_path / f"upstream-{new_id()}"
    source.mkdir()
    git("init", "-b", "main", cwd=source)
    (source / "README.md").write_text("locked source\n", encoding="utf-8")
    git("add", ".", cwd=source)
    git("commit", "-m", "initial", cwd=source)
    head = git("rev-parse", "HEAD", cwd=source)
    mirror = settings.workspace_root / project_id / "mirrors" / f"{new_id()}-1-0.git"
    mirror.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    subprocess.run(
        ["git", "clone", "--bare", str(source), str(mirror)],
        env=git_environment(),
        check=True,
        capture_output=True,
    )
    return mirror, head


def bind(app, project_id, head, repo_id=777001):
    with write_transaction(app.state.sessions) as db:
        db.add(
            RepositoryBinding(
                project_id=project_id,
                role="source",
                github_repo_id=repo_id,
                owner="test-owner",
                name="t3code-localization",
                url="https://github.com/test-owner/t3code-localization",
                verified_refs={"refs/heads/main": head},
                source_digest="sha256:" + "a" * 64,
                head_ref="refs/heads/main",
                head_sha=head,
            )
        )


def start(admin, project_id, pool_id):
    return admin.post(f"{PREFIX}/projects/{project_id}/runs", json={"pool_id": pool_id})


def get(admin, run_id):
    response = admin.get(f"{PREFIX}/runs/{run_id}")
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_run_extracts_translates_and_writes(app, m2, tmp_path):
    project_id = m2["project_id"]
    missing = start(m2["admin"], project_id, m2["pool"]["id"])
    assert missing.status_code == 409
    assert missing.json()["code"] == "CAPABILITY_MISSING"
    mirror, head = make_mirror(tmp_path, app.state.settings, project_id)
    bind(app, project_id, head)
    extractor = FixtureExtractor(
        [unit("Settings", "nav", "settings"), unit("Save", "button", "save")]
    )
    app.state.runs.extractor = extractor

    response = start(m2["admin"], project_id, m2["pool"]["id"])
    assert response.status_code == 202, response.text
    run_id = response.json()["data"]["id"]
    assert [step["name"] for step in response.json()["data"]["steps"]] == [
        "EXTRACT",
        "TRANSLATE",
        "WRITE",
    ]
    assert app.state.runs.tick() == 1

    data = get(m2["admin"], run_id)
    assert data["state"] == "SUCCEEDED", data
    assert [step["state"] for step in data["steps"]] == ["SUCCEEDED"] * 3
    assert data["steps"][0]["result"]["units"] == 2
    assert data["steps"][0]["result"]["source_head"] == head
    assert data["steps"][1]["result"]["translated"] == 2
    assert data["steps"][2]["result"]["files"]["web"]["entries"] == 2
    root, platforms, _ = extractor.calls[0]
    assert (root / "README.md").read_text(encoding="utf-8") == "locked source\n"
    assert platforms == ["web"]
    generated = app.state.settings.workspace_root / project_id / "generated" / "web"
    assert (generated / "locales" / "zh-CN.json").is_file()
    with app.state.sessions() as db:
        assert db.scalar(select(func.count()).select_from(Translation)) == 2


def test_missing_extractor_blocks_then_resumes(app, m2, tmp_path):
    project_id = m2["project_id"]
    mirror, head = make_mirror(tmp_path, app.state.settings, project_id)
    bind(app, project_id, head, repo_id=777002)
    response = start(m2["admin"], project_id, m2["pool"]["id"])
    assert response.status_code == 202, response.text
    run_id = response.json()["data"]["id"]
    assert app.state.runs.tick() == 1
    data = get(m2["admin"], run_id)
    assert data["state"] == "CONFIG_BLOCKED"
    assert data["error_code"] == "CAPABILITY_MISSING"
    assert data["steps"][0]["state"] == "FAILED"

    app.state.runs.extractor = FixtureExtractor([unit("Settings", "nav", "settings")])
    with write_transaction(app.state.sessions) as db:
        db.get(Run, run_id).next_retry_at = 0
    assert app.state.runs.tick() == 1
    data = get(m2["admin"], run_id)
    assert data["state"] == "SUCCEEDED", data


def test_cancel_stops_claims(app, m2, tmp_path):
    project_id = m2["project_id"]
    _, head = make_mirror(tmp_path, app.state.settings, project_id)
    bind(app, project_id, head, repo_id=777003)
    app.state.runs.extractor = FixtureExtractor([unit("Settings", "nav", "settings")])
    response = start(m2["admin"], project_id, m2["pool"]["id"])
    run_id = response.json()["data"]["id"]
    cancelled = m2["admin"].post(f"{PREFIX}/runs/{run_id}/cancel")
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["data"]["state"] == "CANCELLED"
    assert app.state.runs.tick() == 0
    assert get(m2["admin"], run_id)["steps"][0]["state"] == "CANCELLED"


def test_source_workspace_materializes_and_reuses(tmp_path):
    project_id = new_id()
    root = tmp_path / "workspace"
    source = tmp_path / "repo"
    source.mkdir()
    git("init", "-b", "main", cwd=source)
    (source / "README.md").write_text("locked source\n", encoding="utf-8")
    git("add", ".", cwd=source)
    git("commit", "-m", "initial", cwd=source)
    head = git("rev-parse", "HEAD", cwd=source)
    mirror = root / project_id / "mirrors" / f"{new_id()}-1-0.git"
    mirror.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "clone", "--bare", str(source), str(mirror)],
        env=git_environment(),
        check=True,
        capture_output=True,
    )
    found = source_workspace.find_mirror(root, project_id, head)
    assert found == mirror
    first = source_workspace.materialize(mirror, head, root / project_id / "sources")
    assert (first / "README.md").read_text(encoding="utf-8") == "locked source\n"
    second = source_workspace.materialize(mirror, head, root / project_id / "sources")
    assert second == first
    assert not list((root / project_id / "sources").glob("*.tar"))


def test_source_workspace_rejects_links(tmp_path):
    project_id = new_id()
    root = tmp_path / "workspace"
    source = tmp_path / "repo"
    source.mkdir()
    git("init", "-b", "main", cwd=source)
    (source / "README.md").write_text("locked source\n", encoding="utf-8")
    (source / "escape").symlink_to("/etc/passwd")
    git("add", ".", cwd=source)
    git("commit", "-m", "initial", cwd=source)
    head = git("rev-parse", "HEAD", cwd=source)
    mirror = root / project_id / "mirrors" / f"{new_id()}-1-0.git"
    mirror.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "clone", "--bare", str(source), str(mirror)],
        env=git_environment(),
        check=True,
        capture_output=True,
    )
    with pytest.raises(DomainError) as error:
        source_workspace.materialize(mirror, head, root / project_id / "sources")
    assert error.value.code == "SOURCE_INVALID"


def test_duplicate_active_run_is_rejected(app, m2, tmp_path):
    project_id = m2["project_id"]
    _, head = make_mirror(tmp_path, app.state.settings, project_id)
    bind(app, project_id, head, repo_id=777004)
    first = start(m2["admin"], project_id, m2["pool"]["id"])
    assert first.status_code == 202
    second = start(m2["admin"], project_id, m2["pool"]["id"])
    assert second.status_code == 409
    assert second.json()["code"] == "OPERATION_RUNNING"


def test_cancelled_run_ignores_late_worker(app, m2, tmp_path):
    project_id = m2["project_id"]
    _, head = make_mirror(tmp_path, app.state.settings, project_id)
    bind(app, project_id, head, repo_id=777005)
    app.state.runs.extractor = FixtureExtractor([unit("Settings", "nav", "settings")])
    response = start(m2["admin"], project_id, m2["pool"]["id"])
    run_id = response.json()["data"]["id"]
    claimed = app.state.runs.claim()
    assert len(claimed) == 1 and claimed[0][0] == run_id
    token = claimed[0][1]
    app.state.runs.cancel(run_id, "admin")
    app.state.runs.execute(run_id, token)
    data = get(m2["admin"], run_id)
    assert data["state"] == "CANCELLED"
    with app.state.sessions() as db:
        assert db.scalar(select(func.count()).select_from(Translation)) == 0


def test_extract_uses_locked_head_not_mirror_head(app, m2, tmp_path):
    project_id = m2["project_id"]
    source = tmp_path / "upstream-locked"
    source.mkdir()
    git("init", "-b", "main", cwd=source)
    (source / "README.md").write_text("locked A\n", encoding="utf-8")
    git("add", ".", cwd=source)
    git("commit", "-m", "A", cwd=source)
    locked = git("rev-parse", "HEAD", cwd=source)
    mirror_a = app.state.settings.workspace_root / project_id / "mirrors" / f"{new_id()}-1-0.git"
    mirror_a.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "clone", "--bare", str(source), str(mirror_a)],
        env=git_environment(),
        check=True,
        capture_output=True,
    )
    (source / "README.md").write_text("newer B\n", encoding="utf-8")
    git("add", ".", cwd=source)
    git("commit", "-m", "B", cwd=source)
    mirror_b = app.state.settings.workspace_root / project_id / "mirrors" / f"{new_id()}-1-0.git"
    subprocess.run(
        ["git", "clone", "--bare", str(source), str(mirror_b)],
        env=git_environment(),
        check=True,
        capture_output=True,
    )
    bind(app, project_id, locked, repo_id=777006)
    extractor = FixtureExtractor([unit("Settings", "nav", "settings")])
    app.state.runs.extractor = extractor
    response = start(m2["admin"], project_id, m2["pool"]["id"])
    run_id = response.json()["data"]["id"]
    assert app.state.runs.tick() == 1
    data = get(m2["admin"], run_id)
    assert data["state"] == "SUCCEEDED", data
    root, _, _ = extractor.calls[0]
    assert (root / "README.md").read_text(encoding="utf-8") == "locked A\n"
    assert data["steps"][0]["result"]["source_head"] == locked


def test_materialize_recovers_from_incomplete_target(tmp_path):
    project_id = new_id()
    root = tmp_path / "workspace"
    source = tmp_path / "repo"
    source.mkdir()
    git("init", "-b", "main", cwd=source)
    (source / "README.md").write_text("locked source\n", encoding="utf-8")
    git("add", ".", cwd=source)
    git("commit", "-m", "initial", cwd=source)
    head = git("rev-parse", "HEAD", cwd=source)
    mirror = root / project_id / "mirrors" / f"{new_id()}-1-0.git"
    mirror.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "clone", "--bare", str(source), str(mirror)],
        env=git_environment(),
        check=True,
        capture_output=True,
    )
    sources = root / project_id / "sources"
    target = sources / head[:16]
    target.mkdir(parents=True)
    (target / "junk.txt").write_text("incomplete", encoding="utf-8")
    result = source_workspace.materialize(mirror, head, sources)
    assert result == target
    assert (target / "README.md").read_text(encoding="utf-8") == "locked source\n"
    assert not (target / "junk.txt").exists()


def test_write_keeps_each_platform_separate(app, m2, tmp_path):
    project_id = m2["project_id"]
    _, head = make_mirror(tmp_path, app.state.settings, project_id)
    bind(app, project_id, head, repo_id=777007)
    with write_transaction(app.state.sessions) as db:
        db.get(Project, project_id).platforms = ["web", "windows"]
    app.state.runs.extractor = FixtureExtractor(
        [
            ExtractedUnit(
                source="Settings",
                context="nav",
                format="plain",
                occurrences=[
                    OccurrenceInput(
                        platform="web",
                        path="src/locales/en.json",
                        runtime_key="settings",
                    ),
                    OccurrenceInput(
                        platform="windows",
                        path="src/locales/en.json",
                        runtime_key="settings",
                    ),
                ],
            )
        ]
    )
    response = start(m2["admin"], project_id, m2["pool"]["id"])
    run_id = response.json()["data"]["id"]
    assert app.state.runs.tick() == 1
    data = get(m2["admin"], run_id)
    assert data["state"] == "SUCCEEDED", data
    assert set(data["steps"][2]["result"]["files"]) == {"web", "windows"}
    root = app.state.settings.workspace_root / project_id / "generated"
    assert json.loads((root / "web/locales/zh-CN.json").read_text()) == {
        "settings": "中文：Settings"
    }
    assert json.loads((root / "windows/locales/zh-CN.json").read_text()) == {
        "settings": "中文：Settings"
    }


class SlowExtractor(FixtureExtractor):
    def __init__(self, units, delay):
        super().__init__(units)
        self.delay = delay

    def extract(self, source_root, source_digest_value, platforms, adapter_revision="t3code-1.0.0"):
        import time

        time.sleep(self.delay)
        return super().extract(source_root, source_digest_value, platforms, adapter_revision)


def test_long_step_renews_lease(app, m2, tmp_path):
    project_id = m2["project_id"]
    _, head = make_mirror(tmp_path, app.state.settings, project_id)
    bind(app, project_id, head, repo_id=777008)
    app.state.settings.run_lease_seconds = 3
    app.state.runs.extractor = SlowExtractor([unit("Settings", "nav", "settings")], 4)
    response = start(m2["admin"], project_id, m2["pool"]["id"])
    run_id = response.json()["data"]["id"]
    assert app.state.runs.tick() == 1
    data = get(m2["admin"], run_id)
    assert data["state"] == "SUCCEEDED", data


def test_cancel_during_extract_prevents_snapshot(app, m2, tmp_path):
    import threading
    import time

    project_id = m2["project_id"]
    _, head = make_mirror(tmp_path, app.state.settings, project_id)
    bind(app, project_id, head, repo_id=777009)
    app.state.runs.extractor = SlowExtractor([unit("Settings", "nav", "settings")], 2)
    response = start(m2["admin"], project_id, m2["pool"]["id"])
    run_id = response.json()["data"]["id"]
    worker = threading.Thread(target=app.state.runs.tick)
    worker.start()
    time.sleep(0.5)
    app.state.runs.cancel(run_id, "admin")
    worker.join(timeout=10)
    assert not worker.is_alive()
    data = get(m2["admin"], run_id)
    assert data["state"] == "CANCELLED"
    with app.state.sessions() as db:
        assert db.scalar(select(func.count()).select_from(CatalogSnapshot)) == 0


def test_cancel_marks_only_own_translation_jobs(app, m2, tmp_path):
    from l10n_platform.storage.models import TranslationJob

    project_id = m2["project_id"]
    _, head = make_mirror(tmp_path, app.state.settings, project_id)
    bind(app, project_id, head, repo_id=777010)
    response = start(m2["admin"], project_id, m2["pool"]["id"])
    run_id = response.json()["data"]["id"]
    now = int(__import__("time").time())
    with write_transaction(app.state.sessions) as db:
        owned = TranslationJob(
            project_id=project_id,
            run_id=run_id,
            unit_set_digest="sha256:" + "a" * 64,
            request_hash="sha256:" + "b" * 64,
            state="RUNNING",
            locale="zh-CN",
            created_at=now,
            updated_at=now,
        )
        standalone = TranslationJob(
            project_id=project_id,
            unit_set_digest="sha256:" + "c" * 64,
            request_hash="sha256:" + "d" * 64,
            state="RUNNING",
            locale="zh-CN",
            created_at=now,
            updated_at=now,
        )
        db.add_all([owned, standalone])
        db.flush()
        owned_id, standalone_id = owned.id, standalone.id
    app.state.runs.cancel(run_id, "admin")
    with app.state.sessions() as db:
        assert db.get(TranslationJob, owned_id).state == "CANCELLED"
        assert db.get(TranslationJob, standalone_id).state == "RUNNING"


def test_translate_guard_blocks_job_creation(app, m2):
    from l10n_platform.storage.models import TranslationJob

    service = app.state.translation_service
    pid = m2["project_id"]
    service.prepare(pid, [unit("Settings", "nav", "settings")], "extractor-guard")

    def deny(db):
        raise DomainError("RUN_CANCELLED", 409, "运行已取消")

    with pytest.raises(DomainError) as error:
        service.translate(pid, m2["pool"]["id"], guard=deny)
    assert error.value.code == "RUN_CANCELLED"
    with app.state.sessions() as db:
        assert db.scalar(select(func.count()).select_from(TranslationJob)) == 0


def test_heartbeat_does_not_revive_expired_lease(app, m2, tmp_path):
    import time

    project_id = m2["project_id"]
    _, head = make_mirror(tmp_path, app.state.settings, project_id)
    bind(app, project_id, head, repo_id=777011)
    response = start(m2["admin"], project_id, m2["pool"]["id"])
    run_id = response.json()["data"]["id"]
    claimed = app.state.runs.claim(1)
    assert claimed and claimed[0][0] == run_id
    token = claimed[0][1]
    app.state.settings.run_lease_seconds = 3
    expired_at = int(time.time()) - 1
    with write_transaction(app.state.sessions) as db:
        db.get(Run, run_id).lease_expires_at = expired_at
    with app.state.runs._lease(run_id, token):
        time.sleep(1.4)
    with app.state.sessions() as db:
        assert db.get(Run, run_id).lease_expires_at == expired_at


def test_archive_generation_respects_write_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(source_workspace, "MAX_ARCHIVE", 1024)
    project_id = new_id()
    root = tmp_path / "workspace"
    source = tmp_path / "repo"
    source.mkdir()
    git("init", "-b", "main", cwd=source)
    (source / "big.bin").write_bytes(b"x" * 10000)
    git("add", ".", cwd=source)
    git("commit", "-m", "big", cwd=source)
    head = git("rev-parse", "HEAD", cwd=source)
    mirror = root / project_id / "mirrors" / f"{new_id()}-1-0.git"
    mirror.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "clone", "--bare", str(source), str(mirror)],
        env=git_environment(),
        check=True,
        capture_output=True,
    )
    sources = root / project_id / "sources"
    with pytest.raises(DomainError) as error:
        source_workspace.materialize(mirror, head, sources)
    assert error.value.code == "SOURCE_LIMIT_EXCEEDED"
    assert not list(sources.glob("*.tar"))


def test_translation_job_identity_includes_run(app, m2, tmp_path):
    from l10n_platform.storage.models import TranslationJob
    from l10n_platform.translation.executor import Outcome

    project_id = m2["project_id"]
    _, head = make_mirror(tmp_path, app.state.settings, project_id)
    bind(app, project_id, head, repo_id=777012)
    response = start(m2["admin"], project_id, m2["pool"]["id"])
    run_id = response.json()["data"]["id"]
    service = app.state.translation_service
    service.prepare(project_id, [unit("Settings", "nav", "settings")], "extractor-owner")
    service.executor.run = lambda ctx, units, snapshot, guard=None: Outcome()
    cli = service.translate(project_id, m2["pool"]["id"])
    run = service.translate(project_id, m2["pool"]["id"], run_id=run_id)
    assert cli["job_id"] and run["job_id"]
    assert cli["job_id"] != run["job_id"]
    with app.state.sessions() as db:
        assert db.get(TranslationJob, cli["job_id"]).run_id is None
        assert db.get(TranslationJob, run["job_id"]).run_id == run_id


def test_heartbeat_reads_clock_after_lock_wait(app, m2, tmp_path):
    import threading
    import time

    project_id = m2["project_id"]
    _, head = make_mirror(tmp_path, app.state.settings, project_id)
    bind(app, project_id, head, repo_id=777013)
    response = start(m2["admin"], project_id, m2["pool"]["id"])
    run_id = response.json()["data"]["id"]
    app.state.settings.run_lease_seconds = 3
    claimed = app.state.runs.claim(1)
    assert claimed and claimed[0][0] == run_id
    token = claimed[0][1]
    expiry = int(time.time()) + 2
    with write_transaction(app.state.sessions) as db:
        db.get(Run, run_id).lease_expires_at = expiry
    ready, release = threading.Event(), threading.Event()

    def hold():
        with write_transaction(app.state.sessions):
            ready.set()
            release.wait(6)

    holder = threading.Thread(target=hold)
    holder.start()
    assert ready.wait(2)
    with app.state.runs._lease(run_id, token):
        time.sleep(3.2)
        release.set()
    holder.join(timeout=3)
    with app.state.sessions() as db:
        assert db.get(Run, run_id).lease_expires_at == expiry
