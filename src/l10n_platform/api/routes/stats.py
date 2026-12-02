from typing import Literal

from fastapi import APIRouter, Query, Request
from sqlalchemy import case, func, select

from l10n_platform.api.dependencies import DB, Actor
from l10n_platform.api.pagination import StatsPageLimit
from l10n_platform.api.responses import result
from l10n_platform.domain.release import (
    DownloadStatView,
    KaggleStatView,
    ReuseStatView,
    UsageDimensionView,
    UsageStatView,
)
from l10n_platform.domain.views import Envelope
from l10n_platform.storage.models import DownloadEvent, Run, RunStep, TranslationJob, UsageEvent

router = APIRouter(prefix="/api/admin/v1/stats", tags=["stats"])


@router.get("/usage", response_model=Envelope[list[UsageStatView]])
def usage(
    request: Request,
    db: DB,
    actor: Actor,
    project_id: str | None = None,
    since: int | None = Query(default=None, ge=0),
    until: int | None = Query(default=None, ge=0),
):
    query = select(
        UsageEvent.model_id,
        UsageEvent.usage_status,
        func.count(),
        func.coalesce(func.sum(UsageEvent.input_tokens), 0),
        func.coalesce(func.sum(UsageEvent.output_tokens), 0),
        func.coalesce(func.sum(UsageEvent.cached_tokens), 0),
    ).group_by(UsageEvent.model_id, UsageEvent.usage_status)
    if project_id:
        query = query.where(UsageEvent.project_id == project_id)
    if since is not None:
        query = query.where(UsageEvent.created_at >= since)
    if until is not None:
        query = query.where(UsageEvent.created_at <= until)
    rows = db.execute(query).all()
    return result(
        request,
        [
            {
                "model_id": row[0],
                "usage_status": row[1],
                "calls": row[2],
                "input_tokens": row[3],
                "output_tokens": row[4],
                "cached_tokens": row[5],
            }
            for row in rows
        ],
    )


PLATFORM = Run.spec["scheduled_platform"].as_string()


@router.get("/usage/breakdown", response_model=Envelope[list[UsageDimensionView]])
def usage_breakdown(
    request: Request,
    db: DB,
    actor: Actor,
    limit: StatsPageLimit,
    group_by: Literal["project", "run", "platform", "model"] = "model",
    project_id: str | None = None,
    run_id: str | None = None,
    platform: str | None = None,
    model_id: str | None = None,
    offset: int = Query(default=0, ge=0),
):
    dimensions = {
        "project": UsageEvent.project_id,
        "run": Run.id,
        "platform": PLATFORM,
        "model": UsageEvent.model_id,
    }
    key = dimensions[group_by]
    query = (
        select(
            key,
            UsageEvent.usage_status,
            func.count(),
            func.sum(UsageEvent.input_tokens),
            func.sum(UsageEvent.output_tokens),
            func.sum(UsageEvent.cached_tokens),
        )
        .select_from(UsageEvent)
        .outerjoin(
            TranslationJob,
            (TranslationJob.id == UsageEvent.job_id)
            & (TranslationJob.project_id == UsageEvent.project_id),
        )
        .outerjoin(
            Run, (Run.id == TranslationJob.run_id) & (Run.project_id == UsageEvent.project_id)
        )
        .group_by(key, UsageEvent.usage_status)
        .order_by(key, UsageEvent.usage_status)
        .limit(limit + 1)
        .offset(offset)
    )
    for column, value in (
        (UsageEvent.project_id, project_id),
        (Run.id, run_id),
        (PLATFORM, platform),
        (UsageEvent.model_id, model_id),
    ):
        if value is not None:
            query = query.where(column == value)
    field = {"project": "project_id", "run": "run_id", "platform": "platform", "model": "model_id"}[
        group_by
    ]
    rows = db.execute(query).all()
    return result(
        request,
        [
            dict(
                {
                    "project_id": project_id,
                    "run_id": run_id,
                    "platform": platform,
                    "model_id": model_id,
                    "usage_status": status,
                    "calls": calls,
                    "input_tokens": inputs,
                    "output_tokens": outputs,
                    "total_tokens": inputs + outputs,
                    "cached_tokens": cached,
                },
                **{field: identity},
            )
            for identity, status, calls, inputs, outputs, cached in rows[:limit]
        ],
        next_cursor=offset + limit if len(rows) > limit else None,
    )


@router.get("/reuse", response_model=Envelope[list[ReuseStatView]])
def reuse(
    request: Request,
    db: DB,
    actor: Actor,
    limit: StatsPageLimit,
    project_id: str | None = None,
    run_id: str | None = None,
    platform: str | None = None,
    offset: int = Query(default=0, ge=0),
):
    query = (
        select(Run.project_id, Run.id, PLATFORM, RunStep.result)
        .join(RunStep, RunStep.run_id == Run.id)
        .where(
            RunStep.name == "TRANSLATE",
            RunStep.state == "SUCCEEDED",
            RunStep.result["reuse_units"].as_integer().is_not(None),
        )
        .order_by(Run.created_at.desc(), Run.id)
        .limit(limit + 1)
        .offset(offset)
    )
    for column, value in ((Run.project_id, project_id), (Run.id, run_id), (PLATFORM, platform)):
        if value is not None:
            query = query.where(column == value)
    rows = db.execute(query).all()
    return result(
        request,
        [
            {
                "project_id": pid,
                "run_id": rid,
                "platform": scope,
                **{
                    k: data[k]
                    for k in (
                        "reuse_units",
                        "estimated_saved_input_tokens",
                        "estimated_saved_output_tokens",
                    )
                },
            }
            for pid, rid, scope, data in rows[:limit]
        ],
        next_cursor=offset + limit if len(rows) > limit else None,
    )


@router.get("/kaggle", response_model=Envelope[KaggleStatView])
def kaggle(
    request: Request,
    db: DB,
    actor: Actor,
    project_id: str | None = None,
    run_id: str | None = None,
    since: int | None = Query(default=None, ge=0),
    until: int | None = Query(default=None, ge=0),
):
    timing = Run.spec["android_preview_build"]["timing"]
    started = timing["started_at"].as_integer()
    acknowledged = timing["submit_ack_at"].as_integer()
    running = timing["running_observed_at"].as_integer()
    verified = timing["verified_at"].as_integer()
    fields = {
        "dispatch": acknowledged - started,
        "observed_queue": running - acknowledged,
        "remote": timing["remote_seconds"].as_integer(),
        "collection": verified - timing["collection_started_at"].as_integer(),
        "total": verified - started,
    }
    samples = [case((value >= 0, value)) for value in fields.values()]
    query = select(*(expr for value in samples for expr in (func.count(value), func.avg(value))))
    for condition in (
        Run.project_id == project_id if project_id else None,
        Run.id == run_id if run_id else None,
        verified >= since if since is not None else None,
        verified <= until if until is not None else None,
    ):
        if condition is not None:
            query = query.where(condition)
    row = db.execute(query).one()
    return result(
        request,
        {
            key: {"samples": row[i * 2], "average_seconds": row[i * 2 + 1]}
            for i, key in enumerate(fields)
        },
    )


@router.get("/downloads", response_model=Envelope[list[DownloadStatView]])
def downloads(
    request: Request,
    db: DB,
    actor: Actor,
    artifact_id: str | None = Query(default=None, max_length=36),
    since: int | None = Query(default=None, ge=0),
    until: int | None = Query(default=None, ge=0),
):
    query = select(
        DownloadEvent.artifact_id,
        DownloadEvent.outcome,
        func.count(),
        func.coalesce(func.sum(DownloadEvent.bytes), 0),
    ).group_by(DownloadEvent.artifact_id, DownloadEvent.outcome)
    if artifact_id:
        query = query.where(DownloadEvent.artifact_id == artifact_id)
    if since is not None:
        query = query.where(DownloadEvent.created_at >= since)
    if until is not None:
        query = query.where(DownloadEvent.created_at <= until)
    rows = db.execute(query).all()
    return result(
        request,
        [
            {"artifact_id": row[0], "outcome": row[1], "requests": row[2], "bytes": row[3]}
            for row in rows
        ],
    )
