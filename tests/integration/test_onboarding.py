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
from l10n_platform.policies import LOCALIZATION, RELEASE
from l10n_platform.storage.models import Operation, Project, ResourcePool

PREFIX = "/api/admin/v1"


@pytest.mark.parametrize("tagged", [False, True])
@pytest.mark.parametrize("public, locale", [(False, None), (True, "fr-CA")])
def test_onboard_runs_controller_scheduler_and_catalog_publication(
    app, admin, m1, m2, monkeypatch, tmp_path, public, tagged, locale
):
    if locale:
        (tmp_path / "translation.yaml").write_text(
            'version: test-override\nsystem: "Translate into $target_language ($locale)."\n',
            encoding="utf-8",
        )
        monkeypatch.setattr(app.state.settings, "translation_prompts_dir", tmp_path)
    git = m1["git"]
    catalog_dir = LOCALIZATION.generic_catalog.directories[0]
    source_path = f"{catalog_dir}/en.json"
    path = m1["source"] / source_path
    path.parent.mkdir(parents=True)
    update_path = "custom/builder.yaml"
    update_file = m1["source"] / update_path
    update_file.parent.mkdir(exist_ok=True)
    update_file.write_text(
        "release:\n  publish: {provider: generic, url: https://old.example/feed}\n",
        encoding="utf-8",
    )
    path.write_text('{"actions": {"save": "Save"}}')
    git("add", ".")
    git("commit", "-m", "Add locale")
    head = git("rev-parse", "HEAD")
    if tagged:
        git("tag", "v2.0.0")
    latest_sha = head
    latest_id = 201
    discovery_reads = []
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
            discovery_reads.append(request.url.path)
            if tagged:
                return httpx.Response(
                    200,
                    json={
                        "id": latest_id,
                        "tag_name": f"v{latest_id - 199}.0.0",
                        "draft": False,
                        "prerelease": False,
                    },
                )
            return httpx.Response(404, json={})
        if request.url.path.startswith(base + "/commits/"):
            return httpx.Response(200, json={"sha": latest_sha})
        if request.url.path == base + f"/git/trees/{head}":
            return httpx.Response(
                200,
                json={
                    "truncated": False,
                    "tree": [
                        {
                            "path": source_path,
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
    if locale:
        body["locale"] = locale
    target = f"{catalog_dir}/{locale or LOCALIZATION.default_locale}.json"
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
    with app.state.sessions.begin() as db:
        project = db.get(Project, pid)
        assert not project.enabled
        if public:
            # An operation queued before the shared-build rollout has no shared-build marker.
            project.onboarding = {
                k: v for k, v in project.onboarding.items() if k != "shared_build"
            }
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

    # The branch or latest release advances before the controller imports history.
    path.write_text('{"actions": {"other": "Other"}}')
    git("add", ".")
    git("commit", "-m", "Advance upstream during onboarding")
    latest_sha = git("rev-parse", "HEAD")
    latest_id = 202
    if tagged:
        git("tag", "v3.0.0")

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
    assert scheduler.tick(now=1000) == 1
    assert len(discovery_reads) == 1
    assert runs.tick() == 1
    (run,) = admin.get(f"{PREFIX}/projects/{pid}/runs").json()["data"]
    assert run["state"] == "SUCCEEDED", run
    system = m2["fake"].bodies[-1]["messages"][0]["content"]
    assert system.startswith(
        "Translate into fr-CA (fr-CA)." if locale else "You translate user-interface strings"
    )
    detected = next(step["result"] for step in run["steps"] if step["name"] == "EXTRACT")[
        "detected_update_sources"
    ]
    if catalog_dir == "custom/messages":
        assert [item["path"] for item in detected] == [update_path]
    receipt = next(step["result"] for step in run["steps"] if step["name"] == "COMMIT")
    assert receipt["source_head"] == head != latest_sha
    assert git("--git-dir", str(m1["target"]), "rev-parse", f"{receipt['candidate_ref']}^") == head
    catalog = git("--git-dir", str(m1["target"]), "show", f"{receipt['candidate_ref']}:{target}")
    assert '"save"' in catalog and '"other"' not in catalog
    page = admin.get(f"/api/public/v1/projects/{slug}")
    if public:
        (release,) = page.json()["data"]["current_releases"]
        assert release["version"] == f"{RELEASE.version_series}.1"
        (artifact,) = release["files"]
        download = admin.get(artifact["url"])
        assert download.status_code == 200
        with zipfile.ZipFile(io.BytesIO(download.content)) as archive:
            assert "中文" in archive.read(target).decode()
    else:
        assert page.status_code == 404
        assert run["steps"][-1]["result"]["state"] == "AWAITING_APPROVAL"

    assert scheduler.tick(now=1900) == 1
    assert len(discovery_reads) == 2


def test_onboard_options_reflect_configured_locale(admin):
    response = admin.get("/api/admin/v1/projects/onboard/options")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["default_locale"]
    assert data["t3_locale"]
    assert any(item["code"] == data["default_locale"] for item in data["locales"])
    assert any(item["code"] == data["t3_locale"] for item in data["locales"])
