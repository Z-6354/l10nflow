import posixpath
import time

from sqlalchemy import select

from l10n_platform.domain.catalog import normalize_source, placeholders, source_digest
from l10n_platform.domain.config import digest
from l10n_platform.domain.errors import DomainError
from l10n_platform.storage.models import CatalogSnapshot, Occurrence, SourceUnit, new_id


def safe_path(path: str) -> str:
    if (
        not path
        or path.startswith("/")
        or "\\" in path
        or "\x00" in path
        or any(part in ("", ".", "..") for part in path.split("/"))
    ):
        raise DomainError("SOURCE_INVALID", 409, "提取结果包含不允许的路径")
    normalized = posixpath.normpath(path)
    if normalized.startswith("../") or normalized == "..":
        raise DomainError("SOURCE_INVALID", 409, "提取结果路径越界")
    return normalized


def build(db, project_id, units, extractor_revision, source_lock_id=None):
    snapshot_id = new_id()
    identities, occurrences, seen = [], [], {}
    for unit in units:
        source = normalize_source(unit.source)
        fmt = unit.format
        source_digest_value = source_digest(source, fmt)
        context = unit.context.strip()
        key = (context, source_digest_value)
        if key not in seen:
            row = db.scalar(
                select(SourceUnit).where(
                    SourceUnit.project_id == project_id,
                    SourceUnit.semantic_context == context,
                    SourceUnit.source_digest == source_digest_value,
                )
            )
            if row is None:
                row = SourceUnit(
                    id=new_id(),
                    project_id=project_id,
                    semantic_context=context,
                    source_text=source,
                    source_digest=source_digest_value,
                    format=fmt,
                    placeholders=placeholders(source),
                    created_at=int(time.time()),
                )
                db.add(row)
                db.flush()
            seen[key] = row.id
        identities.append({"context": context, "digest": source_digest_value, "format": fmt})
        for occurrence in unit.occurrences:
            occurrences.append(
                {
                    "unit_id": seen[key],
                    "platform": occurrence.platform,
                    "path": safe_path(occurrence.path),
                    "runtime_key": occurrence.runtime_key.strip(),
                }
            )
    if not identities:
        raise DomainError("SOURCE_INVALID", 409, "提取结果为空")
    snapshot_digest = digest(
        {
            "units": sorted(identities, key=lambda row: (row["context"], row["digest"])),
            "occurrences": sorted(
                occurrences,
                key=lambda row: (row["platform"], row["path"], row["runtime_key"], row["unit_id"]),
            ),
            "extractor": extractor_revision,
        }
    )
    db.add(
        CatalogSnapshot(
            id=snapshot_id,
            project_id=project_id,
            source_lock_id=source_lock_id,
            extractor_revision=extractor_revision,
            digest=snapshot_digest,
            created_at=int(time.time()),
        )
    )
    db.flush()
    unique = set()
    for occurrence in occurrences:
        key = (occurrence["platform"], occurrence["path"], occurrence["runtime_key"])
        if key in unique:
            raise DomainError("SOURCE_CONFLICT", 409, "同一运行时 key 出现重复映射")
        unique.add(key)
        db.add(Occurrence(project_id=project_id, snapshot_id=snapshot_id, **occurrence))
    db.flush()
    return {
        "snapshot_id": snapshot_id,
        "digest": snapshot_digest,
        "unit_ids": sorted(set(seen.values())),
    }
