import time

from sqlalchemy import select

from l10n_platform.domain.config import CONFIG_TYPES, digest, validate_config
from l10n_platform.domain.errors import DomainError
from l10n_platform.policies import LOCALIZATION, T3
from l10n_platform.security.auth import audit
from l10n_platform.storage.models import ConfigHead, ConfigRevision, Project


def scope_for(db, project_id):
    if project_id is not None and db.get(Project, project_id) is None:
        raise DomainError("NOT_FOUND", 404, "项目不存在")
    return project_id or "global"


def revision_data(row):
    return {
        "id": row.id,
        "project_id": row.project_id,
        "kind": row.kind,
        "schema_version": row.schema_version,
        "revision": row.revision,
        "content": row.content_json,
        "digest": row.digest,
        "created_at": row.created_at,
    }


def get_head(db, project_id, kind):
    scope = scope_for(db, project_id)
    head = db.get(ConfigHead, (scope, kind))
    if not head:
        return {"revision": 0, "content": None, "kind": kind, "project_id": project_id}
    return revision_data(db.get(ConfigRevision, head.revision_id))


def append_revision(db, actor, project_id, kind, content, expected):
    scope = scope_for(db, project_id)
    validated = validate_config(kind, content)
    if kind == "network":
        from l10n_platform.network.resolver import freeze_route

        for purpose in ("github", "models", "build_deps"):
            freeze_route(db, validated, purpose)
    head = db.get(ConfigHead, (scope, kind))
    current = head.row_version if head else 0
    if current != expected:
        raise DomainError("PRECONDITION_FAILED", 412, "配置已更新，请重新加载后提交")
    row = ConfigRevision(
        project_id=project_id,
        scope=scope,
        kind=kind,
        revision=current + 1,
        content_json=validated,
        digest=digest(validated),
        created_by=actor,
        created_at=int(time.time()),
    )
    db.add(row)
    db.flush()
    if head:
        head.revision_id, head.row_version = row.id, current + 1
    else:
        db.add(
            ConfigHead(
                scope=scope,
                project_id=project_id,
                kind=kind,
                revision_id=row.id,
                row_version=1,
            )
        )
    audit(
        db,
        actor,
        "CONFIG_REVISION_CREATED",
        row.id,
        project_id,
        {"kind": kind, "revision": row.revision, "digest": row.digest},
    )
    db.flush()
    return revision_data(row)


def effective_config(db, project_id):
    scope_for(db, project_id)
    project = db.get(Project, project_id) if project_id else None
    result = {}
    for kind in CONFIG_TYPES:
        global_head = get_head(db, None, kind)
        project_head = get_head(db, project_id, kind) if project_id else global_head
        chosen = project_head if project_head["revision"] else global_head
        result[kind] = {
            "content": chosen["content"],
            "source": "project" if project_id and project_head["revision"] else "global",
            "revision": chosen["revision"],
            "revision_id": chosen.get("id"),
            "digest": chosen.get("digest"),
        }
        if kind == "translation" and project is not None and chosen["content"] is not None:
            item = result[kind]
            # The revision identity is inherited; the digest covers the returned content.
            content = {**item["content"], "locale": translation_locale(project, item)}
            item.update(content=content, digest=digest(content))
    return result


def history(db, project_id, kind, before, limit):
    scope = scope_for(db, project_id)
    return [
        revision_data(row)
        for row in db.scalars(
            select(ConfigRevision)
            .where(
                ConfigRevision.scope == scope,
                ConfigRevision.kind == kind,
                ConfigRevision.revision < before,
            )
            .order_by(ConfigRevision.revision.desc())
            .limit(limit)
        )
    ]


def translation_locale(project, effective=None):
    content = effective["content"] if effective and effective["source"] == "project" else None
    if content and content.get("locale"):
        return content["locale"]
    onboarding = project.onboarding
    onboarding_locale = onboarding.get("locale") if isinstance(onboarding, dict) else None
    if isinstance(onboarding_locale, str) and onboarding_locale:
        return onboarding_locale
    return T3.locale if project.adapter_id == "t3code" else LOCALIZATION.default_locale
