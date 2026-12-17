"""Smoke test the real ``ltasg-mcp`` entry point over stdio and HTTP.

Starts the actual console script as a subprocess with a dummy API key, completes
the MCP handshake and lists tools. No tool is called, so LTA is never contacted.
"""

import asyncio
import os
import shutil
import socket
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("fastmcp")
from fastmcp import Client  # noqa: E402
from fastmcp.client.transports import StdioTransport  # noqa: E402

DUMMY_KEY = "dummy-key-not-a-real-credential"
EXPECTED_TOOL_COUNT = 14


def _entry_point() -> str:
    """Path of the installed ``ltasg-mcp`` console script."""
    beside_python = Path(sys.executable).parent / "ltasg-mcp"
    found = str(beside_python) if beside_python.exists() else shutil.which("ltasg-mcp")
    assert found, "ltasg-mcp console script is not installed"
    return found


def _env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "LTA_API_KEY"}
    env["LTA_API_KEY"] = DUMMY_KEY
    return env


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def _assert_tools(client: Client) -> None:
    tools = await client.list_tools()
    names = {t.name for t in tools}
    assert len(names) == EXPECTED_TOOL_COUNT, sorted(names)
    assert {"bus_arrivals", "train_service_alerts", "taxis_nearby"} <= names
    assert all(t.annotations and t.annotations.read_only_hint for t in tools)


async def test_stdio_entry_point_handshake_and_list_tools():
    transport = StdioTransport(command=_entry_point(), args=[], env=_env())
    async with Client(transport) as client:
        await _assert_tools(client)


async def test_http_entry_point_handshake_and_list_tools():
    port = _free_port()
    proc = await asyncio.create_subprocess_exec(
        _entry_point(),
        "--transport",
        "http",
        "--port",
        str(port),
        env=_env(),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 30
        last: Exception | None = None
        while time.monotonic() < deadline:
            if proc.returncode is not None:
                err = await proc.stderr.read() if proc.stderr else b""
                pytest.fail(f"server exited early ({proc.returncode}): {err!r}")
            try:
                async with Client(f"http://127.0.0.1:{port}/mcp") as client:
                    await _assert_tools(client)
                return
            except AssertionError:
                raise
            except Exception as exc:  # server not accepting connections yet
                last = exc
                await asyncio.sleep(0.3)
        pytest.fail(f"HTTP server never became ready: {last!r}")
    finally:
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=10)
            except TimeoutError:
                proc.kill()
                await proc.wait()
