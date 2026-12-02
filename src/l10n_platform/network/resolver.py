import re
from dataclasses import dataclass
from urllib.parse import quote, unquote_to_bytes, urlsplit, urlunsplit

import httpx
from sqlalchemy import select

from l10n_platform.domain.errors import DomainError
from l10n_platform.settings import Settings
from l10n_platform.storage.models import NetworkProfile, NetworkProfileRevision


@dataclass(frozen=True, repr=False)
class Egress:
    proxy: str | None
    timeout: int
    profile_ref: str | None


def profile_revision(db, ref: str):
    identity, marker, revision = ref.partition("@")
    profile = db.get(NetworkProfile, identity, populate_existing=True)
    if not profile or not profile.enabled:
        raise DomainError("NETWORK_UNAVAILABLE", 503, "网络出口不存在或已停用", retryable=True)
    number = int(revision) if marker and revision.isascii() and revision.isdigit() else None
    if marker and (number is None or number < 1):
        raise DomainError("CONFIG_INVALID", 422, "网络出口引用格式无效")
    row = db.scalar(
        select(NetworkProfileRevision).where(
            NetworkProfileRevision.profile_id == identity,
            NetworkProfileRevision.revision == (number or profile.head_revision),
        )
    )
    if not row:
        raise DomainError("CONFIG_INVALID", 422, "网络出口修订不存在")
    return profile, row


def freeze_route(db, content: dict, purpose="github") -> dict:
    route = content[purpose]
    profiles = []
    for ref in route["profile_refs"]:
        profile, revision = profile_revision(db, ref)
        profiles.append({"id": profile.id, "revision": revision.revision})
    if route["mode"] == "proxy_required" and not profiles:
        raise DomainError("CONFIG_BLOCKED", 409, "请先配置必须使用的代理出口")
    return {"mode": route["mode"], "profiles": profiles}


def resolve_egresses(db, vault, snapshot: dict, *, settings: Settings) -> list[Egress]:
    if snapshot["mode"] == "direct":
        return [Egress(None, settings.direct_egress_timeout_seconds, None)]
    results = []
    for item in snapshot["profiles"]:
        ref = f"{item['id']}@{item['revision']}"
        try:
            _, row = profile_revision(db, ref)
        except DomainError as exc:
            if exc.code == "NETWORK_UNAVAILABLE":
                continue
            raise
        proxy = row.content_json["endpoint"].rstrip("/")
        if row.secret_id:
            secret = vault.resolve(db, row.secret_id, purpose="proxy", target=row.profile_id)
            parsed = urlsplit(proxy)
            credentials = (
                f"{quote(secret['username'], safe='')}:{quote(secret['password'], safe='')}"
            )
            authority = f"{credentials}@{parsed.netloc}"
            proxy = urlunsplit((parsed.scheme, authority, "", "", ""))
        results.append(Egress(proxy, row.content_json["timeout_seconds"], ref))
    if not results:
        raise DomainError("NETWORK_UNAVAILABLE", 503, "所有批准的代理出口均已停用", retryable=True)
    return results


def actions_artifact_url(url: str, *, settings: Settings) -> httpx.URL:
    denied = DomainError("DESTINATION_DENIED", 422, "Actions 制品地址不在批准范围内")
    if not isinstance(url, str) or any(ord(c) < 32 or c.isspace() for c in url):
        raise denied
    try:
        # Reject malformed ports in the supplied string, then validate the URL HTTPX will send.
        port = urlsplit(url).port
        parsed = httpx.URL(url)
    except (ValueError, httpx.InvalidURL):
        raise denied from None
    if (
        parsed.scheme != "https"
        or parsed.userinfo
        or port not in (None, 443)
        or not re.fullmatch(settings.github_actions_artifact_host_pattern, parsed.host)
        or not parsed.query
        or "#" in url
    ):
        raise denied
    path = parsed.raw_path.partition(b"?")[0]
    if not path.startswith(b"/actions-results/"):
        raise denied
    # Azure or an intermediary may decode escaped path bytes. Reject delimiters
    # and dot segments even if the client itself would preserve their escapes.
    for segment in path.split(b"/"):
        decoded = unquote_to_bytes(segment)
        if decoded in (b".", b"..") or any(
            byte in b"/\\%" or byte < 32 or byte == 127 for byte in decoded
        ):
            raise denied
    return parsed


def validate_destination(
    url: str, purpose: str = "github", allowed_hosts=None, *, settings: Settings | None = None
):
    settings = settings if settings is not None else Settings()
    if purpose == "github_actions_artifact":
        return actions_artifact_url(url, settings=settings)
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        raise DomainError("DESTINATION_DENIED", 422, "目的地址无效") from None
    if parsed.scheme != "https" or parsed.username or parsed.password or port not in (None, 443):
        raise DomainError("DESTINATION_DENIED", 422, "目的地址不在批准范围内")
    if purpose == "models":
        if not allowed_hosts or parsed.hostname not in allowed_hosts:
            raise DomainError("DESTINATION_DENIED", 422, "模型端点未在批准范围内")
        if parsed.fragment or any(ord(c) < 32 or c.isspace() for c in url):
            raise DomainError("DESTINATION_DENIED", 422, "目的地址无效")
        return
    github_hosts = set(settings.github_allowed_hosts)
    web_host = urlsplit(settings.github_web_base_url).hostname
    github_hosts.update(
        urlsplit(base_url).hostname
        for base_url in (settings.github_api_base_url, settings.github_uploads_base_url)
    )
    oauth = url.startswith(settings.github_web_base_url + "/login/oauth/")
    if purpose != "github" or (parsed.hostname not in github_hosts and not oauth):
        raise DomainError("DESTINATION_DENIED", 422, "目的地址不在批准范围内")
    if parsed.fragment or any(ord(c) < 32 or c.isspace() for c in url):
        raise DomainError("DESTINATION_DENIED", 422, "目的地址无效")
    if parsed.hostname in {"github.com", web_host} and not (
        oauth
        or url.startswith(settings.github_api_base_url + "/")
        or url.startswith(settings.github_uploads_base_url + "/repos/")
    ):
        raise DomainError("DESTINATION_DENIED", 422, "此 HTTP 客户端不访问任意 GitHub 页面")
