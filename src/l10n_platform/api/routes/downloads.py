import hashlib
import re
import time

from fastapi import APIRouter, Request
from fastapi.responses import Response, StreamingResponse

from l10n_platform.domain.errors import DomainError
from l10n_platform.storage.models import Artifact, DownloadEvent, Release
from l10n_platform.storage.transactions import write_transaction

router = APIRouter(tags=["downloads"])
CONTENT_TYPES = {
    "web_bundle": "application/zip",
    "language_pack": "application/json",
    "installer": "application/octet-stream",
}
SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]")
BLOCK = 65536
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


def open_verified(store, artifact):
    """Open the object once, verify its full digest with bounded memory, then rewind."""
    try:
        handle = store.path_for(artifact).open("rb")
    except OSError:
        raise DomainError("ARTIFACT_MISMATCH", 409, "制品文件缺失") from None
    try:
        digest, size = hashlib.sha256(), 0
        while True:
            chunk = handle.read(BLOCK)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
        if size != artifact.size or digest.hexdigest() != artifact.sha256:
            raise DomainError("ARTIFACT_MISMATCH", 409, "制品摘要不一致")
        return handle, size
    except BaseException:
        handle.close()
        raise


def stream(handle, start, length):
    try:
        handle.seek(start)
        remaining = length
        while remaining > 0:
            data = handle.read(min(BLOCK, remaining))
            if not data:
                break
            remaining -= len(data)
            yield data
    finally:
        handle.close()


@router.get("/downloads/{artifact_id}/{filename}")
@router.head("/downloads/{artifact_id}/{filename}", include_in_schema=False)
def download(artifact_id: str, filename: str, request: Request):
    sessions = request.app.state.sessions
    store = request.app.state.artifact_store
    with sessions() as db:
        artifact = db.get(Artifact, artifact_id)
        if artifact is None or artifact.visibility != "public" or artifact.release_id is None:
            raise DomainError("NOT_FOUND", 404, "制品不存在")
        release = db.get(Release, artifact.release_id)
        if release is None or release.state != "PUBLISHED":
            raise DomainError("NOT_FOUND", 404, "制品不存在")
        locked = set((release.release_lock or {}).get("artifact_ids") or [])
        if locked and artifact.id not in locked and artifact.kind != "update_feed":
            raise DomainError("NOT_FOUND", 404, "制品不存在")
    handle, size = open_verified(store, artifact)
    try:
        etag = f'"{artifact.sha256}"'
        if request.headers.get("if-none-match") == etag:
            handle.close()
            return Response(status_code=304, headers={"ETag": etag})
        try:
            span = parse_range(request.headers.get("range"), size)
        except DomainError:
            handle.close()
            with write_transaction(sessions) as db:
                db.add(
                    DownloadEvent(
                        artifact_id=artifact.id,
                        source="platform",
                        request_range=request.headers.get("range"),
                        bytes=0,
                        outcome="invalid_range",
                        created_at=int(time.time()),
                    )
                )
            return Response(
                status_code=416,
                headers={"Content-Range": f"bytes */{size}", "Accept-Ranges": "bytes"},
            )
        start, end = span if span else (0, size - 1)
        status, outcome = (206, "range") if span else (200, "full")
        headers = {
            "ETag": etag,
            "Accept-Ranges": "bytes",
            "Content-Length": str(end - start + 1),
            "Content-Disposition": f'attachment; filename="{SAFE_NAME.sub("_", filename)}"',
            "Cache-Control": "public, max-age=3600",
        }
        if status == 206:
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        with write_transaction(sessions) as db:
            db.add(
                DownloadEvent(
                    artifact_id=artifact.id,
                    source="platform",
                    request_range=request.headers.get("range"),
                    bytes=0 if request.method == "HEAD" else end - start + 1,
                    outcome=outcome,
                    created_at=int(time.time()),
                )
            )
    except BaseException:
        handle.close()
        raise
    media_type = CONTENT_TYPES.get(artifact.kind, "application/octet-stream")
    if request.method == "HEAD":
        handle.close()
        return Response(status_code=status, headers=headers, media_type=media_type)
    return StreamingResponse(
        stream(handle, start, end - start + 1),
        status_code=status,
        headers=headers,
        media_type=media_type,
    )
