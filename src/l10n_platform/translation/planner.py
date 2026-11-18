from sqlalchemy import select

from l10n_platform.storage.models import SourceUnit


def plan(db, project_id, missing_ids):
    if not missing_ids:
        return []
    rows = list(
        db.scalars(
            select(SourceUnit).where(
                SourceUnit.project_id == project_id, SourceUnit.id.in_(missing_ids)
            )
        )
    )
    if len(rows) != len(set(missing_ids)):
        from l10n_platform.domain.errors import DomainError

        raise DomainError("SOURCE_INVALID", 409, "待翻译文本与目录不一致")
    return sorted(rows, key=lambda row: (row.semantic_context, row.source_digest, row.id))
