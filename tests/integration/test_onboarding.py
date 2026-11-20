import io
import zipfile
from functools import partial

import httpx
import pytest

from l10n_platform.adapters.sources.git_https import GitHttpsSource, command_runner
from l10n_platform.application.candidate_delivery import GithubCandidateDelivery
from l10n_platform.application.upstream_release_source import UpstreamReleaseSource
from l10n_platform.orchestration.github_discovery import GithubReleaseDiscoverer
from l10n_platform.orchestration.scheduler import Scheduler
from l10n_platform.storage.models import Operation, Project, ResourcePool

PREFIX = "/api/admin/v1"


@pytest.mark.parametrize("public", [False, True])
def test_onboard_runs_controller_scheduler_and_catalog_publication(
    app, admin, m1, m2, monkeypatch, public
):
    git = m1["git"]
    path = m1["source"] / "locales/en.json"
    path.parent.mkdir()
    path.write_text('{"actions": {"save": "Save"}}')
    git("add", ".")
    git("commit", "-m", "Add locale")
    head = git("rev-parse", "HEAD")
    # No release means discovery follows the verified default branch commit.
    fake = m1["fake"]
    original = fake.handle
    base = "/repos/example/catalog"

    def github(request):
        if request.url.path == base:
            return httpx.Response(
                200,
                json={"full_name": "example/catalog", "private": False, "default_branch": "main"},
            )
        if request.url.path == base + "/releases/latest":
            return httpx.Response(404, json={})
        if request.url.path.startswith(base + "/commits/"):
            return httpx.Response(200, json={"sha": head})
        if request.url.path == base + f"/git/trees/{head}":
            return httpx.Response(
                200,
                json={
                    "truncated": False,
                    "tree": [
                        {
                            "path": "locales/en.json",
                            "type": "blob",
                            "mode": "100644",
                            "size": path.stat().st_size,
                        },
                    ],
                },
            )
        return original(request)

    monkeypatch.setattr(fake, "handle", github)
    with app.state.sessions.begin() as db:
        db.get(ResourcePool, m2["pool"]["id"]).project_id = None
    body = {"repository": "example/catalog", "public": public}
    response = admin.post(
        f"{PREFIX}/projects/onboard", json=body, headers={"Idempotency-Key": "onboarding-example"}
    )
    assert response.status_code == 202, response.text
    data = response.json()["data"]
    assert (
        admin.post(
            f"{PREFIX}/projects/onboard",
            json=body,
            headers={"Idempotency-Key": "onboarding-example"},
        ).json()["data"]
        == data
    )
    pid = data["project_id"]
    with app.state.sessions() as db:
        project = db.get(Project, pid)
        assert not project.enabled
        remote = f"https://github.com/{project.owner}/{project.repo_name}.git"
        slug = project.slug

    def local_git(args, *, env, **options):
        remotes = {
            "https://github.com/example/catalog": m1["source"].as_uri(),
            "https://github.com/example/catalog.git": m1["source"].as_uri(),
            remote: m1["target"].as_uri(),
        }
        return command_runner(
            [remotes.get(arg, arg) for arg in args],
            env={**env, "GIT_ALLOW_PROTOCOL": "file"},
            **options,
        )

    source_factory = partial(GitHttpsSource, runner=local_git)
    app.state.project_service.source_factory = source_factory
    assert app.state.project_service.step(data["operation_id"])
    with app.state.sessions() as db:
        assert db.get(Operation, data["operation_id"]).state == "SUCCEEDED"
        assert db.get(Project, pid).enabled
    assert fake.creations == 1 and fake.repository["private"] is True
    sessions, settings, service = app.state.sessions, app.state.settings, app.state.github
    runs = app.state.runs
    runs.release_source = UpstreamReleaseSource(
        sessions, service, settings, source_factory=source_factory
    )
    runs.candidate_delivery = GithubCandidateDelivery(
        sessions, service, settings, source_factory=source_factory
    )
    runs.artifact_store = app.state.artifact_store
    scheduler = Scheduler(sessions, settings, GithubReleaseDiscoverer(sessions, service), runs=runs)
    assert scheduler.tick() == 1
    assert runs.tick() == 1
    (run,) = admin.get(f"{PREFIX}/projects/{pid}/runs").json()["data"]
    assert run["state"] == "SUCCEEDED", run
    receipt = next(step["result"] for step in run["steps"] if step["name"] == "COMMIT")
    assert git(
        "--git-dir", str(m1["target"]), "show", f"{receipt['candidate_ref']}:locales/zh-CN.json"
    )
    page = admin.get(f"/api/public/v1/projects/{slug}")
    if public:
        (release,) = page.json()["data"]["current_releases"]
        (artifact,) = release["files"]
        download = admin.get(artifact["url"])
        assert download.status_code == 200
        with zipfile.ZipFile(io.BytesIO(download.content)) as archive:
            assert "中文" in archive.read("locales/zh-CN.json").decode()
    else:
        assert page.status_code == 404
        assert run["steps"][-1]["result"]["state"] == "AWAITING_APPROVAL"
