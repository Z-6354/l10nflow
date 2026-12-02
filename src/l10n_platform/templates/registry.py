import hashlib
import json
import time
from pathlib import Path

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import select

from l10n_platform.builtin_resources import resource_path
from l10n_platform.domain.errors import DomainError
from l10n_platform.policies import TemplateId
from l10n_platform.policies import TemplateVersion as TemplateVersionFormat
from l10n_platform.storage.models import TemplateVersion
from l10n_platform.templates.renderer import missing_required, render

ALLOWED_BLOCKS = {"if", "unless", "each"}
OUTPUT = "汉化.md"


class TemplateRegistry:
    def __init__(self, builtin_root: Path | None = None):
        self.builtin_root = (
            builtin_root if builtin_root is not None else resource_path("builtin/templates")
        )

    def load_builtin(self, template_id: str, version: str):
        try:
            TypeAdapter(TemplateId).validate_python(template_id)
            TypeAdapter(TemplateVersionFormat).validate_python(version)
        except ValidationError:
            raise DomainError("NOT_FOUND", 404, "模板版本不存在") from None
        root = self.builtin_root.joinpath(template_id, version)
        if (
            not root.is_dir()
            or isinstance(root, Path)
            and not root.resolve().is_relative_to(self.builtin_root.resolve())
        ):
            raise DomainError("NOT_FOUND", 404, "模板版本不存在")
        try:
            manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
            entry = manifest["entry"]
            if (
                not isinstance(entry, str)
                or not entry
                or any(char in entry for char in ("/", "\\"))
                or entry in {".", ".."}
            ):
                raise ValueError("Invalid template entry")
            body_path = root.joinpath(entry)
            if isinstance(body_path, Path) and not body_path.resolve().is_relative_to(
                root.resolve()
            ):
                raise ValueError("Template entry leaves its directory")
            body = body_path.read_text(encoding="utf-8")
            if (manifest.get("template_id"), manifest.get("version")) != (template_id, version):
                raise ValueError("Template manifest does not match its directory")
        except (OSError, KeyError, TypeError, ValueError):
            raise DomainError("TEMPLATE_INVALID", 422, "模板包不完整") from None
        self._validate(manifest, body)
        return manifest, body

    @staticmethod
    def _validate(manifest, body):
        if (
            manifest.get("schema_version") != 1
            or manifest.get("engine") != "restricted-markdown-v1"
            or manifest.get("context_schema") != "template-context.v1"
            or manifest.get("output") != OUTPUT
            or set(manifest.get("allowed_blocks", [])) - ALLOWED_BLOCKS
            or not manifest.get("template_id")
            or not manifest.get("version")
        ):
            raise DomainError("TEMPLATE_INVALID", 422, "模板清单不符合 template.v1")
        digest = "sha256:" + hashlib.sha256(body.encode()).hexdigest()
        if manifest.get("body_sha256") != digest:
            raise DomainError("TEMPLATE_INVALID", 422, "模板正文摘要不一致")

    def get(self, db, template_id: str, version: str):
        row = db.scalar(
            select(TemplateVersion).where(
                TemplateVersion.template_id == template_id,
                TemplateVersion.version == version,
            )
        )
        if row is None:
            manifest, body = self.load_builtin(template_id, version)
            row = TemplateVersion(
                template_id=template_id,
                version=version,
                schema_rev=1,
                body_digest=manifest["body_sha256"],
                body_text=body,
                immutable=True,
                created_at=int(time.time()),
            )
            db.add(row)
            db.flush()
        elif "sha256:" + hashlib.sha256(row.body_text.encode()).hexdigest() != row.body_digest:
            raise DomainError("TEMPLATE_INVALID", 422, "已登记模板正文被篡改")
        return row

    def render(self, db, template_id: str, version: str, context: dict):
        row = self.get(db, template_id, version)
        manifest, _ = self.load_builtin(template_id, version)
        missing_required(context, manifest.get("required_fields", []))
        text = render(row.body_text, context)
        digest = "sha256:" + hashlib.sha256(text.encode()).hexdigest()
        return {
            "text": text,
            "digest": digest,
            "path": OUTPUT,
            "template": {"id": template_id, "version": version, "body_digest": row.body_digest},
        }
