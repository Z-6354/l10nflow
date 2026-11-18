import re
import time

from sqlalchemy import select

from l10n_platform.domain.errors import DomainError
from l10n_platform.storage.models import Release

STABLE = re.compile(r"^1\.0\.(\d+)$")


def reserve(db, project_id):
    versions = db.scalars(select(Release.version).where(Release.project_id == project_id))
    highest = 0
    for version in versions:
        match = STABLE.fullmatch(version)
        if match:
            highest = max(highest, int(match.group(1)))
    version = f"1.0.{highest + 1}"
    row = Release(
        project_id=project_id, version=version, state="RESERVED", created_at=int(time.time())
    )
    db.add(row)
    db.flush()
    return row


def require(db, project_id, version):
    row = db.scalar(
        select(Release).where(Release.project_id == project_id, Release.version == version)
    )
    if row is None:
        raise DomainError("NOT_FOUND", 404, "发行版本不存在")
    return row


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
