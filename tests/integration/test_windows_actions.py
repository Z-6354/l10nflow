import hashlib
import io
import stat
import zipfile
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from l10n_platform.adapters.github.actions import GithubWindowsActions
from l10n_platform.adapters.github.client import GithubClient
from l10n_platform.adapters.github.windows_artifact import verify_installer_archive
from l10n_platform.application.windows_collection import WindowsCollection
from l10n_platform.domain.errors import DomainError
from l10n_platform.network.client import NetworkClient
from l10n_platform.network.resolver import Egress
from l10n_platform.release.versioning import reserve
from l10n_platform.settings import Settings
from l10n_platform.storage.models import Artifact, BuildJob
from l10n_platform.storage.transactions import write_transaction

BRANCH = "l10nflow/candidate/2acaf95e-df53-4d63-a59c-c3bbbe752733"
REF = f"refs/heads/{BRANCH}"
SHA = "a" * 40
FILENAME = "T3-Code-1.2.3-x64.exe"


@pytest.fixture
def actions():
    client = Mock()
    run = {
        "id": 70,
        "workflow_id": 13,
        "head_sha": SHA,
        "head_branch": BRANCH,
        "event": "push",
        "repository": {"id": 23},
        "head_repository": {"id": 23},
        "status": "completed",
        "conclusion": "success",
    }
    artifact = {
        "id": 90,
        "name": "l10nflow-windows-x64",
        "size_in_bytes": 123,
        "digest": f"sha256:{'b' * 64}",
        "expired": False,
    }
    client.json.side_effect = [
        {"total_count": 1, "workflow_runs": [run]},
        {"total_count": 1, "artifacts": [artifact]},
    ]
    return (
        GithubWindowsActions(client, "owner", "repo", 23, 13, "test-token"),
        client,
        run,
        artifact,
    )


def test_actions_dispatch_matches_trusted_workflow_commit_and_candidate_title(actions):
    _, client, run, artifact = actions
    plan = {"workflow_sha": "d" * 40, "ref": "main", "version": "1.2.3", "send_started_at": 1000}
    plan["dispatch_id"] = "a" * 32
    run.update(
        head_sha=plan["workflow_sha"],
        head_branch="main",
        event="workflow_dispatch",
        display_title=f"l10nflow:{SHA}:1.2.3:{plan['dispatch_id']}",
    )
    client.json.side_effect = [
        {
            "total_count": 101,
            "workflow_runs": [
                {**run, "id": 100 + i, "display_title": f"l10nflow:{SHA}:1.2.3:{i:032x}"}
                for i in range(100)
            ],
        },
        {"total_count": 101, "workflow_runs": [run]},
        {"total_count": 1, "artifacts": [artifact]},
    ]
    service = GithubWindowsActions(client, "owner", "repo", 23, 13, "test-token", dispatch=plan)
    result = service.reconcile(REF, SHA)
    assert result["candidate_sha"] == SHA and result["actions_run_id"] == 70
    assert result["workflow_sha"] == plan["workflow_sha"]
    query = parse_qs(urlsplit(client.json.call_args_list[0].args[1]).query)
    assert query["head_sha"] == ["d" * 40] and query["event"] == ["workflow_dispatch"]
    assert query["created"] == [">=1970-01-01T00:15:40Z"]
    assert parse_qs(urlsplit(client.json.call_args_list[1].args[1]).query)["page"] == ["2"]


def test_actions_recovers_only_from_the_locked_windows_build(actions):
    service, client, _, _ = actions
    assert service.reconcile(REF, SHA) == {
        "state": "READY",
        "actions_run_id": 70,
        "artifact_id": 90,
        "archive_size": 123,
        "archive_digest": f"sha256:{'b' * 64}",
        "candidate_sha": SHA,
    }
    request = urlsplit(client.json.call_args_list[0].args[1])
    assert request.path == "/repos/owner/repo/actions/workflows/13/runs"
    assert parse_qs(request.query) == {
        "event": ["push"],
        "branch": [BRANCH],
        "head_sha": [SHA],
        "per_page": ["100"],
    }


@pytest.mark.parametrize(
    "field,value",
    [
        ("head_sha", "c" * 40),
        ("head_branch", "main"),
        ("event", "workflow_dispatch"),
        ("workflow_id", 14),
        ("head_repository", {"id": 99}),
    ],
)
def test_actions_rejects_wrong_build_identity(actions, field, value):
    service, client, run, _ = actions
    run[field] = value
    with pytest.raises(DomainError) as error:
        service.reconcile(REF, SHA)
    assert error.value.code == "SOURCE_CONFLICT"
    assert client.json.call_count == 1


@pytest.mark.parametrize(
    "status,conclusion,expected",
    [("in_progress", None, "WAITING"), ("completed", "cancelled", "FAILED")],
)
def test_actions_does_not_collect_before_build_success(actions, status, conclusion, expected):
    service, client, run, _ = actions
    run.update(status=status, conclusion=conclusion)
    assert service.reconcile(REF, SHA) == {"state": expected, "actions_run_id": 70}
    assert client.json.call_count == 1


@pytest.mark.parametrize("expired", [True, False])
def test_actions_rejects_expired_or_ambiguous_artifacts(actions, expired):
    service, client, run, artifact = actions
    artifact["expired"] = expired
    artifacts = [artifact] if expired else [artifact, {**artifact, "id": 91}]
    client.json.side_effect = [
        {"total_count": 1, "workflow_runs": [run]},
        {"total_count": len(artifacts), "artifacts": artifacts},
    ]
    with pytest.raises(DomainError) as error:
        service.reconcile(REF, SHA)
    assert error.value.code == "BUILD_INVALID"


@pytest.mark.parametrize("files", [[FILENAME], [FILENAME, "extra.exe"], ["../" + FILENAME]])
def test_archive_writes_only_the_exact_single_installer(tmp_path, files):
    archive, output = tmp_path / "artifact.zip", tmp_path / "installer.exe"
    contents = b"fixture payload"
    with zipfile.ZipFile(archive, "w") as zipped:
        for file in files:
            zipped.writestr(file, contents)
    raw = archive.read_bytes()
    receipt = {
        "archive_size": len(raw),
        "archive_digest": f"sha256:{hashlib.sha256(raw).hexdigest()}",
    }
    if files != [FILENAME]:
        with pytest.raises(DomainError) as error:
            verify_installer_archive(archive, output, receipt, "1.2.3")
        assert error.value.code == "BUILD_INVALID"
        assert not output.exists()
        return
    assert verify_installer_archive(archive, output, receipt, "1.2.3") == {
        "logical_name": FILENAME,
        "sha256": hashlib.sha256(contents).hexdigest(),
        "size": len(contents),
    }
    assert output.read_bytes() == contents
    with pytest.raises(DomainError) as error:
        verify_installer_archive(
            archive, output, {**receipt, "archive_digest": f"sha256:{SHA}"}, "1.2.3"
        )
    assert error.value.code == "ARTIFACT_MISMATCH"
    assert output.read_bytes() == contents


@pytest.mark.parametrize(
    "malformation", ["oversized_directory", "nul_name", "zip64_locator", "symlink"]
)
def test_archive_preflight_bounds_parser_and_requires_plain_exact_file(
    tmp_path, monkeypatch, malformation
):
    archive, output = tmp_path / "artifact.zip", tmp_path / "installer.exe"
    name = FILENAME + "X" if malformation == "nul_name" else FILENAME
    info = zipfile.ZipInfo(name)
    if malformation == "oversized_directory":
        info.comment = b"x" * 5000
    elif malformation == "zip64_locator":
        info.comment = b"PK\x06\x07" + b"x" * 16
    elif malformation == "symlink":
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr(info, b"fixture")
    raw = archive.read_bytes()
    if malformation == "nul_name":
        raw = raw.replace(name.encode(), FILENAME.encode() + b"\0")
        archive.write_bytes(raw)
    if malformation != "symlink":

        def must_not_construct(*args, **kwargs):
            pytest.fail("ZipFile was constructed before bounded preflight")

        monkeypatch.setattr(zipfile, "ZipFile", must_not_construct)
    receipt = {
        "archive_size": len(raw),
        "archive_digest": f"sha256:{hashlib.sha256(raw).hexdigest()}",
    }
    with pytest.raises(DomainError) as error:
        verify_installer_archive(archive, output, receipt, "1.2.3")
    assert error.value.code == "BUILD_INVALID"
    assert not output.exists()


@pytest.mark.parametrize("mode", ["valid", "bad_host", "overlong", "second_redirect", "expired"])
def test_actions_download_is_streamed_without_token_forwarding(tmp_path, mode):
    payload = b"archive bytes"
    requests = []
    target = "https://productionresultssa16.blob.core.windows.net/actions-results/a?sig=test"
    if mode == "bad_host":
        target = target.replace(".blob.core.windows.net", ".blob.core.windows.net.example.org")

    def handle(request):
        requests.append(request)
        if request.url.host == "api.github.com":
            assert request.url.path == "/repos/owner/repo/actions/artifacts/90/zip"
            assert request.headers["authorization"] == "Bearer fixture-token"
            return httpx.Response(302, headers={"Location": target})
        assert request.url.host == "productionresultssa16.blob.core.windows.net"
        assert request.url.raw_path == b"/actions-results/a?sig=test"
        assert "authorization" not in request.headers
        assert request.headers["accept-encoding"] == "identity"
        if mode == "second_redirect":
            return httpx.Response(302, headers={"Location": "https://example.org"})
        if mode == "expired":
            return httpx.Response(403)
        return httpx.Response(
            200, stream=httpx.ByteStream(payload + (b"x" if mode == "overlong" else b""))
        )

    def factory(**options):
        assert options.pop("proxy") == "http://127.0.0.1:3128"
        assert options["trust_env"] is False and options["follow_redirects"] is False
        return httpx.Client(transport=httpx.MockTransport(handle), **options)

    network = NetworkClient(None, None, {}, client_factory=factory)
    network.egresses = lambda: [Egress("http://127.0.0.1:3128", 5, "approved")]
    service = GithubWindowsActions(GithubClient(network), "owner", "repo", 23, 13, "fixture-token")
    path = tmp_path / "artifact.zip"
    codes = {
        "bad_host": "DESTINATION_DENIED",
        "overlong": "ARTIFACT_MISMATCH",
        "second_redirect": "ARTIFACT_MISMATCH",
        "expired": "NETWORK_UNAVAILABLE",
    }
    receipt = {"artifact_id": 90, "archive_size": len(payload)}
    if mode in codes:
        with pytest.raises(DomainError) as error:
            service.download(receipt, path)
        assert error.value.code == codes[mode]
        assert not path.exists()
    else:
        service.download(receipt, path)
        assert path.read_bytes() == payload
    assert len(requests) == (1 if mode == "bad_host" else 2)


def test_actions_redirect_response_uses_configured_byte_limit(tmp_path, monkeypatch):
    settings_path = tmp_path / "runtime.yaml"
    settings_path.write_text("github_redirect_max_bytes: 4\n")
    monkeypatch.setenv("L10NFLOW_RUNTIME_CONFIG", str(settings_path))
    monkeypatch.delenv("L10NFLOW_GITHUB_REDIRECT_MAX_BYTES", raising=False)
    settings = Settings(_env_file=None)
    assert "github_actions_redirect_max_bytes" not in Settings.model_fields

    def handle(request):
        assert request.url.host == "api.github.com"
        return httpx.Response(
            302,
            headers={
                "Location": "https://productionresultssa16.blob.core.windows.net/actions-results/a"
            },
            content=b"12345",
        )

    def factory(**options):
        options.pop("proxy")
        return httpx.Client(transport=httpx.MockTransport(handle), **options)

    network = NetworkClient(None, None, {}, client_factory=factory)
    network.egresses = lambda: [Egress("http://127.0.0.1:3128", 5, "approved")]
    service = GithubWindowsActions(
        GithubClient(network), "owner", "repo", 23, 13, "fixture-token", settings=settings
    )
    path = tmp_path / "artifact.zip"
    with pytest.raises(DomainError) as error:
        service.download({"artifact_id": 90, "archive_size": 8}, path)
    assert error.value.code == "RESPONSE_TOO_LARGE"
    assert not path.exists()


@pytest.mark.parametrize(
    "path,port",
    [
        ("/actions-results/../other", ""),
        ("/actions-results/%2e%2E/other", ""),
        ("/actions-results/x%2fy", ""),
        ("/actions-results/x%5cy", ""),
        ("/actions-results/%252e%252e/other", ""),
        ("/actions-results/a", ":bad"),
        ("/actions-results/a", ":65536"),
    ],
)
def test_actions_download_rejects_ambiguous_normalization_before_any_egress(tmp_path, path, port):
    client = NetworkClient(None, None, {})
    client.egresses = Mock(side_effect=AssertionError("must not reach an egress"))
    destination = tmp_path / "artifact.zip"
    url = f"https://productionresultssa16.blob.core.windows.net{port}{path}?sig=test"
    with pytest.raises(DomainError) as error:
        client.download_actions_blob(url, destination, size=1, maximum_bytes=2, guard=lambda: None)
    assert error.value.code == "DESTINATION_DENIED"
    assert not destination.exists()
    client.egresses.assert_not_called()


@pytest.mark.parametrize(
    "state",
    ["ready", "waiting", "invalid_binary", "false", "none", "truthy", "revoked", "read_timeout"],
)
def test_windows_collection_joins_reconciliation_download_verification_and_private_store(
    app, project, tmp_path, actions, state
):
    project_id = project["project_id"]
    builds = app.state.build_service
    with write_transaction(app.state.sessions) as db:
        release = reserve(db, project_id)
        release.version = "1.2.3"
        db.flush()
        job_id = builds.create(
            db,
            project_id,
            release.version,
            "windows",
            "x64",
            SHA,
            "sha256:" + "a" * 64,
            "installer",
        ).id
    adapter, client, run, artifact = actions
    if state == "waiting":
        run["status"] = "in_progress"
    fixture = io.BytesIO()
    payload = b"installer fixture"
    with zipfile.ZipFile(fixture, "w") as archive:
        archive.writestr(FILENAME, payload)
    raw = fixture.getvalue()
    artifact.update(size_in_bytes=len(raw), digest=f"sha256:{hashlib.sha256(raw).hexdigest()}")
    client.request.return_value = httpx.Response(302, headers={"Location": "https://fixture"})
    client.network.download_actions_blob.side_effect = lambda url, path, **kwargs: path.write_bytes(
        raw
    )
    if state == "read_timeout":
        client.json.side_effect = [
            {"total_count": 1, "workflow_runs": [run]},
            {"total_count": 1, "artifacts": [artifact]},
        ] * 2
        target = "https://productionresultssa16.blob.core.windows.net/actions-results/a?sig=test"
        client.request.return_value = httpx.Response(302, headers={"Location": target})
        attempts = []

        class Interrupted(httpx.SyncByteStream):
            def __iter__(self):
                yield raw[:8]
                raise httpx.ReadTimeout("fixture interrupted after a partial write")

        def blob(request):
            attempts.append(request)
            assert "authorization" not in request.headers
            return httpx.Response(
                200,
                headers={"Content-Length": str(len(raw))},
                stream=Interrupted() if len(attempts) == 1 else httpx.ByteStream(raw),
            )

        def factory(**options):
            options.pop("proxy")
            return httpx.Client(transport=httpx.MockTransport(blob), **options)

        network = NetworkClient(
            None,
            None,
            {},
            client_factory=factory,
            settings=builds.settings.model_copy(update={"download_chunk_bytes": 8}),
        )
        network.egresses = lambda: [Egress(None, 5, "approved")]
        client.network.download_actions_blob.side_effect = network.download_actions_blob

    read_checks = []

    def guard():
        read_checks.append(True)

    def verify_binary(path, version, *, guard):
        guard()
        assert version == "1.2.3" and path.read_bytes() == payload
        if state == "invalid_binary":
            raise DomainError("BUILD_INVALID", 409, "wrong PE identity")
        return {"false": False, "none": None, "truthy": 1}.get(state, True)

    def authorize(db, job):
        assert (job.id, job.project_id) == (job_id, project_id)
        if state == "revoked":
            raise DomainError("CREDENTIAL_REVOKED", 409, "revoked")

    collector = WindowsCollection(builds, tmp_path, verify_binary=verify_binary)
    kwargs = dict(
        job_id=job_id, ref=REF, candidate_sha=SHA, version="1.2.3", guard=guard, authorize=authorize
    )
    if state == "read_timeout":
        with pytest.raises(DomainError) as caught:
            collector.collect(adapter, **kwargs)
        assert (caught.value.code, caught.value.retryable) == ("NETWORK_UNAVAILABLE", True)
        assert not list(tmp_path.glob("windows-collection-*"))
        with app.state.sessions() as db:
            assert db.get(BuildJob, job_id).state == "PENDING"
        assert collector.collect(adapter, **kwargs)["state"] == "VERIFIED"
        assert client.request.call_count == len(attempts) == 2
    elif state in ("invalid_binary", "false", "none", "truthy", "revoked"):
        with pytest.raises(DomainError) as caught:
            collector.collect(adapter, **kwargs)
        assert caught.value.code == (
            "CREDENTIAL_REVOKED" if state == "revoked" else "BUILD_INVALID"
        )
    else:
        result = collector.collect(adapter, **kwargs)
        assert result["state"] == ("WAITING" if state == "waiting" else "VERIFIED")
        if state == "ready":
            with app.state.sessions() as db:
                row = db.get(Artifact, result["artifacts"][0]["artifact_id"])
                assert (row.visibility, row.stage, row.candidate_sha) == (
                    "private",
                    "unsigned",
                    SHA,
                )
                assert app.state.artifact_store.path_for(row).read_bytes() == payload
    if state == "waiting":
        client.network.download_actions_blob.assert_not_called()
    assert read_checks and not list(tmp_path.glob("windows-collection-*"))
    with app.state.sessions() as db:
        assert db.get(BuildJob, job_id).state == (
            "VERIFIED" if state in {"ready", "read_timeout"} else "PENDING"
        )
