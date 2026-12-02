import io
import os
import time
import zipfile

import pytest

from l10n_platform.adapters.deploy.web_atomic import extract_archive
from l10n_platform.api.ratelimit import FixedWindowLimiter
from l10n_platform.api.routes.downloads import stream
from l10n_platform.artifacts.maintenance import prune
from l10n_platform.artifacts.store import ArtifactStore
from l10n_platform.domain.errors import DomainError
from l10n_platform.settings import Settings


def test_artifact_stream_uses_environment_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv("L10NFLOW_ARTIFACT_MAX_BYTES", "5")
    monkeypatch.setenv("L10NFLOW_ARTIFACT_CHUNK_BYTES", "2")
    settings = Settings()
    store = ArtifactStore(tmp_path, settings=settings)
    reads = []

    class Source(io.BytesIO):
        def read(self, size):
            reads.append(size)
            return super().read(size)

    with pytest.raises(DomainError, match="ARTIFACT_INVALID"):
        store.put_stream(None, "project", Source(b"123456"), "web_bundle")
    assert reads == [2, 2, 2]
    assert not list((tmp_path / ".staging").iterdir())


def test_cleanup_uses_configured_age(app):
    settings = app.state.settings
    settings.artifact_cleanup_hours = 1
    store = app.state.artifact_store
    blob = store.root / "sha256" / ("a" * 64)
    blob.parent.mkdir()
    blob.write_bytes(b"orphan")
    old = time.time() - 7200
    os.utime(blob, (old, old))
    prune(store, app.state.sessions, apply=True)
    assert not blob.exists()


def test_web_archive_respects_configured_expanded_limit(tmp_path):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("index.html", "1234")
    with pytest.raises(DomainError, match="DEPLOY_INVALID"):
        extract_archive(archive, tmp_path, settings=Settings(deploy_max_uncompressed_bytes=3))
    assert not (tmp_path / "index.html").exists()


def test_download_chunks_and_retry_after_are_configurable():
    finished = []
    result = stream(io.BytesIO(b"abcde"), 1, 4, lambda *args: finished.append(args), chunk_bytes=3)
    assert list(result) == [b"bcd", b"e"]
    assert finished == [(True, 4)]

    limiter = FixedWindowLimiter(max_entries=2, window_seconds=7)
    assert limiter.allow("public", "client", 1, now=12) == (True, 2)
    assert limiter.allow("public", "client", 1, now=13) == (False, 1)
    assert limiter.allow("public", "client", 1, now=14) == (True, 7)
