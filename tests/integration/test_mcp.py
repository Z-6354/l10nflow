import asyncio
import socket
import sys
import threading
import time
from pathlib import Path
from uuid import uuid4

import uvicorn
from conftest import PASSWORD
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def test_stdio_mcp_uses_live_admin_api(app, admin, m2):
    app.state.settings.secure_cookies = False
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
                "usage_stats",
                "kaggle_stats",
                "list_builds",
                "list_deployments",
                "list_releases",
            } <= tools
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
