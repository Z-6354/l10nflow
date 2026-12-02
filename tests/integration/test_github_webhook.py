import hmac
import json
import time
from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr

from l10n_platform.domain.errors import DomainError
from l10n_platform.orchestration.github_discovery import GithubReleaseDiscoverer
from l10n_platform.orchestration.scheduler import Scheduler
from l10n_platform.storage.models import Project, ProjectSchedule, UpstreamRelease
from l10n_platform.storage.transactions import write_transaction


@pytest.mark.parametrize("suffix", ["", ".git"])
@pytest.mark.parametrize("during_discovery", [False, True])
def test_webhook_wakes_only_matching_projects_and_scheduler_checks_github(
    app, admin, project, suffix, during_discovery
):
    cooldown = 137
    app.state.settings.discovery_webhook_cooldown_seconds = cooldown
    app.state.settings.github_webhook_secret = SecretStr("test-webhook-secret")
    project_id = project["project_id"]
    response = admin.post(
        "/api/admin/v1/configs/schedule/revisions",
        headers={"If-Match": '"0"'},
        json={"schema_version": 1, "content": {"enabled": True}},
    )
    assert response.status_code == 201, response.text
    now = int(time.time())
    next_due = now if during_discovery else now + 900
    with write_transaction(app.state.sessions) as db:
        row = db.get(Project, project_id)
        row.enabled = True
        row.upstream_url += suffix
        db.add(
            ProjectSchedule(
                project_id=project_id, next_discovery_at=next_due, last_discovery_at=now
            )
        )

    def deliver(repository, *, valid=True):
        body = json.dumps({"action": "published", "repository": {"full_name": repository}}).encode()
        digest = hmac.digest(b"test-webhook-secret", body, "sha256").hex() if valid else "0" * 64
        return admin.post(
            "/api/webhooks/github",
            content=body,
            headers={"X-GitHub-Event": "release", "X-Hub-Signature-256": f"sha256={digest}"},
        )

    assert deliver("pingdotgg/t3code", valid=False).status_code == 403
    assert deliver("unrelated/repo").status_code == 204
    with app.state.sessions() as db:
        assert db.get(ProjectSchedule, project_id).next_discovery_at == next_due
    if not during_discovery:
        assert deliver("PingDotGG/T3Code").status_code == 204
        with app.state.sessions() as db:
            assert db.get(ProjectSchedule, project_id).next_discovery_at == now + cooldown
        now += cooldown

    sha = ["a" * 40]
    release_id = [42]
    calls = []
    in_flight = []

    def request(method, url):
        calls.append((method, url))
        if during_discovery and len(calls) == 1:
            for _ in range(2):
                assert deliver("PingDotGG/T3Code").status_code == 204
                with app.state.sessions() as db:
                    row = db.get(ProjectSchedule, project_id)
                    in_flight.append(
                        (row.state, row.wake_pending, row.lease_token, row.next_discovery_at)
                    )
        if "/commits/" in url:
            return httpx.Response(200, json={"sha": sha[0]})
        return httpx.Response(
            200, json={"id": release_id[0], "tag_name": "v1", "draft": False, "prerelease": False}
        )

    github = SimpleNamespace(
        network_snapshot=lambda db, identity: {},
        client=lambda snapshot: SimpleNamespace(
            network=SimpleNamespace(request=request), base_url="https://api.github.com"
        ),
    )
    discoverer = GithubReleaseDiscoverer(app.state.sessions, github)
    scheduler = Scheduler(app.state.sessions, app.state.settings, discoverer)
    assert scheduler.tick(now=now) == 1
    expected_call = ("GET", "https://api.github.com/repos/pingdotgg/t3code/releases/latest")
    expected_commit = (
        "GET",
        "https://api.github.com/repos/pingdotgg/t3code/commits/refs%2Ftags%2Fv1",
    )
    assert calls == [expected_call, expected_commit]
    with app.state.sessions() as db:
        row = db.get(ProjectSchedule, project_id)
        assert row.state == "FOUND"
        assert db.get(UpstreamRelease, (project_id, 42)).commit_sha == sha[0]
        assert row.wake_pending is False
        assert row.next_discovery_at == now + (cooldown if during_discovery else 900)
    if during_discovery:
        assert in_flight == [("RUNNING", True, 1, now + 900)] * 2
        assert scheduler.tick(now=now + cooldown - 1) == 0
        assert scheduler.tick(now=now + cooldown) == 1
        assert calls == [expected_call, expected_commit] * 2
        with app.state.sessions() as db:
            row = db.get(ProjectSchedule, project_id)
            assert row.next_discovery_at == now + cooldown + 900
            assert row.state == "NO_CHANGE"
    sha[0] = "b" * 40
    assert scheduler.tick(now=now + 1800) == 1
    with app.state.sessions() as db:
        assert db.get(ProjectSchedule, project_id).reason == "SOURCE_CONFLICT"
        assert db.get(UpstreamRelease, (project_id, 42)).commit_sha == "a" * 40

    release_id[0] = 43  # A deleted and recreated release has a fresh GitHub ID.
    assert scheduler.tick(now=now + 2700) == 1
    with app.state.sessions() as db:
        schedule = db.get(ProjectSchedule, project_id)
        assert (schedule.state, schedule.reason) == ("CONFIG_BLOCKED", "SOURCE_CONFLICT")
        assert db.get(UpstreamRelease, (project_id, 43)) is None

    sha[0] = "a" * 40  # Recreating the release at the original commit is not a new delivery.
    assert scheduler.tick(now=now + 3600) == 1
    with app.state.sessions() as db:
        assert db.get(ProjectSchedule, project_id).state == "NO_CHANGE"
        assert db.get(UpstreamRelease, (project_id, 43)).commit_sha == sha[0]


@pytest.mark.parametrize("case", ["valid", "wrong_tag", "stable", "draft", "missing", "unscoped"])
def test_pinned_nightly_discovery(app, project, case):
    project_id = project["project_id"]
    tag = "v0.1.11-nightly.20261119.4954"
    paths = []

    def request(method, url):
        paths.append(url)
        if "/commits/" in url:
            return httpx.Response(200, json={"sha": "a" * 40})
        if case == "missing":
            return httpx.Response(404)
        return httpx.Response(
            200,
            json={
                "tag_name": "v0.1.11"
                if case == "unscoped"
                else tag + ".other"
                if case == "wrong_tag"
                else tag,
                "draft": case == "draft",
                "prerelease": case not in {"stable", "unscoped"},
                "id": 50,
            },
        )

    github = SimpleNamespace(
        network_snapshot=lambda db, identity: {},
        client=lambda snapshot: SimpleNamespace(
            network=SimpleNamespace(request=request), base_url="https://api.github.com"
        ),
    )
    discoverer = GithubReleaseDiscoverer(
        app.state.sessions,
        github,
        nightly_project_id="another-project" if case == "unscoped" else project_id,
        nightly_tag=tag,
    )
    if case in {"valid", "unscoped"}:
        result = discoverer.discover(project_id)
        expected_tag = "v0.1.11" if case == "unscoped" else tag
        assert result["release"]["tag"] == expected_tag
        assert paths[1].endswith(f"/commits/refs%2Ftags%2F{expected_tag}")
    else:
        with pytest.raises(DomainError) as error:
            discoverer.discover(project_id)
        assert error.value.code == (
            "GITHUB_DISCOVERY_FAILED" if case == "missing" else "SOURCE_INVALID"
        )
        assert len(paths) == 1
    assert paths[0].endswith("/releases/latest" if case == "unscoped" else f"/releases/tags/{tag}")
