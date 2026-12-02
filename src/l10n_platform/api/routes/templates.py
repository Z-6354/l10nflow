import json

from fastapi import APIRouter, Request
from sqlalchemy import select

from l10n_platform.api.dependencies import DB, Actor
from l10n_platform.api.responses import result
from l10n_platform.application.config_service import effective_config, translation_locale
from l10n_platform.domain.errors import DomainError
from l10n_platform.domain.release import TemplatePreviewInput, TemplatePreviewView
from l10n_platform.domain.views import Envelope
from l10n_platform.storage.models import Project, RepositoryBinding
from l10n_platform.templates.context import build

router = APIRouter(prefix="/api/admin/v1", tags=["templates"])


@router.get("/templates")
def list_templates(request: Request, actor: Actor):
    root = request.app.state.templates.builtin_root
    items = []
    for manifest_path in sorted(
        (
            version.joinpath("manifest.json")
            for template in root.iterdir()
            if template.is_dir()
            for version in template.iterdir()
            if version.is_dir()
            if version.joinpath("manifest.json").is_file()
        ),
        key=str,
    ):
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        items.append(
            {
                "id": manifest["template_id"],
                "version": manifest["version"],
                "body_digest": manifest["body_sha256"],
                "output": manifest["output"],
            }
        )
    return result(request, items)


@router.post(
    "/templates/{template_id}/{version}/preview", response_model=Envelope[TemplatePreviewView]
)
def preview(
    template_id: str,
    version: str,
    body: TemplatePreviewInput,
    request: Request,
    db: DB,
    actor: Actor,
):
    project = db.get(Project, body.project_id)
    if project is None:
        raise DomainError("NOT_FOUND", 404, "项目不存在")
    binding = db.scalar(
        select(RepositoryBinding).where(
            RepositoryBinding.project_id == project.id, RepositoryBinding.role == "source"
        )
    )
    repo_url = binding.url if binding else f"https://github.com/{project.owner}/{project.repo_name}"
    config = effective_config(db, project.id)["translation"]["content"]
    context = build(
        project,
        release_version=body.release_version,
        source_version=body.source_version,
        repo_url=repo_url,
        downloads=[],
        changes=[],
        template_id=template_id,
        template_version=version,
        template_digest="",
        locale=translation_locale(project, config),
    )
    rendered = request.app.state.templates.render(db, template_id, version, context)
    return result(request, rendered)
