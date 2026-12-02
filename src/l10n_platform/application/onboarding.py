"""Inspect public GitHub sources and queue onboarding through the repository controller."""

import hashlib
import re
import time
from urllib.parse import quote

from sqlalchemy import select

from l10n_platform.adapters.github.repository import repository_name
from l10n_platform.adapters.sources.git_https import SHA
from l10n_platform.application.candidate_commit import CATALOGS
from l10n_platform.application.config_service import append_revision, effective_config
from l10n_platform.domain.errors import DomainError
from l10n_platform.domain.projects import RepositoryInspection
from l10n_platform.orchestration.github_discovery import branch_release
from l10n_platform.policies import LOCALIZATION, T3
from l10n_platform.security.auth import audit
from l10n_platform.storage.models import (
    GithubConnection,
    Operation,
    Project,
    ResourcePool,
    UpstreamPlatformRun,
    UpstreamRelease,
)
from l10n_platform.translation.generic_catalog import MAX_CATALOG_BYTES, MAX_CATALOGS, target_path


def canonical_repository(value):
    value = value.strip()
    repo = repository_name(value if "://" in value else f"https://github.com/{value}")
    if repo is None or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,99}/[a-z0-9_.-]{1,100}", repo):
        raise DomainError("SOURCE_INVALID", 422, "请输入 GitHub owner/repo 或 HTTPS 仓库地址")
    return repo


def inspect_repository(client, repo):
    repo = canonical_repository(repo)

    def read(path, *, optional=False, maximum_bytes=None):
        options = {"maximum_bytes": maximum_bytes} if maximum_bytes is not None else {}
        value = client.json("GET", f"/repos/{repo}{path}", None, missing_ok=optional, **options)
        if value is not None and not isinstance(value, dict):
            raise DomainError("SOURCE_INVALID", 409, "GitHub 仓库响应无效")
        return value

    metadata = read("")
    branch = metadata.get("default_branch")
    if (
        str(metadata.get("full_name", "")).casefold() != repo
        or metadata.get("private") is not False
        or not isinstance(branch, str)
        or not branch
        or len(branch) > 200
    ):
        raise DomainError("SOURCE_INVALID", 409, "上游必须是所请求的公开 GitHub 仓库")
    release = read("/releases/latest", optional=True)
    tag = release_id = None
    if release is not None:
        tag = release.get("tag_name")
        release_id = release.get("id")
        if (
            type(release_id) is not int
            or not 0 < release_id < 2**63
            or not isinstance(tag, str)
            or not tag
            or len(tag) > 255
            or (release.get("draft") is not False or release.get("prerelease") is not False)
        ):
            raise DomainError("SOURCE_INVALID", 409, "上游稳定发行无效")
    ref = f"refs/tags/{tag}" if tag else f"refs/heads/{branch}"
    commit = read(f"/commits/{quote(ref, safe='')}")
    sha = commit.get("sha")
    if not isinstance(sha, str) or not SHA.fullmatch(sha):
        raise DomainError("SOURCE_INVALID", 409, "GitHub 返回了无效提交")
    adapter = "t3code" if repo == "pingdotgg/t3code" else "generic"
    entries = _repository_tree(
        read, sha, CATALOGS if adapter == "t3code" else None, client.settings
    )
    files = {
        entry["path"]
        for entry in entries
        if isinstance(entry, dict)
        and isinstance(entry.get("path"), str)
        and entry.get("type") == "blob"
        and entry.get("mode") == "100644"
        and type(entry.get("size")) is int
        and 0 < entry["size"] <= MAX_CATALOG_BYTES
    }
    if adapter == "t3code":
        paths = sorted(files.intersection(CATALOGS))
        platforms = [
            platform
            for platform, required in T3.platform_catalogs.items()
            if required and set(required) <= files
        ]
    else:
        paths = sorted(path for path in files if target_path(path))
        platforms = []
        if len({target_path(path) for path in paths}) != len(paths):
            raise DomainError("SOURCE_CONFLICT", 409, "多个源文件对应同一目标语言路径")
    if not paths or len(paths) > MAX_CATALOGS:
        raise DomainError("SOURCE_CATALOG_UNAVAILABLE", 409, "未检测到可接入的英文语言文件")
    return RepositoryInspection(
        repository=repo,
        default_branch=branch,
        latest_tag=tag,
        github_release_id=release_id,
        source_sha=sha,
        adapter_id=adapter,
        catalogs=paths,
        platforms=platforms,
    )


def _repository_tree(read, root_sha, catalogs, settings):
    def read_tree(sha, *, recursive=False):
        query = "?recursive=1" if recursive else ""
        try:
            response = read(
                f"/git/trees/{sha}{query}", maximum_bytes=settings.github_tree_max_response_bytes
            )
        except DomainError as exc:
            if exc.code != "RESPONSE_TOO_LARGE":
                raise
            return None
        entries = response.get("tree")
        return entries if response.get("truncated") is False and isinstance(entries, list) else None

    entries = read_tree(root_sha, recursive=True)
    if entries is not None:
        return entries

    # GitHub can truncate a recursive tree even when the body fits our byte budget.
    # For a known adapter only descend into ancestors of its expected catalogs.
    directories = None
    if catalogs is not None:
        directories = set()
        for path in catalogs:
            parts = path.split("/")
            directories.update("/".join(parts[:i]) for i in range(1, len(parts)))
    pending = [(root_sha, "")]
    files = []
    for _ in range(settings.github_tree_max_directory_requests):
        sha, prefix = pending.pop()
        entries = read_tree(sha)
        if entries is None:
            break
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            name = entry.get("path")
            if not isinstance(name, str) or not name or "/" in name or name in (".", ".."):
                continue
            path = prefix + name
            if entry.get("type") == "tree" and (directories is None or path in directories):
                child = entry.get("sha")
                if not isinstance(child, str) or not SHA.fullmatch(child):
                    raise DomainError("SOURCE_INVALID", 409, "GitHub 返回了无效目录")
                pending.append((child, path + "/"))
                if len(pending) > settings.github_tree_max_directory_requests:
                    raise DomainError("SOURCE_LIMIT_EXCEEDED", 409, "GitHub 文件树不完整")
            elif entry.get("type") == "blob" and (
                path in catalogs if catalogs is not None else target_path(path)
            ):
                files.append({**entry, "path": path})
        if not pending:
            return files
    raise DomainError("SOURCE_LIMIT_EXCEEDED", 409, "GitHub 文件树不完整")


def queue_onboarding(db, actor, inspection, body, service):
    locale = body.locale or (
        T3.locale if inspection.adapter_id == "t3code" else LOCALIZATION.default_locale
    )
    if inspection.adapter_id == "t3code" and locale != T3.locale:
        raise DomainError("CAPABILITY_MISSING", 409, "T3 适配器不支持此目标语言")
    if inspection.adapter_id == "generic" and any(
        target_path(path, locale) is None for path in inspection.catalogs
    ):
        raise DomainError("CONFIG_INVALID", 422, "目标语言与通用源目录冲突")
    connections = db.scalars(
        select(GithubConnection)
        .where(
            GithubConnection.enabled.is_(True),
            GithubConnection.admin_id == actor.id,
        )
        .limit(2)
    ).all()
    if len(connections) != 1:
        raise DomainError("CONFIG_BLOCKED", 409, "请配置唯一启用的 GitHub 安装连接")
    connection = connections[0]
    global_policy = effective_config(db, None)["schedule"]["content"] or {}
    pool_id = global_policy.get("localization_pool_id")
    if pool_id:
        pool = db.get(ResourcePool, pool_id)
    else:
        pools = db.scalars(
            select(ResourcePool).where(ResourcePool.project_id.is_(None)).limit(2)
        ).all()
        pool = pools[0] if len(pools) == 1 else None
    if pool is None or pool.project_id is not None:
        raise DomainError("CONFIG_BLOCKED", 409, "请为自动接入配置默认的全局翻译池")
    repo = inspection.repository
    url = f"https://github.com/{repo}"
    name = repo.split("/")[1]
    fragment = hashlib.sha256(repo.encode()).hexdigest()[:12]
    slug = f"{re.sub(r'[^a-z0-9]+', '-', name).strip('-')[:40].rstrip('-') or 'repo'}-{fragment}"
    if db.scalar(select(Project.id).where(Project.slug == slug)):
        raise DomainError("PROJECT_CONFLICT", 409, "该上游仓库已自动登记")
    build_platforms = inspection.platforms if body.public and inspection.latest_tag else []
    initial = (
        {
            "github_release_id": inspection.github_release_id,
            "repository": repo,
            "tag": inspection.latest_tag,
            "commit_sha": inspection.source_sha,
        }
        if inspection.latest_tag is not None
        else branch_release(repo, inspection.default_branch, inspection.source_sha)
    )
    project = Project(
        name=repo,
        slug=slug,
        owner=connection.owner,
        repo_name=f"{slug}-localization",
        upstream_url=url,
        adapter_id=inspection.adapter_id,
        platforms=build_platforms or inspection.platforms[:1] or ["web"],
        enabled=False,
        page_visibility="public" if body.public else "private",
        created_at=int(time.time()),
        onboarding={
            "locale": locale,
            "public_builds": bool(build_platforms),
            **({"shared_build": True} if body.public else {}),
            "catalogs": inspection.catalogs,
            "initial_release": initial,
        },
    )
    db.add(project)
    db.flush()
    db.add(UpstreamRelease(project_id=project.id, discovered_at=int(time.time()), **initial))
    operation = Operation(project_id=project.id, created_at=int(time.time()))
    db.add(operation)
    db.flush()
    append_revision(
        db,
        actor.id,
        project.id,
        "schedule",
        {
            "enabled": True,
            "localization_pool_id": pool.id,
            "release_publish_mode": "automatic",
        },
        0,
    )
    service.enqueue(db, actor, project.id, connection.id)
    audit(
        db,
        actor.id,
        "PROJECT_AUTO_ONBOARDED",
        project.id,
        project.id,
        {"source_sha": inspection.source_sha, "public": body.public},
    )
    return {"project_id": project.id, "operation_id": operation.id, "state": operation.state}


def pending_initial_release(db, project):
    initial = (project.onboarding or {}).get("initial_release")
    if initial is None:
        return None
    release_id = initial["github_release_id"]
    dispatched = set(
        db.scalars(
            select(UpstreamPlatformRun.platform).where(
                UpstreamPlatformRun.project_id == project.id,
                UpstreamPlatformRun.github_release_id == release_id,
            )
        )
    )
    if set(project.platforms) <= dispatched:
        return None
    release = db.get(UpstreamRelease, (project.id, release_id))
    if release is None or any(getattr(release, field) != value for field, value in initial.items()):
        raise DomainError("SOURCE_CONFLICT", 409, "自动接入首轮发行与探测记录不一致")
    return release
