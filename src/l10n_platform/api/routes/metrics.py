import os
import secrets
import time

from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse
from sqlalchemy import func, select

from l10n_platform.domain.errors import DomainError
from l10n_platform.storage.db import SCHEMA_VERSION
from l10n_platform.storage.models import (
    Artifact,
    BuildJob,
    Deployment,
    DownloadEvent,
    Run,
    RunStep,
    UsageEvent,
)

router = APIRouter(tags=["metrics"])


def _format(name, value, labels=None):
    suffix = ""
    if labels:
        suffix = "{" + ",".join(f'{key}="{val}"' for key, val in sorted(labels.items())) + "}"
    return f"{name}{suffix} {value}"


def _disk_bytes(root):
    total = 0
    base = root / "sha256"
    try:
        with os.scandir(base) as entries:
            for entry in entries:
                try:
                    if entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
    except OSError:
        return 0
    return total


def _state_counts(db, model):
    return db.execute(select(model.state, func.count()).group_by(model.state)).all()


@router.get("/metrics", response_class=PlainTextResponse)
def metrics(request: Request):
    settings = request.app.state.settings
    token = settings.metrics_token
    if token is not None:
        supplied = request.headers.get("authorization", "")
        try:
            valid = secrets.compare_digest(
                supplied.encode(),
                f"Bearer {token.get_secret_value()}".encode(),
            )
        except (UnicodeEncodeError, TypeError):
            valid = False
        if not valid:
            raise DomainError("UNAUTHORIZED", 401, "需要指标访问令牌")
    lines = [
        "# HELP l10nflow_schema_info Current database schema revision.",
        "# TYPE l10nflow_schema_info gauge",
        _format("l10nflow_schema_info", 1, {"schema": SCHEMA_VERSION}),
    ]
    with request.app.state.sessions() as db:
        for metric, model in (
            ("l10nflow_runs", Run),
            ("l10nflow_run_steps", RunStep),
            ("l10nflow_build_jobs", BuildJob),
            ("l10nflow_deployments", Deployment),
        ):
            lines.append(f"# TYPE {metric} gauge")
            for state, count in _state_counts(db, model):
                lines.append(_format(metric, count, {"state": state}))
        artifacts, artifact_bytes = db.execute(
            select(func.count(), func.coalesce(func.sum(Artifact.size), 0))
        ).one()
        lines.extend(
            [
                "# TYPE l10nflow_artifacts gauge",
                _format("l10nflow_artifacts", artifacts),
                "# TYPE l10nflow_artifact_bytes gauge",
                _format("l10nflow_artifact_bytes", artifact_bytes),
                "# TYPE l10nflow_artifact_disk_bytes gauge",
                _format("l10nflow_artifact_disk_bytes", _disk_bytes(settings.artifact_root)),
            ]
        )
        downloads, download_bytes = db.execute(
            select(func.count(), func.coalesce(func.sum(DownloadEvent.bytes), 0))
        ).one()
        lines.extend(
            [
                "# TYPE l10nflow_download_events_total counter",
                _format("l10nflow_download_events_total", downloads),
                "# TYPE l10nflow_download_bytes_total counter",
                _format("l10nflow_download_bytes_total", download_bytes),
            ]
        )
        lines.append("# TYPE l10nflow_usage_tokens counter")
        for status, input_tokens, output_tokens, cached_tokens in db.execute(
            select(
                UsageEvent.usage_status,
                func.coalesce(func.sum(UsageEvent.input_tokens), 0),
                func.coalesce(func.sum(UsageEvent.output_tokens), 0),
                func.coalesce(func.sum(UsageEvent.cached_tokens), 0),
            ).group_by(UsageEvent.usage_status)
        ):
            for kind, value in (
                ("input", input_tokens),
                ("output", output_tokens),
                ("cached", cached_tokens),
            ):
                lines.append(
                    _format("l10nflow_usage_tokens", value, {"status": status, "kind": kind})
                )
        now = int(time.time())
        due = db.scalar(
            select(func.count()).where(
                Run.state.in_(
                    ["PENDING", "RUNNING", "WAITING_RESOURCE", "WAITING_NETWORK", "CONFIG_BLOCKED"]
                ),
                Run.next_retry_at <= now,
                Run.lease_expires_at <= now,
            )
        )
        running_lease = db.scalar(
            select(func.min(Run.lease_expires_at)).where(Run.state == "RUNNING")
        )
        lines.extend(
            [
                "# TYPE l10nflow_runs_due gauge",
                _format("l10nflow_runs_due", due or 0),
                "# TYPE l10nflow_running_lease_seconds gauge",
                _format(
                    "l10nflow_running_lease_seconds",
                    max(0, (running_lease or now) - now),
                ),
            ]
        )
    return PlainTextResponse("\n".join(lines) + "\n")
