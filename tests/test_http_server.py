"""The HTTP server: startup refusals, bearer-token auth, health, tool listing."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest
import uvicorn
from fastmcp import Client, FastMCP
from starlette.testclient import TestClient

from mcp_sonos import server
from mcp_sonos._startup import BearerTokenVerifier, StartupError, bind_address

TOKEN = "a1" * 32


def _token_file(tmp_path, content: str) -> str:
    path = tmp_path / "token"
    path.write_text(content)
    return str(path)


# --- startup -----------------------------------------------------------------

BAD = ["unset", "empty-var", "missing", "directory", "unreadable",
       "empty-file", "short", "short-after-strip", "non-ascii",
       "inner-space", "control-char"]


@pytest.mark.parametrize("case", BAD)
def test_bad_token_stops_startup_before_controller(case, tmp_path, monkeypatch):
    content = {
        "empty-file": "",
        "short": "s" * 31,
        "short-after-strip": "  " + "s" * 31 + "\n\n",
        "non-ascii": "é" * 40,
        "inner-space": "s" * 20 + " " + "s" * 20,
        "control-char": "s" * 20 + "\x01" + "s" * 20,
        "unreadable": TOKEN,
    }.get(case, "")
    path = _token_file(tmp_path, content)
    if case == "unreadable":
        os.chmod(path, 0)
        if os.access(path, os.R_OK):
            pytest.skip("running as a user that ignores file modes")
    value = {
        "empty-var": "",
        "missing": str(tmp_path / "nope"),
        "directory": str(tmp_path),
    }.get(case, path)
    if case == "unset":
        monkeypatch.delenv("MCP_TOKEN_FILE", raising=False)
    else:
        monkeypatch.setenv("MCP_TOKEN_FILE", value)

    def no_controller():
        raise AssertionError("SonosController constructed")

    monkeypatch.setattr(server, "SonosController", no_controller)
    with pytest.raises(SystemExit) as exc:
        server.main()
    message = str(exc.value.code)
    assert "MCP_TOKEN_FILE" in message
    if content.strip():
        assert content.strip() not in message


def test_module_entry_point_exits_nonzero():
    """`python -m mcp_sonos.server` turns a refusal into a failing exit."""
    env = {k: v for k, v in os.environ.items() if k != "MCP_TOKEN_FILE"}
    proc = subprocess.run(
        [sys.executable, "-m", "mcp_sonos.server"],
        env=env, capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode != 0
    assert "mcp-sonos: " in proc.stderr  # a refusal, not an unrelated crash


def test_bind_address(monkeypatch):
    monkeypatch.delenv("MCP_HOST", raising=False)
    monkeypatch.delenv("MCP_PORT", raising=False)
    assert bind_address() == ("127.0.0.1", 9100)
    monkeypatch.setenv("MCP_HOST", "0.0.0.0")
    monkeypatch.setenv("MCP_PORT", "9200")
    assert bind_address() == ("0.0.0.0", 9200)
    for bad in ("x", "0", "70000", "-1"):
        monkeypatch.setenv("MCP_PORT", bad)
        with pytest.raises(StartupError, match="MCP_PORT"):
            bind_address()


def test_main_runs_stateless_http_with_the_token(tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_TOKEN_FILE", _token_file(tmp_path, TOKEN + "\n"))
    monkeypatch.delenv("MCP_HOST", raising=False)
    monkeypatch.delenv("MCP_PORT", raising=False)
    calls = []
    fake = SimpleNamespace(
        library=SimpleNamespace(start=lambda: calls.append("scan")),
        playlists=SimpleNamespace(restore_speech=lambda: calls.append("speech")),
        clean_speech_at_startup=lambda: calls.append("clean"),
        resume_playback=lambda: calls.append("resume"),
        health=None,
    )
    monkeypatch.setattr(server, "start_watchdog", lambda *a: calls.append(("watchdog", *a)))
    monkeypatch.setattr(server, "health_provider", None)  # restored afterwards
    monkeypatch.setattr(server, "SonosController", lambda: fake)
    monkeypatch.setattr(server, "register_tools", lambda m, c: calls.append(c))
    monkeypatch.setattr(server.mcp, "run", lambda **kw: calls.append(kw))
    monkeypatch.setattr(server.mcp, "auth", None)  # restored afterwards
    server.main()
    assert calls == [
        fake,
        "scan",
        "clean",
        "speech",
        "resume",
        ("watchdog", "127.0.0.1", 9100),
        {"transport": "http", "host": "127.0.0.1", "port": 9100, "stateless_http": True},
    ]
    assert asyncio.run(server.mcp.auth.verify_token(TOKEN)) is not None


# --- the real app ------------------------------------------------------------


def _tool_names(mcp) -> set[str]:
    async def go():
        return {t.name for t in await mcp.list_tools()}

    return asyncio.run(go())


@pytest.fixture
def app():
    """The module-global server's ASGI app, with tools and auth; restored after."""
    before_auth = server.mcp.auth
    before_tools = _tool_names(server.mcp)
    server.register_tools(server.mcp, SimpleNamespace())
    server.mcp.auth = BearerTokenVerifier(TOKEN)
    try:
        yield server.mcp.http_app(stateless_http=True)
    finally:
        server.mcp.auth = before_auth
        for name in _tool_names(server.mcp) - before_tools:
            server.mcp.local_provider.remove_tool(name)


@pytest.fixture
def base_url(app):
    """Serve `app` with uvicorn on an ephemeral loopback port."""
    srv = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error", lifespan="on")
    )
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not srv.started:
        assert time.monotonic() < deadline, "server did not start"
        time.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{srv.servers[0].sockets[0].getsockname()[1]}"
    finally:
        srv.should_exit = True
        thread.join(timeout=10)


def test_valid_token_lists_every_tool(base_url):
    expected = FastMCP("expected")
    server.register_tools(expected, SimpleNamespace())

    async def go():
        async with Client(f"{base_url}/mcp", auth=TOKEN) as client:
            return {t.name for t in await client.list_tools()}

    names = asyncio.run(go())
    assert names == _tool_names(expected)
    assert "list_speakers" in names


INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "t", "version": "0"},
    },
}


@pytest.mark.parametrize(
    "authorization",
    [None, b"Bearer " + b"b2" * 32, b"Bearer " + "é".encode() * 32,
     b"Bearer " + TOKEN.encode() + b"x", b"Basic " + TOKEN.encode()],
    ids=["missing", "wrong", "non-ascii", "longer", "other-scheme"],
)
def test_bad_credentials_get_401(app, authorization):
    headers = [(b"accept", b"application/json, text/event-stream")]
    if authorization is not None:
        headers.append((b"authorization", authorization))
    with TestClient(app) as client:
        response = client.post("/mcp", json=INIT, headers=headers)
    assert response.status_code == 401


def test_healthz_needs_no_token_and_reveals_nothing(app):
    with TestClient(app) as client:
        response = client.get("/healthz")
    assert response.status_code == 200
    assert response.text == "ok"
