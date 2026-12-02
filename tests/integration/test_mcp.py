import asyncio
import socket
import sys
import threading
import time
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
import uvicorn
from conftest import PASSWORD
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from l10n_platform.mcp_server import AdminClient


def test_stdio_mcp_uses_live_admin_api(app, admin, m2):
    app.state.settings.secure_cookies = False
    app.state.settings.api_max_page_limit = 1
    second_pool = admin.post(
        "/api/admin/v1/resource-pools",
        json={"name": "second-pool", "routes": m2["pool"]["routes"]},
    )
    assert second_pool.status_code == 201, second_pool.text
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()

    async def verify():
        executable = str(Path(sys.executable).with_name("l10nflow"))
        args = StdioServerParameters(
            command=executable,
            args=["mcp"],
            env={
                "L10NFLOW_MCP_API_URL": f"http://127.0.0.1:{port}",
                "L10NFLOW_MCP_LOGIN": "admin",
                "L10NFLOW_MCP_PASSWORD": PASSWORD,
            },
        )
        async with (
            stdio_client(args) as (incoming, outgoing),
            ClientSession(incoming, outgoing) as session,
        ):
            await session.initialize()
            tools = {tool.name for tool in (await session.list_tools()).tools}
            assert {
                "start_run",
                "get_run",
                "inspect_repository",
                "onboard_repository",
                "channel_status",
                "check_update",
                "usage_stats",
                "kaggle_stats",
                "list_builds",
                "list_deployments",
                "list_releases",
            } <= tools
            pools = await session.call_tool("list_resource_pools", {})
            assert not pools.isError, pools.content
            page = pools.structuredContent
            assert [row["id"] for row in page["data"]] == [m2["pool"]["id"]]
            pools = await session.call_tool(
                "list_resource_pools", {"cursor": page["meta"]["next_cursor"]}
            )
            assert not pools.isError, pools.content
            assert [row["id"] for row in pools.structuredContent["data"]] == [
                second_pool.json()["data"]["id"]
            ]
            assert pools.structuredContent["meta"].get("next_cursor") is None
            key = str(uuid4())
            params = {
                "project": {
                    "name": "Agent project",
                    "slug": "agent-project",
                    "upstream_url": "https://github.com/example/agent",
                    "owner": "test-owner",
                },
                "idempotency_key": key,
            }
            first = await session.call_tool("register_project", params)
            assert not first.isError
            retry = await session.call_tool("register_project", params)
            assert not retry.isError, retry.content
            assert retry.structuredContent["data"] == first.structuredContent["data"]
            project_id = first.structuredContent["data"]["project_id"]
            listed = await session.call_tool("get_project", {"project_id": project_id})
            assert listed.structuredContent["data"]["slug"] == "agent-project"
            blocked = await session.call_tool(
                "start_run",
                {
                    "project_id": project_id,
                    "pool_id": m2["pool"]["id"],
                },
            )
            assert blocked.isError and "CAPABILITY_MISSING" in blocked.content[0].text
            assert PASSWORD not in str(blocked.content)

    try:
        deadline = time.monotonic() + 5
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        assert server.started
        asyncio.run(asyncio.wait_for(verify(), timeout=15))
    finally:
        server.should_exit = True
        thread.join(5)
        listener.close()


def test_late_401_keeps_new_session_and_paired_headers():
    async def verify():
        old_sent = asyncio.Event()
        allow_late_response = asyncio.Event()
        logins = 0

        async def route(request):
            nonlocal logins
            if request.url.path.endswith("/sessions"):
                logins += 1
                assert not request.headers["Cookie"]
                return httpx.Response(
                    201,
                    json={"data": {"csrf_token": f"csrf-{logins}"}},
                    headers={"Set-Cookie": f"l10nflow_session=cookie-{logins}; Path=/"},
                )
            if request.url.path.endswith("/late"):
                assert request.headers["Cookie"] == "l10nflow_session=cookie-1"
                assert request.headers["X-CSRF-Token"] == "csrf-1"
                old_sent.set()
                await allow_late_response.wait()
                return httpx.Response(
                    401,
                    json={"code": "UNAUTHENTICATED"},
                    headers={"Set-Cookie": "l10nflow_session=; Max-Age=0; Path=/"},
                )
            if request.url.path.endswith("/early"):
                assert request.headers["Cookie"] == "l10nflow_session=cookie-1"
                assert request.headers["X-CSRF-Token"] == "csrf-1"
                return httpx.Response(401, json={"code": "UNAUTHENTICATED"})
            assert request.headers["Cookie"] == "l10nflow_session=cookie-2"
            assert request.headers["X-CSRF-Token"] == "csrf-2"
            return httpx.Response(200, json={"data": "ok"})

        async with httpx.AsyncClient(
            base_url="https://fixture.test", transport=httpx.MockTransport(route)
        ) as client:
            admin = AdminClient(client, "admin", "fixture-password")
            late = asyncio.create_task(admin.call("GET", "/late"))
            await old_sent.wait()
            try:
                with pytest.raises(RuntimeError, match="HTTP 401"):
                    await admin.call("GET", "/early")
                assert (await admin.call("POST", "/new"))["data"] == "ok"
            finally:
                allow_late_response.set()
                with pytest.raises(RuntimeError, match="HTTP 401"):
                    await late
            assert (await admin.call("POST", "/new"))["data"] == "ok"
            assert logins == 2

    asyncio.run(asyncio.wait_for(verify(), timeout=10))
