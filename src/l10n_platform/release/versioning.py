import re
import time

from sqlalchemy import select

from l10n_platform.domain.errors import DomainError
from l10n_platform.policies import RELEASE
from l10n_platform.storage.models import Artifact, BuildJob, Release, Run, UpstreamRelease


def _series(platform):
    rules = RELEASE.platforms.get(platform)
    if rules is None and platform != "legacy":
        raise DomainError("CONFIG_INVALID", 422, "发行平台无效")
    return (rules.version_series if rules else None) or RELEASE.version_series


def _latest(db, project_id, platform, series):
    stable = re.compile(rf"^{re.escape(series)}\.(\d+)$")
    rows = db.scalars(
        select(Release).where(Release.project_id == project_id, Release.platform == platform)
    )
    highest, latest = 0, None
    for row in rows:
        match = stable.fullmatch(row.version)
        if match and int(match.group(1)) > highest:
            highest, latest = int(match.group(1)), row
    return highest, latest


def reserve(db, project_id, platform="legacy"):
    series = _series(platform)
    highest, _ = _latest(db, project_id, platform, series)
    return _reserve(db, project_id, platform, f"{series}.{highest + 1}")


def _reserve(db, project_id, platform, version):
    row = Release(
        project_id=project_id,
        platform=platform,
        version=version,
        state="RESERVED",
        created_at=int(time.time()),
    )
    db.add(row)
    db.flush()
    return row


def upstream_sha(run):
    # Preview builds can use the localized candidate as their source_head.
    return (run.spec.get("shared_candidate") or {}).get("source_head") or run.spec["source_head"]


def _same_upstream(db, run, previous):
    if "source_head" not in previous.spec or upstream_sha(run) != upstream_sha(previous):
        return False
    current_id, previous_id = (item.spec.get("upstream_release_id") for item in (run, previous))
    if current_id == previous_id:
        return current_id is not None
    if current_id is None or previous_id is None:
        return False
    current = db.get(UpstreamRelease, (run.project_id, current_id))
    prior = db.get(UpstreamRelease, (run.project_id, previous_id))
    return (
        current is not None
        and prior is not None
        and (current.repository, current.tag, current.commit_sha)
        == (prior.repository, prior.tag, prior.commit_sha)
    )


def reserve_hosted_build(db, run, platform):
    """Allocate in the same immediate write transaction as the run's build checkpoint."""
    series = _series(platform)
    project_id = run.project_id
    highest, latest = _latest(db, project_id, platform, series)
    intent = {"delivery_intent": f"{platform}_website"}
    # Only the latest untouched reservation can be retried. Published and staged versions
    # remain immutable, and old jobs remain linked to their original release for audit.
    if (
        latest
        and latest.state == "RESERVED"
        and latest.source_sha is None
        and latest.release_lock == intent
    ):
        version = Run.spec[f"{platform}_build"]["version"].as_string()
        owners = list(
            db.scalars(select(Run).where(Run.project_id == project_id, version == latest.version))
        )
        if any(owner.id == run.id for owner in owners):
            return latest
        if any(_same_upstream(db, run, owner) for owner in owners):
            if any(owner.state not in {"FAILED", "CANCELLED", "SUCCEEDED"} for owner in owners):
                raise DomainError("OPERATION_RUNNING", 409, "发行版本已有构建运行")
            if (
                all(owner.state in {"FAILED", "CANCELLED"} for owner in owners)
                and not db.scalar(
                    select(BuildJob.id)
                    .where(
                        BuildJob.release_id == latest.id,
                        BuildJob.state.not_in({"FAILED", "CANCELLED"}),
                    )
                    .limit(1)
                )
                and not db.scalar(
                    select(Artifact.id).where(Artifact.release_id == latest.id).limit(1)
                )
            ):
                return latest
    row = _reserve(db, project_id, platform, f"{series}.{highest + 1}")
    row.release_lock = intent
    return row


def require(db, project_id, version, platform=None, *, release_id=None):
    if release_id is not None:
        row = db.get(Release, release_id)
        if row is None or row.project_id != project_id:
            raise DomainError("NOT_FOUND", 404, "发行版本不存在")
        if row.version != version or (
            platform is not None and row.platform not in (platform, "legacy")
        ):
            raise DomainError("ARTIFACT_MISMATCH", 409, "发行版本与目标平台或版本号不一致")
        return row
    query = select(Release).where(Release.project_id == project_id, Release.version == version)
    if platform is not None:
        query = query.where(Release.platform == platform)
    rows = list(db.scalars(query))
    if not rows and platform is not None:
        legacy = list(
            db.scalars(
                select(Release).where(
                    Release.project_id == project_id,
                    Release.version == version,
                    Release.platform == "legacy",
                )
            )
        )
        rows = legacy
    if not rows:
        raise DomainError("NOT_FOUND", 404, "发行版本不存在")
    if len(rows) > 1:
        raise DomainError("CONFIG_INVALID", 409, "发行版本需要指定平台")
    return rows[0]


def next_counter(db, project_id, counter):
    from l10n_platform.storage.models import VersionCounter

    row = db.get(VersionCounter, (project_id, counter))
    now = int(time.time())
    if row is None:
        row = VersionCounter(project_id=project_id, counter=counter, value=1, updated_at=now)
        db.add(row)
    else:
        row.value += 1
        row.updated_at = now
    db.flush()
    return row.value
