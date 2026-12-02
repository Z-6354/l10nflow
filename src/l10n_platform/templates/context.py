import hashlib
import json
import re
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

from l10n_platform.domain.errors import DomainError
from l10n_platform.policies import LOCALIZATION, locale_name

KINDS = {"translation", "i18n_adapter", "update_channel", "branding", "documentation"}
SUMMARIES = {
    "translation": "更新已验收译文",
    "i18n_adapter": "应用本地化适配补丁",
    "update_channel": "配置更新渠道",
    "branding": "调整品牌资源",
    "documentation": "更新文档",
}
SHA = re.compile(r"^[0-9a-f]{40}$")


def valid_url(value):
    parsed = urlsplit(value)
    return bool(
        value.startswith("https://")
        and parsed.hostname
        and not parsed.username
        and not parsed.password
        and not any(ord(c) < 32 or c.isspace() for c in value)
    )


def build(
    project,
    *,
    release_version,
    source_version,
    repo_url,
    downloads,
    changes,
    template_id,
    template_version,
    template_digest,
    feedback_url=None,
    locale=LOCALIZATION.default_locale,
):
    for url in [project.upstream_url, repo_url, *(item["url"] for item in downloads)]:
        if not valid_url(url):
            raise DomainError("TEMPLATE_FIELD_INVALID", 422, "模板 URL 字段不在批准范围")
    if feedback_url and not valid_url(feedback_url):
        raise DomainError("TEMPLATE_FIELD_INVALID", 422, "反馈 URL 不在批准范围")
    clean_changes = []
    for change in changes:
        path = change["path"]
        if path == "汉化.md" or path.startswith("/") or ".." in Path(path).parts:
            continue
        if change["kind"] not in KINDS:
            raise DomainError("TEMPLATE_FIELD_INVALID", 422, "变更类型无效")
        clean_changes.append(
            {
                "path": path,
                "kind": change["kind"],
                "summary": change.get("summary") or SUMMARIES[change["kind"]],
                "digest": change.get("digest"),
            }
        )
    clean_changes.sort(key=lambda row: row["path"])
    return {
        "project": {"id": project.id, "name": project.name, "slug": project.slug},
        "upstream": {"url": project.upstream_url},
        "localization": {"repo_url": repo_url},
        "source": {"version_or_commit": source_version},
        "release": {"version": release_version},
        "locale": {"code": locale, "display_name": locale_name(locale, native=True)},
        "downloads": {"available": downloads},
        "changes": clean_changes,
        "feedback": {"url": feedback_url} if feedback_url else {},
        "template": {"id": template_id, "version": template_version, "digest": template_digest},
    }


def kind_for(path: str) -> str:
    lowered = path.lower()
    if "locales/" in lowered or "/i18n/" in lowered or lowered.endswith((".po", ".ftl", ".xliff")):
        return "translation"
    if lowered.endswith((".yml", ".yaml")) and "update" in lowered:
        return "update_channel"
    if lowered.startswith(("assets/", "resources/")) and lowered.endswith(
        (".png", ".jpg", ".jpeg", ".svg", ".ico", ".webp")
    ):
        return "branding"
    if lowered.endswith((".md", ".mdx")):
        return "documentation"
    return "i18n_adapter"


def git_runner(arguments, *, cwd):
    try:
        result = subprocess.run(
            arguments, cwd=cwd, capture_output=True, text=True, timeout=120, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        raise DomainError("SOURCE_CONFLICT", 409, "无法读取候选变更") from None
    if result.returncode:
        raise DomainError("SOURCE_CONFLICT", 409, "Git 变更清单读取失败")
    return result.stdout


def changes_from_git(repo, base_sha, head_sha, *, runner=git_runner):
    if not SHA.fullmatch(base_sha) or not SHA.fullmatch(head_sha):
        raise DomainError("SOURCE_INVALID", 409, "变更基线提交无效")
    output = runner(
        ["git", "-c", "core.quotePath=false", "diff", "--name-status", base_sha, head_sha],
        cwd=str(repo),
    )
    changes = []
    for line in output.splitlines():
        pieces = line.split("\t")
        if len(pieces) < 2:
            raise DomainError("SOURCE_CONFLICT", 409, "Git 变更清单格式无效")
        status, path = pieces[0][:1], pieces[-1]
        if path == "汉化.md":
            continue
        if path.startswith("/") or ".." in Path(path).parts:
            raise DomainError("SOURCE_CONFLICT", 409, "变更路径越界")
        if status not in ("A", "M", "D", "R", "C", "T"):
            raise DomainError("SOURCE_CONFLICT", 409, "未知 Git 变更类型")
        kind = kind_for(path)
        changes.append(
            {
                "path": path,
                "kind": kind,
                "summary": SUMMARIES[kind],
                "digest": "sha256:" + hashlib.sha256(f"{status}\0{path}".encode()).hexdigest(),
            }
        )
    changes.sort(key=lambda row: row["path"])
    return changes


def changes_digest(changes):
    canonical = json.dumps(changes, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(canonical.encode()).hexdigest()
