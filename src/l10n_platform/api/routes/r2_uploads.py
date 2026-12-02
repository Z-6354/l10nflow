import hashlib
import hmac
import time
from uuid import uuid4

from fastapi import APIRouter, Request

from l10n_platform.api.dependencies import DB, Actor
from l10n_platform.api.responses import result
from l10n_platform.domain.errors import DomainError
from l10n_platform.storage.models import Artifact, R2UploadTicket, Run
from l10n_platform.storage.transactions import write_transaction

router = APIRouter(prefix="/api", tags=["r2-uploads"])


@router.post("/admin/v1/runs/{run_id}/r2-ticket")
def issue(run_id: str, request: Request, db: DB, actor: Actor):
    if not request.app.state.r2.enabled or not request.app.state.settings.r2_upload_ticket_secret:
        raise DomainError("CAPABILITY_MISSING", 409, "R2 直传未配置")
    run = db.get(Run, run_id)
    if run is None or run.state in {"SUCCEEDED", "FAILED", "CANCELLED"}:
        raise DomainError("NOT_FOUND", 404, "运行不存在或已结束")
    candidate = (run.spec or {}).get("source_head")
    if not isinstance(candidate, str):
        raise DomainError("SOURCE_CONFLICT", 409, "运行缺少候选提交")
    key = f"{request.app.state.settings.r2_prefix}/artifacts/{run_id}/{candidate}/{uuid4().hex}"
    now = int(time.time())
    row = R2UploadTicket(
        project_id=run.project_id,
        run_id=run.id,
        candidate_sha=candidate,
        storage_key=key,
        expires_at=now + request.app.state.settings.r2_upload_ticket_ttl_seconds,
        created_at=now,
    )
    db.add(row)
    db.flush()
    token = hmac.new(
        request.app.state.settings.r2_upload_ticket_secret.get_secret_value().encode(),
        row.id.encode(),
        hashlib.sha256,
    ).hexdigest()
    return result(
        request,
        {
            "ticket": token,
            "storage_key": key,
            "expires_at": row.expires_at,
            "put": request.app.state.r2.presign_put(
                key,
                expires_in=min(
                    request.app.state.settings.r2_upload_ticket_ttl_seconds,
                    request.app.state.settings.r2_presign_ttl_seconds,
                ),
            )[0],
        },
    )


@router.get("/r2/uploads/{ticket}/presign")
def presign(ticket: str, request: Request):
    secret = request.app.state.settings.r2_upload_ticket_secret
    if not secret or not request.app.state.r2.enabled:
        raise DomainError("CAPABILITY_MISSING", 409, "R2 直传未配置")
    with request.app.state.sessions() as read_db:
        rows = read_db.query(R2UploadTicket).all()
        row = next(
            (
                candidate
                for candidate in rows
                if hmac.compare_digest(
                    hmac.new(
                        secret.get_secret_value().encode(), candidate.id.encode(), hashlib.sha256
                    ).hexdigest(),
                    ticket,
                )
            ),
            None,
        )
    if row is None or row.used_at is not None or row.expires_at <= int(time.time()):
        raise DomainError("UNAUTHENTICATED", 401, "直传票据无效")
    return {
        "data": {
            "put": request.app.state.r2.presign_put(
                row.storage_key,
                expires_in=min(
                    request.app.state.settings.r2_presign_ttl_seconds,
                    max(1, row.expires_at - int(time.time())),
                ),
            )[0],
            "storage_key": row.storage_key,
        }
    }


@router.post("/r2/uploads/{ticket}/complete")
def complete(ticket: str, request: Request, body: dict):
    secret = request.app.state.settings.r2_upload_ticket_secret
    if not secret:
        raise DomainError("CAPABILITY_MISSING", 409, "R2 直传未配置")
    with request.app.state.sessions() as read_db:
        rows = read_db.query(R2UploadTicket).all()
        row = next(
            (
                candidate
                for candidate in rows
                if hmac.compare_digest(
                    hmac.new(
                        secret.get_secret_value().encode(), candidate.id.encode(), hashlib.sha256
                    ).hexdigest(),
                    ticket,
                )
            ),
            None,
        )
    if row is None or row.used_at is not None or row.expires_at <= int(time.time()):
        raise DomainError("UNAUTHENTICATED", 401, "直传票据无效")
    if (
        body.get("storage_key") != row.storage_key
        or type(body.get("size")) is not int
        or not isinstance(body.get("sha256"), str)
    ):
        raise DomainError("ARTIFACT_MISMATCH", 409, "直传回执无效")
    ticket_id, storage_key = row.id, row.storage_key
    head = request.app.state.r2.head_object(storage_key)
    if head is None or head["content_length"] != body["size"] or len(body["sha256"]) != 64:
        raise DomainError("ARTIFACT_MISMATCH", 409, "R2 对象校验失败")
    with write_transaction(request.app.state.sessions) as tx:
        locked = tx.get(R2UploadTicket, ticket_id)
        run = tx.get(Run, locked.run_id) if locked else None
        if (
            locked is None
            or locked.used_at is not None
            or locked.expires_at <= int(time.time())
            or run is None
            or run.state in {"SUCCEEDED", "FAILED", "CANCELLED"}
            or (run.spec or {}).get("source_head") != locked.candidate_sha
        ):
            raise DomainError("SOURCE_CONFLICT", 409, "运行票据已失效")
        locked.used_at = int(time.time())
        artifact = Artifact(
            project_id=locked.project_id,
            kind=body.get("kind", "installer"),
            stage="unsigned",
            sha256=body["sha256"],
            size=body["size"],
            storage_ref=locked.storage_key,
            storage_backend="r2",
            storage_key=locked.storage_key,
            visibility="private",
            candidate_sha=locked.candidate_sha,
            created_at=int(time.time()),
        )
        tx.add(artifact)
        tx.flush()
        artifact_id = artifact.id
    return {"data": {"artifact_id": artifact_id, "storage_key": storage_key}}
