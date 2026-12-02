import hashlib
import json
import time
import zipfile
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from l10n_platform.adapters.kaggle import KaggleRunner, write_notebook
from l10n_platform.application import preview_build
from l10n_platform.application.preview_build import MOBILE_CATALOG, PreviewBuild
from l10n_platform.domain.config import ScheduleConfig, digest
from l10n_platform.domain.errors import DomainError
from l10n_platform.storage.models import Artifact, Project, Run


def test_kaggle_notebook_uses_private_networked_config_and_length_limit(tmp_path):
    token_file = tmp_path / "token"
    token_file.write_text("fixture-token")
    runner = KaggleRunner("kaggle", token_file, "fixture")
    notebook = runner.notebook(str(uuid4()))
    write_notebook(tmp_path, notebook, {"catalog": {"key": "中文\n'\""}})
    metadata = json.loads((tmp_path / "kernel-metadata.json").read_text())
    assert metadata["is_private"] and metadata["enable_internet"]
    assert metadata["id"] == notebook and len(metadata["title"]) <= 50
    code = (tmp_path / "build.py").read_text()
    assert "fixture-token" not in code
    compile(code, "build.py", "exec")
    assert ScheduleConfig().build_execution == "cloud"


@pytest.mark.parametrize(
    "fault", [None, "corrupt", "expired_during_download", "expired_before_import", "over_limit"]
)
def test_cloud_android_submission_recovery_and_private_download(
    app, admin, project, fault, monkeypatch, tmp_path
):
    pid = project["project_id"]
    rid = str(uuid4())
    sha = "a" * 40
    catalogs = {MOBILE_CATALOG: {"abcd1234": "设置"}}
    now = int(time.time())
    clock = [now]
    monkeypatch.setattr(preview_build, "time", SimpleNamespace(time=lambda: clock[0]))
    with app.state.sessions.begin() as db:
        db.get(Project, pid).enabled = True
        db.add(
            Run(
                id=rid,
                project_id=pid,
                created_at=now,
                updated_at=now,
                spec={"source_head": sha, "frozen_catalogs": catalogs},
            )
        )
    remote = Mock()
    limited_runner = oversized_receipt_runner(tmp_path) if fault == "over_limit" else None
    remote.notebook.return_value = (limited_runner or KaggleRunner(None, None, "fixture")).notebook(
        rid
    )
    remote.status.side_effect = ["RUNNING", "READY"]

    def submit(notebook, spec, *, guard, authorize_send):
        assert spec["catalog"] == catalogs[MOBILE_CATALOG]
        guard()
        authorize_send()
        # The subprocess polls its guard after the submission checkpoint commits.
        guard()
        raise DomainError("KAGGLE_UNAVAILABLE", 503, "ambiguous submit", retryable=True)

    download_dirs = []

    def download(notebook, directory, *, guard):
        download_dirs.append(directory)
        if limited_runner:
            return limited_runner.download(notebook, directory, guard=guard)
        if fault == "expired_during_download":
            clock[0] += 7200
        guard()
        output = directory / "app-release.apk"
        with zipfile.ZipFile(output, "w") as apk:
            apk.writestr("AndroidManifest.xml", b"manifest")
            apk.writestr("classes.dex", b"dex contents")
        receipt = {
            "run_id": rid,
            "source_sha": sha,
            "catalog_digest": digest(catalogs[MOBILE_CATALOG]),
            "size": output.stat().st_size,
            "remote_seconds": 4,
            "sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
        }
        if fault == "corrupt":
            receipt["catalog_digest"] = "sha256:modified"
        (directory / "receipt.json").write_text(json.dumps(receipt))
        if fault == "expired_before_import":
            clock[0] += 7200

    remote.submit.side_effect = submit
    remote.download.side_effect = download
    build = PreviewBuild(app.state.sessions, app.state.settings, app.state.artifact_store, remote)

    def tick():
        return build.tick(
            "android", rid, fence=lambda db: db.get(Run, rid), frozen_digest=digest(catalogs)
        )

    with pytest.raises(DomainError) as ambiguous:
        tick()
    assert ambiguous.value.code == "KAGGLE_UNAVAILABLE"
    clock[0] += 2
    assert tick()["state"] == "WAITING"
    clock[0] += 4
    if fault:
        with pytest.raises(DomainError) as mismatch:
            tick()
        expected = {"corrupt": "ARTIFACT_MISMATCH", "over_limit": "KAGGLE_UNAVAILABLE"}
        assert mismatch.value.code == expected.get(fault, "BUILD_INVALID")
        with app.state.sessions() as db:
            assert db.scalar(select(Artifact)) is None
    else:
        result = tick()
        assert result["state"] == "VERIFIED"
        assert tick() == result
        stats = admin.get("/api/admin/v1/stats/kaggle", params={"run_id": rid}).json()["data"]
        assert stats["dispatch"]["samples"] == stats["observed_queue"]["samples"] == 0
        assert stats["remote"] == {"samples": 1, "average_seconds": 4.0}
        assert stats["total"] == {"samples": 1, "average_seconds": 6.0}
        assert result["timing"]["running_observed_at"] == now + 2
        path = f"/api/admin/v1/runs/{rid}/preview/android"
        response = admin.get(path)
        assert response.status_code == 200
        assert hashlib.sha256(response.content).hexdigest() == result["sha256"]
        anonymous = TestClient(app, base_url="https://testserver")
        assert anonymous.get(path).status_code == 401
        assert (
            anonymous.get(f"/downloads/{result['artifact_id']}/app-release.apk").status_code == 404
        )
    remote.submit.assert_called_once()
    remote.download.assert_called_once()
    assert all(not directory.exists() for directory in download_dirs)


def oversized_receipt_runner(tmp_path):
    cli = tmp_path / "kaggle"
    cli.write_text(
        '#!/bin/sh\nwhile [ "$1" != "-p" ]; do shift; done\n'
        'dd if=/dev/zero of="$2/receipt.json" bs=8192 count=1 2>/dev/null\n',
        encoding="utf-8",
    )
    cli.chmod(0o700)
    token_file = tmp_path / "token"
    token_file.write_text("fixture-token", encoding="utf-8")
    return KaggleRunner(str(cli), token_file, "fixture")


def test_kaggle_caps_receipt_size_before_download_finishes(tmp_path):
    runner = oversized_receipt_runner(tmp_path)
    output = tmp_path / "output"
    output.mkdir()
    with pytest.raises(DomainError) as error:
        runner.download(runner.notebook(str(uuid4())), output, guard=lambda: None)
    assert error.value.code == "KAGGLE_UNAVAILABLE"
    assert (output / "receipt.json").stat().st_size == 4096
    assert not (output / "app-release.apk").exists()


def test_kaggle_discards_unfiltered_log_under_receipt_limit(tmp_path, monkeypatch):
    cli = tmp_path / "kaggle"
    cli.write_text(
        "#!/bin/sh\nset -e\nslug=${3%/1}\nslug=${slug#*/}\n"
        'dd if=/dev/zero of="$5/$slug.log" bs=8192 count=1 2>/dev/null\n'
        """printf '%s' '{"size":3}' > "$5/receipt.json"\n""",
        encoding="utf-8",
    )
    cli.chmod(0o700)
    token_file = tmp_path / "token"
    token_file.write_text("fixture-token", encoding="utf-8")
    runner = KaggleRunner(str(cli), token_file, "fixture")
    output = tmp_path / "output"
    output.mkdir()
    monkeypatch.setattr("l10n_platform.adapters.kaggle.apk_url", lambda *args, settings: "fixture")

    def transfer(url, destination, size, guard, *, proxy, settings):
        assert settings is runner.settings
        assert (url, size, proxy) == ("fixture", 3, None)
        destination.write_bytes(b"apk")

    monkeypatch.setattr("l10n_platform.adapters.kaggle.download_apk", transfer)
    runner.download(runner.notebook(str(uuid4())), output, guard=lambda: None)
    assert sorted(path.name for path in output.iterdir()) == ["app-release.apk", "receipt.json"]


def test_local_android_uses_configured_command_without_calling_kaggle(app, project, tmp_path):
    project_id = project["project_id"]
    run_id = str(uuid4())
    catalogs = {MOBILE_CATALOG: {"abcd1234": "设置"}}
    now = int(time.time())
    with app.state.sessions.begin() as db:
        db.get(Project, project_id).enabled = True
        db.add(
            Run(
                id=run_id,
                project_id=project_id,
                created_at=now,
                updated_at=now,
                spec={
                    "source_head": "a" * 40,
                    "frozen_catalogs": catalogs,
                    "build_execution": "local",
                },
            )
        )
    kaggle = Mock()
    local = Mock()
    settings = app.state.settings
    settings.android_local_build_command = None
    build = PreviewBuild(
        app.state.sessions, settings, app.state.artifact_store, kaggle, runner=local
    )

    def tick():
        return build.tick(
            "android", run_id, fence=lambda db: db.get(Run, run_id), frozen_digest=digest(catalogs)
        )

    with pytest.raises(DomainError) as blocked:
        tick()
    assert blocked.value.code == "CONFIG_BLOCKED"
    executable = tmp_path / "android-runner"
    executable.touch(mode=0o700)
    settings.android_local_build_command = executable

    def stage_fixture(argv, *, cwd, env, timeout, guard):
        guard()
        assert argv[0] == str(executable)
        assert "KAGGLE_API_TOKEN" not in env
        request = json.loads((cwd / "request.json").read_text())
        assert request["catalog"] == catalogs[MOBILE_CATALOG]
        apk = cwd / "app-release.apk"
        with zipfile.ZipFile(apk, "w") as zipped:
            zipped.writestr("AndroidManifest.xml", "fixture manifest")
            zipped.writestr("classes.dex", "fixture dex")
        receipt = {key: request[key] for key in ("run_id", "source_sha", "catalog_digest")}
        receipt.update(size=apk.stat().st_size, sha256=hashlib.sha256(apk.read_bytes()).hexdigest())
        (cwd / "receipt.json").write_text(json.dumps(receipt))

    local.side_effect = stage_fixture
    assert tick()["provider"] == "local"
    local.assert_called_once()
    assert not kaggle.mock_calls
