"""The MCP stdio door (``sentrel mcp``) and external clients on both transports, over real
processes and sockets."""

import asyncio
import json
import os
import socket
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx
import uvicorn
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client

from sentrel.main import create_asgi_app
from sentrel.settings import Settings
from tests.factories import (
    make_device,
    make_device_type,
    make_service_key,
    make_site,
    make_tenant,
    make_zone,
)
from tests.mcp_helpers import text_of

TIMEOUT_S = 90
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "probe", "version": "0"},
    },
}
INITIALIZED = {"jsonrpc": "2.0", "method": "notifications/initialized"}
LIST_TOOLS = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}


def _env(settings: Settings) -> dict[str, str]:
    return {
        **{k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "UV_CACHE_DIR")},
        "SENTREL_DATABASE_URL": settings.database_url,
    }


def _command(*extra: str) -> list[str]:
    return ["uv", "run", "sentrel", "mcp", *extra]


async def _seed() -> tuple[str, str]:
    acme = await make_tenant("acme")
    site = await make_site(acme, "depot-north", "Depot North")
    zone = await make_zone(site, "Freezer 1")
    await make_device(zone, await make_device_type(acme), "dev-1")
    _, key = await make_service_key(
        acme, ("mcp:use", "hierarchy:read", "telemetry:read", "alarms:read")
    )
    return key, str(site.id)


async def test_stdio_list_tools_and_call_over_real_subprocess(
    test_settings: Settings, tmp_path: Path
) -> None:
    key, site_id = await _seed()
    params = StdioServerParameters(
        command="uv", args=_command("--service-key", key)[1:], env=_env(test_settings)
    )
    with (tmp_path / "stderr.log").open("w+") as errlog:
        async with (
            asyncio.timeout(TIMEOUT_S),
            stdio_client(params, errlog=errlog) as (read, write),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            names = {t.name for t in (await session.list_tools()).tools}
            assert {"list_sites", "site_overview"} <= names

            sites = await session.call_tool("list_sites", {})
            assert sites.isError is False
            assert sites.structuredContent is not None
            assert [s["slug"] for s in sites.structuredContent["sites"]] == ["depot-north"]

            overview = await session.call_tool("site_overview", {"siteId": site_id})
            assert overview.isError is False
            assert "Depot North" in text_of(overview)
        errlog.seek(0)
        assert key not in errlog.read()


async def test_stdio_other_tenants_device_is_not_found(
    test_settings: Settings, tmp_path: Path
) -> None:
    key, _ = await _seed()
    other = await make_tenant("globex")
    other_site = await make_site(other, "far-away", "Far Away")
    foreign = await make_device(
        await make_zone(other_site, "Hall"), await make_device_type(other), "x-1"
    )
    params = StdioServerParameters(
        command="uv", args=_command("--service-key", key)[1:], env=_env(test_settings)
    )
    with (tmp_path / "stderr.log").open("w+") as errlog:
        async with (
            asyncio.timeout(TIMEOUT_S),
            stdio_client(params, errlog=errlog) as (read, write),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            result = await session.call_tool("get_device", {"deviceId": str(foreign.id)})
    assert result.isError is True
    assert text_of(result) == (
        "No site/zone/device with that id; call list_sites / find_devices to get one."
    )


async def test_stdio_bad_key_exits_2(test_settings: Settings) -> None:
    acme = await make_tenant("acme")
    _, no_scope = await make_service_key(acme, ("hierarchy:read",))
    for bad in ("sk_not-a-real-key", no_scope):
        done = await asyncio.to_thread(
            subprocess.run,
            _command("--service-key", bad),
            env=_env(test_settings),
            capture_output=True,
            text=True,
            timeout=TIMEOUT_S,
            input="",
        )
        assert done.returncode == 2
        assert done.stdout == ""
        assert len(done.stderr.strip().splitlines()) == 1
        assert bad not in done.stderr


async def test_stdio_nothing_but_protocol_on_stdout(test_settings: Settings) -> None:
    key, _ = await _seed()

    def converse() -> tuple[int, list[str], str]:
        # Like a real client, stdin stays open until both replies are in: closing it at once
        # let a loaded server see end-of-input before it answered, and the test read one reply.
        with subprocess.Popen(
            _command(),
            env={**_env(test_settings), "SENTREL_MCP_SERVICE_KEY": key},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as proc:  # closes the pipes on every path
            assert proc.stdin is not None and proc.stdout is not None
            assert proc.stderr is not None
            try:
                for m in (INITIALIZE, INITIALIZED, LIST_TOOLS):
                    proc.stdin.write(json.dumps(m) + "\n")
                proc.stdin.flush()
                got = [proc.stdout.readline(), proc.stdout.readline()]
                proc.stdin.close()
                proc.wait(timeout=TIMEOUT_S)
                rest, err = proc.stdout.read(), proc.stderr.read()
            except BaseException:
                proc.kill()
                raise
        lines = [line.rstrip("\n") for line in got + rest.splitlines() if line.strip()]
        return proc.returncode, lines, err

    returncode, lines, stderr = await asyncio.wait_for(
        asyncio.to_thread(converse), timeout=TIMEOUT_S * 2
    )
    done = subprocess.CompletedProcess([], returncode, "\n".join(lines), stderr)
    assert done.returncode == 0
    lines = done.stdout.splitlines()
    assert len(lines) == 2  # the two replies, nothing else
    replies = [json.loads(line) for line in lines]
    assert all(r["jsonrpc"] == "2.0" and "id" in r for r in replies)
    assert {t["name"] for t in replies[1]["result"]["tools"]} >= {"list_sites"}
    assert key not in done.stderr


class _InProcessServer(uvicorn.Server):
    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


async def test_http_external_client_over_real_socket(test_settings: Settings) -> None:
    key, _ = await _seed()
    port = _free_port()
    server = _InProcessServer(
        uvicorn.Config(
            create_asgi_app(test_settings), host="127.0.0.1", port=port, log_level="warning"
        )
    )
    serving = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(TIMEOUT_S):
            while not server.started:
                if serving.done():
                    serving.result()
                await asyncio.sleep(0.05)
            async with (
                httpx.AsyncClient(headers={"Authorization": f"Bearer {key}"}) as client,
                streamable_http_client(f"http://127.0.0.1:{port}/mcp", http_client=client) as (
                    read,
                    write,
                    _,
                ),
                ClientSession(read, write) as session,
            ):
                await session.initialize()
                assert "list_sites" in {t.name for t in (await session.list_tools()).tools}
                result = await session.call_tool("list_sites", {})
                assert result.isError is False
                assert result.structuredContent is not None
                assert [s["slug"] for s in result.structuredContent["sites"]] == ["depot-north"]
    finally:
        server.should_exit = True
        await serving
