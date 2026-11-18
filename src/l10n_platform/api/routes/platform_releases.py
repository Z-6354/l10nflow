from fastapi import APIRouter, Request

from l10n_platform.api.dependencies import DB, Actor
from l10n_platform.api.responses import result
from l10n_platform.domain.release import PlatformReleaseInput
from l10n_platform.domain.views import Envelope
from l10n_platform.security.auth import audit

router = APIRouter(prefix="/api/admin/v1", tags=["platform-releases"])


@router.post("/projects/{project_id}/platform-releases", response_model=Envelope[dict])
def publish_platform(
    project_id: str, body: PlatformReleaseInput, request: Request, db: DB, actor: Actor
):
    # Release the request write transaction; the service owns short transactions.
    db.commit()
    outcome = request.app.state.platform_releases.publish(
        project_id,
        body.release_version,
        body.platform,
        body.arch,
        body.channel,
        body.artifact_id,
        body.compatibility,
        body.expected_sequence,
    )
    with request.app.state.sessions.begin() as audit_db:
        audit(
            audit_db,
            actor.id,
            "PLATFORM_RELEASE_PUBLISHED",
            f"{body.platform}/{body.arch}/{body.channel}",
            project_id,
            {
                "version": body.release_version,
                "sequence": outcome["manifest"]["signed"]["sequence"],
            },
        )
    return result(request, outcome)
