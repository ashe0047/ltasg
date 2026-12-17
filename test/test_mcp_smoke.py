"""Smoke test the real ``ltasg-mcp`` entry point over stdio and HTTP.

Starts the actual console script as a subprocess with a dummy API key, completes
the MCP handshake and lists tools. No tool is called, so LTA is never contacted.
"""

import asyncio
import contextlib
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("fastmcp")
from fastmcp import Client  # noqa: E402
from fastmcp.client.transports import StdioTransport  # noqa: E402

DUMMY_KEY = "dummy-key-not-a-real-credential"
EXPECTED_TOOL_COUNT = 15


def _entry_point() -> str:
    """Path of the installed ``ltasg-mcp`` console script."""
    beside_python = Path(sys.executable).parent / "ltasg-mcp"
    found = str(beside_python) if beside_python.exists() else shutil.which("ltasg-mcp")
    assert found, "ltasg-mcp console script is not installed"
    return found


def _env() -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("LTA_API_KEY", "LTASG_MCP_TOKEN")
    }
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
    assert {"bus_arrivals", "plan_departure", "taxis_nearby"} <= names
    assert [p.name for p in await client.list_prompts()] == ["morning_commute"]
    assert all(t.annotations and t.annotations.read_only_hint for t in tools)


async def test_stdio_entry_point_handshake_and_list_tools():
    transport = StdioTransport(command=_entry_point(), args=[], env=_env())
    async with Client(transport) as client:
        await _assert_tools(client)


@contextlib.asynccontextmanager
async def _http_server(extra_env: dict[str, str] | None = None):
    """Run ``ltasg-mcp --transport http`` on a free loopback port; yield its URL."""
    port = _free_port()
    proc = await asyncio.create_subprocess_exec(
        _entry_point(),
        "--transport",
        "http",
        "--port",
        str(port),
        env={**_env(), **(extra_env or {})},
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    url = f"http://127.0.0.1:{port}/mcp"
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if proc.returncode is not None:
                err = await proc.stderr.read() if proc.stderr else b""
                pytest.fail(f"server exited early ({proc.returncode}): {err!r}")
            with contextlib.suppress(OSError):
                socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
                break
            await asyncio.sleep(0.2)
        else:
            pytest.fail("HTTP server never started listening")
        yield url
    finally:
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=10)
            except TimeoutError:
                proc.kill()
                await proc.wait()


async def test_http_entry_point_handshake_and_list_tools():
    async with _http_server() as url, Client(url) as client:
        await _assert_tools(client)


async def test_http_with_token_rejects_missing_or_wrong_token_and_accepts_right_one():
    import aiohttp

    token = "smoke-test-token-" + "x" * 16  # synthetic
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    headers = {"Accept": "application/json, text/event-stream"}
    async with _http_server({"LTASG_MCP_TOKEN": token}) as url:
        async with aiohttp.ClientSession() as http:
            for auth in (None, "Bearer wrong-token-wrong-token", f"Basic {token}"):
                h = {**headers, **({"Authorization": auth} if auth else {})}
                async with http.post(url, json=body, headers=h) as resp:
                    assert resp.status == 401, (auth, resp.status)
        async with Client(url, auth=token) as client:
            await _assert_tools(client)


def test_http_off_loopback_without_token_refuses_to_start():
    r = subprocess.run(
        [_entry_point(), "--transport", "http", "--host", "0.0.0.0"],
        env=_env(),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r.returncode == 2
    assert "LTASG_MCP_TOKEN" in r.stderr and "Traceback" not in r.stderr
