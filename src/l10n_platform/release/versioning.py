import re
import time

from sqlalchemy import select

from l10n_platform.domain.errors import DomainError
from l10n_platform.policies import RELEASE
from l10n_platform.storage.models import Release


def reserve(db, project_id, platform="legacy"):
    rules = RELEASE.platforms.get(platform)
    if rules is None and platform != "legacy":
        raise DomainError("CONFIG_INVALID", 422, "发行平台无效")
    series = (rules.version_series if rules else None) or RELEASE.version_series
    stable = re.compile(rf"^{re.escape(series)}\.(\d+)$")
    versions = db.scalars(
        select(Release.version).where(
            Release.project_id == project_id, Release.platform == platform
        )
    )
    highest = 0
    for version in versions:
        match = stable.fullmatch(version)
        if match:
            highest = max(highest, int(match.group(1)))
    version = f"{series}.{highest + 1}"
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


def require(db, project_id, version, platform=None):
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
