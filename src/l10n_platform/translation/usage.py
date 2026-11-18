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


def record_usage(db, *, project_id, job_id, model_id, credential_id, usage):
    db.add(
        UsageEvent(
            request_id=str(uuid4()),
            project_id=project_id,
            job_id=job_id,
            model_id=model_id,
            key_id=credential_id,
            input_tokens=usage.get("input", 0),
            output_tokens=usage.get("output", 0),
            cached_tokens=usage.get("cached", 0),
            usage_status=usage.get("status", "UNKNOWN"),
            created_at=int(time.time()),
        )
    )
