import os
import subprocess
from pathlib import Path

import pytest
from sqlalchemy import func, select

from l10n_platform.application import source_workspace
from l10n_platform.domain.catalog import ExtractedUnit, OccurrenceInput
from l10n_platform.domain.errors import DomainError
from l10n_platform.storage.models import RepositoryBinding, Run, Translation, new_id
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
    generated = app.state.settings.workspace_root / project_id / "generated"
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
    found, resolved = source_workspace.find_mirror(root, project_id, {head})
    assert found == mirror and resolved == head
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
