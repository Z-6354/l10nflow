"""Stdio MCP adapter over the authenticated L10nFlow admin API."""

import contextlib
from dataclasses import dataclass
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

import anyio
import httpx
from mcp.server.fastmcp import FastMCP
from pydantic import Field

from l10n_platform.domain.projects import OnboardInput, ProjectInput
from l10n_platform.settings import Settings

Limit = Annotated[int, Field(ge=1, le=100)]
Offset = Annotated[int, Field(ge=0)]


Platform = Literal["web", "windows", "linux", "android"]


@dataclass(frozen=True, repr=False)
class AdminSession:
    cookie_name: str
    cookie: str
    csrf: str

    def headers(self):
        return {"Cookie": f"{self.cookie_name}={self.cookie}", "X-CSRF-Token": self.csrf}


class AdminClient:
    def __init__(self, client, login, password, *, cookie_name=None):
        self.cookie_name = cookie_name or Settings().session_cookie_name
        self.client = client
        self.login = login
        self.password = password
        self.session: AdminSession | None = None
        self.login_lock = anyio.Lock()

    async def _request(self, method, path, **kwargs):
        try:
            response = await self.client.request(method, f"/api/admin/v1{path}", **kwargs)
            if response.status_code == 204:
                return {}, response
            payload = response.json()
        except (httpx.HTTPError, ValueError):
            raise RuntimeError("L10nFlow admin API unavailable") from None
        if not isinstance(payload, dict):
            raise RuntimeError("Unexpected L10nFlow admin API response")
        return payload, response

    async def call(self, method, path, **kwargs):
        async with self.login_lock:
            if self.session is None:
                payload, response = await self._request(
                    "POST",
                    "/sessions",
                    headers={"Cookie": ""},
                    json={"login": self.login, "password": self.password},
                )
                if response.status_code != 201:
                    raise RuntimeError("L10nFlow authentication failed")
                cookie = response.cookies.get(self.cookie_name)
                csrf = payload.get("data", {}).get("csrf_token")
                if not cookie or not isinstance(csrf, str) or not csrf:
                    raise RuntimeError("L10nFlow authentication returned an incomplete session")
                self.session = AdminSession(self.cookie_name, cookie, csrf)
            # Each login creates a new generation, even if the values happen to match.
            session = self.session
        headers = {**kwargs.pop("headers", {}), **session.headers()}
        payload, response = await self._request(method, path, headers=headers, **kwargs)
        status = response.status_code
        if status == 401:
            async with self.login_lock:
                if self.session is session:
                    self.session = None
        if not 200 <= status < 300:
            code = payload.get("code")
            safe_code = (
                code
                if isinstance(code, str)
                and code.isascii()
                and code.isidentifier()
                and code.isupper()
                and len(code) <= 64
                else "API_ERROR"
            )
            raise RuntimeError(f"L10nFlow {safe_code} (HTTP {status})")
        return {"data": payload["data"], "meta": payload.get("meta", {})}


def create_server(admin):
    server = FastMCP("L10nFlow")

    @server.tool()
    async def list_projects(limit: Limit = 50, cursor: UUID | None = None) -> dict[str, Any]:
        """List projects visible to the configured administrator."""
        return await admin.call(
            "GET", "/projects", params={"limit": limit, "cursor": str(cursor or "")}
        )

    @server.tool()
    async def get_project(project_id: UUID) -> dict[str, Any]:
        """Read project settings and repository setup progress."""
        return await admin.call("GET", f"/projects/{project_id}")

    @server.tool()
    async def register_project(project: ProjectInput, idempotency_key: UUID) -> dict[str, Any]:
        """Register a project. Reuse the same key when retrying the same registration."""
        return await admin.call(
            "POST",
            "/projects",
            json=project.model_dump(mode="json"),
            headers={"Idempotency-Key": str(idempotency_key)},
        )

    @server.tool()
    async def inspect_repository(repository: str) -> dict[str, Any]:
        """Inspect a public GitHub repository for supported catalogs and build platforms."""
        return await admin.call("GET", "/projects/inspect", params={"source": repository})

    @server.tool()
    async def onboard_repository(project: OnboardInput, idempotency_key: UUID) -> dict[str, Any]:
        """Queue automatic repository setup and localization. Public delivery defaults to false."""
        return await admin.call(
            "POST",
            "/projects/onboard",
            json=project.model_dump(mode="json"),
            headers={"Idempotency-Key": str(idempotency_key)},
        )

    @server.tool()
    async def channel_status(
        project_id: UUID, platform: Platform, arch: str, channel: str = "stable"
    ) -> dict[str, Any]:
        """Read the latest signed channel manifest for a project platform."""
        return await admin.call(
            "GET", f"/projects/{project_id}/channels/{platform}/{arch}/{channel}"
        )

    @server.tool()
    async def check_update(
        project_id: UUID, platform: Platform, arch: str, channel: str = "stable", sequence: int = 0
    ) -> dict[str, Any]:
        """Check whether a remote signed channel sequence is newer than a local sequence."""
        manifest = await admin.call(
            "GET", f"/projects/{project_id}/channels/{platform}/{arch}/{channel}"
        )
        signed = manifest["data"].get("signed", {})
        remote = signed.get("sequence", 0)
        return {
            "data": {
                "available": remote > sequence,
                "sequence": remote,
                "version": signed.get("release", {}).get("version"),
            }
        }

    @server.tool()
    async def list_resource_pools(cursor: str | None = None) -> dict[str, Any]:
        """List resource pools. Pass meta.next_cursor to read the next page."""
        params = {"cursor": cursor} if cursor is not None else {}
        return await admin.call("GET", "/resource-pools", params=params)

    @server.tool()
    async def start_run(project_id: UUID, pool_id: UUID) -> dict[str, Any]:
        """Queue a localization run using the project's verified source and selected pool."""
        return await admin.call(
            "POST", f"/projects/{project_id}/runs", json={"pool_id": str(pool_id)}
        )

    @server.tool()
    async def list_runs(project_id: UUID, limit: Limit = 30) -> dict[str, Any]:
        """List recent runs, steps and error codes for one project."""
        return await admin.call("GET", f"/projects/{project_id}/runs", params={"limit": limit})

    @server.tool()
    async def get_run(run_id: UUID) -> dict[str, Any]:
        """Read persisted progress and redacted failure diagnostics."""
        return await admin.call("GET", f"/runs/{run_id}")

    @server.tool()
    async def usage_stats(
        group_by: Literal["project", "run", "platform", "model"] = "model",
        project_id: UUID | None = None,
        run_id: UUID | None = None,
        platform: Platform | None = None,
        model_id: UUID | None = None,
        limit: Limit = 50,
        offset: Offset = 0,
    ) -> dict[str, Any]:
        """Read token counts and unknown calls for a selected scope."""
        return await admin.call(
            "GET",
            "/stats/usage/breakdown",
            params={
                "group_by": group_by,
                "limit": limit,
                "offset": offset,
                **{
                    k: str(v)
                    for k, v in {
                        "project_id": project_id,
                        "run_id": run_id,
                        "platform": platform,
                        "model_id": model_id,
                    }.items()
                    if v is not None
                },
            },
        )

    @server.tool()
    async def kaggle_stats(
        project_id: UUID | None = None, run_id: UUID | None = None
    ) -> dict[str, Any]:
        """Read Android cloud build timings and sample counts."""
        return await admin.call(
            "GET",
            "/stats/kaggle",
            params={
                k: str(v)
                for k, v in {"project_id": project_id, "run_id": run_id}.items()
                if v is not None
            },
        )

    @server.tool()
    async def list_releases(
        project_id: UUID, limit: Limit = 50, cursor: str | None = None
    ) -> dict[str, Any]:
        """List reserved and published releases with a pagination cursor."""
        params = {"limit": limit, **({"cursor": cursor} if cursor is not None else {})}
        return await admin.call("GET", f"/projects/{project_id}/releases", params=params)

    @server.tool()
    async def list_builds(project_id: UUID) -> dict[str, Any]:
        """Read stored build statuses and verified artifact receipts."""
        return await admin.call("GET", f"/projects/{project_id}/builds")

    @server.tool()
    async def list_deployments(project_id: UUID) -> dict[str, Any]:
        """Read deployment statuses and receipt digests."""
        return await admin.call("GET", f"/projects/{project_id}/deployments")

    return server


def run_stdio(settings):
    url = settings.mcp_api_url
    if not url or not settings.mcp_login or not settings.mcp_password:
        raise SystemExit("Set L10NFLOW_MCP_API_URL, L10NFLOW_MCP_LOGIN and L10NFLOW_MCP_PASSWORD")
    parsed = urlsplit(url)
    if (
        not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or parsed.scheme != "https"
        and not (parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "::1"})
    ):
        raise SystemExit("MCP API URL must be an HTTPS origin or a loopback HTTP origin")

    async def serve():
        async with httpx.AsyncClient(base_url=url, timeout=30, trust_env=False) as client:
            admin = AdminClient(
                client,
                settings.mcp_login,
                settings.mcp_password.get_secret_value(),
                cookie_name=settings.session_cookie_name,
            )
            try:
                await create_server(admin).run_stdio_async()
            finally:
                if admin.session is not None:
                    with anyio.move_on_after(3, shield=True):
                        with contextlib.suppress(RuntimeError):
                            await admin._request(
                                "DELETE", "/session", headers=admin.session.headers()
                            )

    anyio.run(serve)
