import time

from sqlalchemy import func, select

from l10n_platform.domain.errors import DomainError
from l10n_platform.storage.models import (
    SourceUnit,
    Translation,
    TranslationHead,
    TranslationProvenance,
    new_id,
)
from l10n_platform.translation.validator import VALIDATION_REVISION, rules_for


def resolve(db, project_id, unit_ids, locale, glossary_revision, glossary_terms):
    reused, missing = {}, []
    if not unit_ids:
        return reused, missing
    rows = db.execute(
        select(SourceUnit, Translation)
        .join(
            TranslationHead,
            (TranslationHead.project_id == SourceUnit.project_id)
            & (TranslationHead.unit_id == SourceUnit.id)
            & (TranslationHead.locale == locale),
        )
        .join(
            Translation,
            (Translation.project_id == TranslationHead.project_id)
            & (Translation.unit_id == TranslationHead.unit_id)
            & (Translation.locale == TranslationHead.locale)
            & (Translation.id == TranslationHead.translation_id),
        )
        .where(SourceUnit.project_id == project_id, SourceUnit.id.in_(unit_ids))
    ).all()
    by_unit = {unit.id: (unit, translation) for unit, translation in rows}
    for unit_id in unit_ids:
        found = by_unit.get(unit_id)
        if found is None:
            missing.append(unit_id)
            continue
        unit, translation = found
        if translation.validation_revision != VALIDATION_REVISION:
            missing.append(unit_id)
            continue
        if translation.glossary_revision != glossary_revision and any(
            term and term in unit.source_text for term in glossary_terms
        ):
            missing.append(unit_id)
            continue
        if rules_for(unit.source_text, translation.text, unit.format):
            # Cached text must still satisfy the current validator, not only its revision label.
            missing.append(unit_id)
            continue
        reused[unit_id] = translation.text
    return reused, missing


def append_and_promote(
    db,
    project_id,
    unit_id,
    locale,
    text,
    *,
    origin,
    glossary_revision,
    model_ref,
    request_id,
    expected_head,
):
    highest = (
        db.scalar(
            select(func.max(Translation.variant_revision)).where(
                Translation.project_id == project_id,
                Translation.unit_id == unit_id,
                Translation.locale == locale,
            )
        )
        or 0
    )
    translation = Translation(
        id=new_id(),
        project_id=project_id,
        unit_id=unit_id,
        locale=locale,
        variant_revision=highest + 1,
        text=text,
        origin=origin,
        locked=False,
        validation_revision=VALIDATION_REVISION,
        glossary_revision=glossary_revision,
        created_at=int(time.time()),
    )
    db.add(translation)
    db.flush()
    db.add(
        TranslationProvenance(
            project_id=project_id,
            translation_id=translation.id,
            request_id=request_id,
            upstream_source=None,
            glossary_rev=glossary_revision,
            model_ref=model_ref,
        )
    )
    head = db.get(TranslationHead, (project_id, unit_id, locale))
    if head is None:
        if expected_head != 0:
            raise DomainError("PRECONDITION_FAILED", 409, "译文当前指针已变化")
        db.add(
            TranslationHead(
                project_id=project_id,
                unit_id=unit_id,
                locale=locale,
                translation_id=translation.id,
                row_version=1,
            )
        )
    else:
        if head.row_version != expected_head:
            raise DomainError("PRECONDITION_FAILED", 409, "译文当前指针已变化")
        head.translation_id = translation.id
        head.row_version += 1
    db.flush()
    return translation.id


def head_version(db, project_id, unit_id, locale):
    head = db.get(TranslationHead, (project_id, unit_id, locale))
    return head.row_version if head else 0
