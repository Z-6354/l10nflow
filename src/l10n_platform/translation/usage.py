import time
from uuid import uuid4

from l10n_platform.storage.models import CallAttempt, UsageEvent


def record_attempt(
    db,
    *,
    project_id,
    job_id,
    candidate,
    state,
    error_class=None,
    usage=None,
    external_request_id=None,
):
    db.add(
        CallAttempt(
            project_id=project_id,
            job_id=job_id,
            provider_id=candidate.provider.id if candidate else None,
            model_id=candidate.model.id if candidate else None,
            account_id=candidate.account.id if candidate else None,
            credential_id=candidate.credential.id if candidate else None,
            state=state,
            error_class=error_class,
            usage=usage or {},
            external_request_id=external_request_id,
            created_at=int(time.time()),
        )
    )


def begin_usage(db, *, project_id, job_id, candidate):
    """Persist one unknown charge before each outbound transmission."""
    event = UsageEvent(
        project_id=project_id,
        job_id=job_id,
        model_id=candidate.model.id,
        key_id=candidate.credential.id,
        usage_status="UNKNOWN",
        created_at=int(time.time()),
    )
    event.request_id = str(uuid4())
    db.add(event)
    db.flush()
    return event.id


def finish_usage(db, identity, usage):
    event = db.get(UsageEvent, identity)
    if event.usage_status == "UNKNOWN" and usage.get("status") == "REAL":
        event.input_tokens = usage["input"]
        event.output_tokens = usage["output"]
        event.cached_tokens = usage["cached"]
        event.usage_status = "REAL"
