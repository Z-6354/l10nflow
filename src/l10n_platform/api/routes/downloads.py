import contextlib
import re
import time
from types import SimpleNamespace

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response, StreamingResponse

from l10n_platform.domain.errors import DomainError
from l10n_platform.release import windows_download
from l10n_platform.storage.models import Artifact, DownloadEvent, Project, Release
from l10n_platform.storage.transactions import write_transaction

router = APIRouter(tags=["downloads"])
CONTENT_TYPES = {
    "web_bundle": "application/zip",
    "language_pack_zip": "application/zip",
    "language_pack": "application/json",
    "installer": "application/octet-stream",
}
SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]")
MAX_DIGITS = 18


def parse_range(header, size):
    if not header:
        return None
    if not header.startswith("bytes=") or "," in header:
        raise DomainError("RANGE_INVALID", 416, "不支持的多段或非法 Range")
    spec = header[6:]
    if "-" not in spec:
        raise DomainError("RANGE_INVALID", 416, "Range 缺少连字符")
    start_text, separator, end_text = spec.partition("-")
    if separator != "-" or (not start_text and not end_text):
        raise DomainError("RANGE_INVALID", 416, "Range 语法无效")
    if start_text and (len(start_text) > MAX_DIGITS or not start_text.isdigit()):
        raise DomainError("RANGE_INVALID", 416, "Range 起点无效")
    if end_text and (len(end_text) > MAX_DIGITS or not end_text.isdigit()):
        raise DomainError("RANGE_INVALID", 416, "Range 终点无效")
    if not start_text:
        length = int(end_text)
        if length <= 0:
            raise DomainError("RANGE_INVALID", 416, "Range 长度无效")
        return max(0, size - length), size - 1
    start = int(start_text)
    end = int(end_text) if end_text else size - 1
    if start >= size or end < start:
        raise DomainError("RANGE_INVALID", 416, "Range 超出制品大小")
    return start, min(end, size - 1)


def _start(sessions, artifact_id, range_header, if_none_match):
    """Validate and persist a started download before any bytes are streamed.

    Retention skips artifacts with a fresh ``started`` event, so a concurrent
    publish cannot delete the artifact between this read and the final event.
    A matching ETag transfers no bytes and records no event.
    """
    with write_transaction(sessions) as db:
        artifact = db.get(Artifact, artifact_id)
        if artifact is None or artifact.visibility != "public" or artifact.release_id is None:
            raise DomainError("NOT_FOUND", 404, "制品不存在")
        release = db.get(Release, artifact.release_id)
        if release is None or release.state != "PUBLISHED":
            raise DomainError("NOT_FOUND", 404, "制品不存在")
        website_only = windows_download.website_only(release)
        if website_only:
            project = db.get(Project, release.project_id)
            if project is None or not project.enabled or project.page_visibility != "public":
                raise DomainError("NOT_FOUND", 404, "制品不存在")
        locked = set((release.release_lock or {}).get("artifact_ids") or [])
        if locked and artifact.id not in locked and artifact.kind != "update_feed":
            raise DomainError("NOT_FOUND", 404, "制品不存在")
        etag = f'"{artifact.sha256}"'
        snapshot = SimpleNamespace(
            id=artifact.id,
            sha256=artifact.sha256,
            size=artifact.size,
            kind=artifact.kind,
            website_only=website_only,
            storage_backend=artifact.storage_backend,
            storage_key=artifact.storage_key,
        )
        if if_none_match == etag:
            return snapshot, None, etag
        event = DownloadEvent(
            artifact_id=artifact.id,
            source="platform",
            request_range=range_header,
            bytes=0,
            outcome="started",
            created_at=int(time.time()),
        )
        db.add(event)
        db.flush()
        return snapshot, event.id, etag


def _finish(sessions, event_id, outcome, byte_count):
    with write_transaction(sessions) as db:
        event = db.get(DownloadEvent, event_id)
        if event is not None:
            event.outcome = outcome
            event.bytes = byte_count


def _finish_quietly(sessions, event_id, outcome, byte_count):
    with contextlib.suppress(Exception):
        _finish(sessions, event_id, outcome, byte_count)


def stream(handle, start, length, done, *, chunk_bytes):
    sent = 0
    complete = False
    try:
        handle.seek(start)
        remaining = length
        while remaining > 0:
            data = handle.read(min(chunk_bytes, remaining))
            if not data:
                break
            sent += len(data)
            remaining -= len(data)
            yield data
        complete = remaining == 0
    finally:
        handle.close()
        done(complete, sent)


@router.get("/downloads/{artifact_id}/{filename}")
@router.head("/downloads/{artifact_id}/{filename}", include_in_schema=False)
def download(artifact_id: str, filename: str, request: Request):
    sessions = request.app.state.sessions
    store = request.app.state.artifact_store
    artifact, event_id, etag = _start(
        sessions,
        artifact_id,
        request.headers.get("range"),
        request.headers.get("if-none-match"),
    )
    settings = request.app.state.settings
    cache_control = (
        "no-store"
        if artifact.website_only
        else f"public, max-age={settings.download_cache_max_age_seconds}"
    )
    if (
        artifact.storage_backend == "r2_public"
        and artifact.storage_key
        and request.app.state.r2.enabled
    ):
        if event_id is not None:
            _finish(sessions, event_id, "redirect", 0)
        return RedirectResponse(
            request.app.state.r2.public_url(artifact.storage_key), status_code=302
        )
    if event_id is None:
        # A conditional hit still proves the stored bytes match the record;
        # otherwise a corrupted blob could be masked by a 304 forever.
        with store.open_verified(artifact):
            pass
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": cache_control})
    try:
        handle = store.open_verified(artifact)
    except BaseException:
        _finish_quietly(sessions, event_id, "failed", 0)
        raise
    size = artifact.size
    try:
        try:
            span = parse_range(request.headers.get("range"), size)
        except DomainError:
            handle.close()
            _finish(sessions, event_id, "invalid_range", 0)
            return Response(
                status_code=416,
                headers={
                    "Content-Range": f"bytes */{size}",
                    "Accept-Ranges": "bytes",
                    "Cache-Control": cache_control,
                },
            )
        start, end = span if span else (0, size - 1)
        status, outcome = (206, "range") if span else (200, "full")
        headers = {
            "ETag": etag,
            "Accept-Ranges": "bytes",
            "Content-Length": str(end - start + 1),
            "Content-Disposition": f'attachment; filename="{SAFE_NAME.sub("_", filename)}"',
            "Cache-Control": cache_control,
        }
        if status == 206:
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    except BaseException:
        handle.close()
        _finish_quietly(sessions, event_id, "failed", 0)
        raise
    media_type = CONTENT_TYPES.get(artifact.kind, "application/octet-stream")
    if request.method == "HEAD":
        handle.close()
        _finish(sessions, event_id, "head", 0)
        return Response(status_code=status, headers=headers, media_type=media_type)

    def done(complete, sent):
        _finish_quietly(sessions, event_id, outcome if complete else "aborted", sent)

    return StreamingResponse(
        stream(
            handle, start, end - start + 1, done, chunk_bytes=settings.download_stream_chunk_bytes
        ),
        status_code=status,
        headers=headers,
        media_type=media_type,
    )
