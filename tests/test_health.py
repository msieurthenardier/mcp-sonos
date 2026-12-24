"""`/healthz`, the watchdog, and what never counts as broken."""

from __future__ import annotations

import asyncio
import socket
import threading
import time

import anyio.to_thread
import pytest
import uvicorn

from mcp_sonos import _health, server
from mcp_sonos import controller as controller_mod
from mcp_sonos.controller import SonosController


@pytest.fixture
def ctl(tmp_path):
    controller = SonosController(cache_dir=tmp_path)
    yield controller
    controller.audio.stop()


def health(ctl):
    return asyncio.run(ctl.health())


def test_healthy_with_busy_tool_threads_and_unreachable_speakers(ctl, monkeypatch):
    def unreachable(*a, **kw):
        raise AssertionError("health asked a speaker")

    monkeypatch.setattr(controller_mod.sp, "discover_speakers", unreachable)

    async def go():
        limiter = anyio.to_thread.current_default_thread_limiter()
        limiter.total_tokens = 1
        async with limiter:
            return await asyncio.wait_for(ctl.health(), 5)

    assert asyncio.run(go()) is None


def test_a_dead_or_silent_audio_host(ctl, monkeypatch):
    monkeypatch.setattr(_health, "PROBE_SECONDS", 0.1)
    ctl.audio.stop()
    assert health(ctl) == "the audio host does not answer"
    with socket.socket() as silent:  # accepts, never answers
        silent.bind(("127.0.0.1", ctl.audio.port))
        silent.listen()
        assert health(ctl) == "the audio host does not answer"


def test_a_long_hold_of_the_control_lock(ctl, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(controller_mod.time, "monotonic", lambda: now[0])
    with ctl._control:
        now[0] += 500
        with ctl._control:  # the outermost hold is what counts
            now[0] += 101
            assert "stuck" in health(ctl)
    assert health(ctl) is None


@pytest.mark.parametrize(
    "answers,asked",
    [
        # Nothing counts before the first answer; a success starts over.
        ([None] * 9 + [200, None, 503, None, 200, 503, None, 503, None], 18),
        ([503] * 4, 4),  # an answer of any kind arms it
    ],
)
def test_the_watchdog_counts_failures_in_a_row(answers, asked):
    left, waits, exits = list(answers), [], []

    def request():
        status = left.pop(0)
        if status is None:
            raise TimeoutError
        return status

    _health.watch(request, sleep=waits.append, exit=lambda: exits.append(len(waits)))
    assert exits == [asked] and waits == [15.0] * asked


def test_the_watchdog_exits_when_the_event_loop_is_blocked(monkeypatch):
    monkeypatch.setattr(_health, "WATCH_TIMEOUT_SECONDS", 0.2)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    web = uvicorn.Server(uvicorn.Config(server.mcp.http_app(), port=port, log_level="error"))
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_until_complete, args=(web.serve(),), daemon=True)
    thread.start()
    release = threading.Event()
    statuses, exits = [], []

    def request():
        statuses.append(None)
        statuses[-1] = _health.request_health("0.0.0.0", port)
        loop.call_soon_threadsafe(release.wait, 10)  # nothing more is served
        return statuses[-1]

    try:
        deadline = time.monotonic() + 5
        while not web.started and time.monotonic() < deadline:
            time.sleep(0.01)
        _health.watch(request, sleep=lambda s: None, exit=lambda: exits.append(1))
        assert statuses == [200, None, None, None, None] and exits == [1]
    finally:
        release.set()
        web.should_exit = True
        thread.join(5)


def test_healthz_reports_the_reason(monkeypatch):
    async def broken():
        return "the audio host does not answer"

    monkeypatch.setattr(server, "health_provider", broken)
    response = asyncio.run(server.healthz(None))
    assert (response.status_code, response.body) == (503, b"the audio host does not answer")


def test_die_dumps_stacks_and_exits(monkeypatch, tmp_path):
    codes = []
    monkeypatch.setattr(_health.os, "_exit", codes.append)
    with open(tmp_path / "stacks", "w") as err:
        monkeypatch.setattr(_health.sys, "stderr", err)
        _health.die()
    assert codes == [1]
    assert "most recent call first" in (tmp_path / "stacks").read_text()
