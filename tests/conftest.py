"""Shared fixtures and helpers for the MCP TradingView E2E tests."""

import json
import os
from pathlib import Path

import asyncio

import pytest
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SERVER_SCRIPT = PROJECT_ROOT / "tests" / "mcp_server_mocked.py"


def parse_tool_result(result) -> dict:
    """Extract the JSON payload from a CallToolResult."""
    assert result.content, "Tool returned no content"
    text = result.content[0].text
    return json.loads(text)


def parse_resource_result(result) -> str:
    """Extract the text from a ReadResourceResult."""
    assert result.contents, "Resource returned no content"
    return result.contents[0].text


class _McpClient:
    """Wrapper that binds a ClientSession to the event loop used to start the server."""

    def __init__(self, loop: asyncio.AbstractEventLoop, session: ClientSession):
        self._loop = loop
        self._session = session

    def run(self, coro):
        """Run *coro* on the session's event loop."""
        return self._loop.run_until_complete(coro)

    def __getattr__(self, name: str):
        """Proxy attribute access to the underlying ClientSession."""
        return getattr(self._session, name)


@pytest.fixture(scope="session")
def mcp_client(request) -> _McpClient:
    """Start the mocked MCP server over stdio and yield a connected client proxy."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    env = {
        **os.environ,
        "PYTHONPATH": str(PROJECT_ROOT),
        "COVERAGE_PROCESS_START": str(PROJECT_ROOT / "pyproject.toml"),
    }
    server_params = StdioServerParameters(
        command="uv",
        args=["run", "python", str(SERVER_SCRIPT)],
        env=env,
        cwd=str(PROJECT_ROOT),
    )

    session_queue: asyncio.Queue[ClientSession] = asyncio.Queue()
    shutdown_event = asyncio.Event()

    async def _lifecycle():
        """Keep the stdio client and session alive in a single task."""
        cm = stdio_client(server_params)
        read, write = await cm.__aenter__()
        try:
            session_cm = ClientSession(read, write)
            session = await session_cm.__aenter__()
            try:
                await session.initialize()
                await session_queue.put(session)
                await shutdown_event.wait()
            finally:
                await session_cm.__aexit__(None, None, None)
        finally:
            await cm.__aexit__(None, None, None)

    lifecycle_task = loop.create_task(_lifecycle())
    session = loop.run_until_complete(session_queue.get())

    def cleanup():
        shutdown_event.set()
        loop.run_until_complete(lifecycle_task)
        loop.close()

    request.addfinalizer(cleanup)
    return _McpClient(loop, session)
