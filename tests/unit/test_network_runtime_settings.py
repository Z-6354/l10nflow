from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import urlsplit

import httpx
import pytest

from l10n_platform.adapters.github.client import GithubClient
from l10n_platform.adapters.sources.git_https import command_runner
from l10n_platform.application.github_service import GithubService
from l10n_platform.application.onboarding import inspect_repository
from l10n_platform.application.run_service import RunService
from l10n_platform.domain.errors import DomainError
from l10n_platform.network.client import NetworkClient
from l10n_platform.network.resolver import actions_artifact_url
from l10n_platform.settings import Settings
from l10n_platform.workers.runner_main import run_workers

REPO = "/repos/pingdotgg/t3code"
HEAD = "a" * 40
CATALOG = "apps/web/src/i18n/translations/en.json"


def catalog(path):
    return {"path": path, "type": "blob", "mode": "100644", "size": 42}


def network(settings, handler, *, options=None):
    def create(**kwargs):
        if options is not None:
            options.update(kwargs)
        return httpx.Client(transport=httpx.MockTransport(handler), **kwargs)

    return NetworkClient(
        nullcontext, None, {"mode": "direct"}, client_factory=create, settings=settings
    )


def repository_response(request, tree_handler):
    path = request.url.path.removeprefix("/api/v3")
    if path == REPO:
        return httpx.Response(
            200, json={"full_name": "pingdotgg/t3code", "private": False, "default_branch": "main"}
        )
    if path == f"{REPO}/releases/latest":
        return httpx.Response(404)
    if path.startswith(f"{REPO}/commits/"):
        return httpx.Response(200, json={"sha": HEAD})
    assert path.startswith(f"{REPO}/git/trees/")
    return tree_handler(path.rsplit("/", 1)[1], request.url.params.get("recursive"))


def test_large_monorepo_tree_gets_its_own_response_limit():
    settings = Settings(github_api_base_url="https://github-api.example/api/v3")
    entries = [
        {**catalog(f"irrelevant/{index:05d}-{'x' * 100}"), "sha": HEAD} for index in range(11000)
    ]
    body = httpx.Response(200, json={"truncated": False, "tree": [*entries, catalog(CATALOG)]})
    assert (
        settings.network_max_response_bytes
        < len(body.content)
        < settings.github_tree_max_response_bytes
    )

    def tree(sha, recursive):
        assert (sha, recursive) == (HEAD, "1")
        return body

    client = GithubClient(
        network(settings, lambda req: repository_response(req, tree)), settings=settings
    )
    with pytest.raises(DomainError) as exc:
        client.json("GET", f"{REPO}/git/trees/{HEAD}?recursive=1", None)
    assert exc.value.code == "RESPONSE_TOO_LARGE"

    inspection = inspect_repository(client, "pingdotgg/t3code")
    assert inspection.catalogs == [CATALOG]
    assert inspection.platforms == ["web"]


@pytest.mark.parametrize("reason", ["size", "truncated"])
def test_git_tree_fallback_walks_only_known_catalog_ancestors(reason):
    settings = Settings(github_tree_max_response_bytes=1024)
    dirs = (HEAD, *(digit * 40 for digit in "bcdef"))
    subtrees = dict(zip(dirs, CATALOG.split("/"), strict=True))
    visited = []

    def tree(sha, recursive):
        if recursive:
            if reason == "size":
                return httpx.Response(200, content=b"x" * 1025)
            return httpx.Response(200, json={"truncated": True, "tree": [catalog("partial")]})
        visited.append(sha)
        name = subtrees[sha]
        if sha == dirs[-1]:
            entries = [catalog(name)]
        else:
            entries = [{"path": name, "sha": dirs[dirs.index(sha) + 1], "type": "tree"}]
        entries.append({"path": "unrelated", "sha": "1" * 40, "type": "tree"})
        return httpx.Response(200, json={"truncated": False, "tree": entries})

    client = GithubClient(
        network(settings, lambda req: repository_response(req, tree)), settings=settings
    )
    assert inspect_repository(client, "pingdotgg/t3code").catalogs == [CATALOG]
    assert visited == list(dirs)

    limited = settings.model_copy(update={"github_tree_max_directory_requests": 2})
    client = GithubClient(
        network(limited, lambda req: repository_response(req, tree)), settings=limited
    )
    visited.clear()
    with pytest.raises(DomainError) as exc:
        inspect_repository(client, "pingdotgg/t3code")
    assert exc.value.code == "SOURCE_LIMIT_EXCEEDED"
    assert visited == list(dirs[:2])


def test_configured_network_origin_limits_and_headers(monkeypatch):
    monkeypatch.setenv("L10NFLOW_NETWORK_MAX_RESPONSE_BYTES", "7")
    monkeypatch.setenv("L10NFLOW_GITHUB_ALLOWED_HOSTS", '["download.example"]')
    settings = Settings(
        github_api_base_url="https://github-api.example/api/v3/",
        github_uploads_base_url="https://github-upload.example/upload/",
        github_api_version="2026-01-01",
        http_user_agent="test-ua",
        network_connect_timeout_seconds=1.5,
        direct_egress_timeout_seconds=9,
        github_actions_artifact_host_pattern=r"actions\.example",
    )
    options, requests = {}, []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, content=b'{"a":1}\n')

    transport = network(settings, handler, options=options)
    client = GithubClient(transport, settings=settings)
    assert (
        GithubService(nullcontext, None, settings).client({"mode": "direct"}).network.settings
        is settings
    )
    with pytest.raises(DomainError) as exc:
        client.json("GET", "/meta", "token")
    assert exc.value.code == "RESPONSE_TOO_LARGE"
    assert client.json("GET", "/meta", "token", maximum_bytes=8) == {"a": 1}
    assert requests[-1].url == "https://github-api.example/api/v3/meta"
    assert requests[-1].headers["user-agent"] == "test-ua"
    assert requests[-1].headers["x-github-api-version"] == "2026-01-01"
    assert requests[-1].headers["authorization"] == "Bearer token"
    assert options["timeout"].connect == 1.5 and options["timeout"].read == 9
    transport.request(
        "POST",
        "https://github-upload.example/upload/repos/a/b/releases/1/assets",
        token="token",
        purpose="github_release_upload",
        maximum_bytes=8,
    )
    assert requests[-1].url.host == "github-upload.example"
    allowed = actions_artifact_url(
        "https://actions.example/actions-results/run?sig=mock", settings=settings
    )
    assert allowed.host == "actions.example"
    for url, purpose in (
        ("https://api.github.com/meta", "github"),
        ("https://download.example/file", "github"),
        ("https://github-upload.example/unrelated/repos/a/b", "github_release_upload"),
    ):
        with pytest.raises(DomainError) as exc:
            transport.request("POST", url, token="token", purpose=purpose)
        assert exc.value.code == "DESTINATION_DENIED"
    assert len(requests) == 3


def test_github_page_limits_and_backoff_follow_settings():
    settings = Settings(
        github_per_page=2,
        github_max_pages=2,
        github_rate_limit_default_retry_seconds=5,
        github_rate_limit_max_retry_seconds=13,
    )
    transport = Mock()
    transport.request.side_effect = [
        httpx.Response(200, json=[1, 2]),
        httpx.Response(200, json=[3]),
    ]
    client = GithubClient(transport, settings=settings)
    assert client.pages("/repos/a/b/releases", None) == [1, 2, 3]
    assert [urlsplit(call.args[1]).query for call in transport.request.call_args_list] == [
        "per_page=2&page=1",
        "per_page=2&page=2",
    ]
    for headers, delay in [({}, 5), ({"Retry-After": "600"}, 13)]:
        with pytest.raises(DomainError) as exc:
            GithubClient.check(httpx.Response(429, headers=headers), settings=settings)
        assert exc.value.retry_after == delay


def test_worker_poll_and_run_tick_use_settings():
    settings = Settings(runner_concurrency=2, worker_poll_interval_seconds=0.125)
    stop = Mock()
    stop.is_set.side_effect = [False, True]
    app = Mock()
    app.claim.return_value = []
    run_workers(app, settings.runner_concurrency, stop, settings=settings)
    app.claim.assert_called_once_with(2)
    stop.wait.assert_called_once_with(0.125)

    run = Mock(settings=settings)
    run.claim.return_value = [("run", "token")]
    assert RunService.tick(run) == 2
    assert run.execute.call_count == 2


def test_git_stdout_limit_uses_settings():
    with pytest.raises(DomainError) as exc:
        command_runner(["git", "--version"], settings=Settings(git_max_stdout_bytes=4))
    assert exc.value.code == "SOURCE_LIMIT_EXCEEDED"


def test_github_api_and_upload_defaults_are_defined_only_in_settings():
    package = Path(__file__).resolve().parents[2] / "src" / "l10n_platform"
    matches = [
        path.relative_to(package).as_posix()
        for path in package.rglob("*.py")
        if path != package / "settings.py"
        and any(
            host in path.read_text()
            for host in ("https://api.github.com", "https://uploads.github.com")
        )
    ]
    assert matches == []
