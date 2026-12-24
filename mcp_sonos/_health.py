"""Whether the service works, and ending the process when it does not.

A cycle-free leaf module. Docker restarts a process that exits, not one marked
unhealthy, so `watch` asks `/healthz` and exits when it keeps failing. The
probe runs on the event loop without a thread: busy tool threads must not make
the service look broken.
"""

from __future__ import annotations

import asyncio
import faulthandler
import http.client
import os
import sys
import threading
import time
from typing import Callable

PROBE_SECONDS = 3.0
# One hold of the control lock. Loading a 2,000-item native queue takes 125
# calls under it.
HOLD_LIMIT_SECONDS = 600.0
WATCH_INTERVAL_SECONDS = 15.0
WATCH_TIMEOUT_SECONDS = 5.0
WATCH_FAILURES = 4


async def audio_answers(port: int) -> bool:
    """Does the audio host answer? Any response will do; this one is a 404
    that reads no file."""

    async def ask() -> bool:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(b"HEAD /m/healthz HTTP/1.0\r\n\r\n")
            return (await reader.readline()).startswith(b"HTTP/")
        finally:
            writer.close()

    try:
        return await asyncio.wait_for(ask(), PROBE_SECONDS)
    except (OSError, asyncio.TimeoutError):
        return False


def request_health(host: str, port: int) -> int:
    """The status of `GET /healthz`. `http.client` ignores proxy settings."""
    host = {"0.0.0.0": "127.0.0.1", "": "127.0.0.1", "::": "::1"}.get(host, host)
    connection = http.client.HTTPConnection(host, port, timeout=WATCH_TIMEOUT_SECONDS)
    try:
        connection.request("GET", "/healthz")
        return connection.getresponse().status
    finally:
        connection.close()


def die() -> None:
    """Dump every thread's stack and end the process. No `logging`: a stuck
    handler must not keep a broken service alive."""
    faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
    os.write(2, b"mcp-sonos: /healthz kept failing; exiting to be restarted\n")
    sys.stderr.flush()
    os._exit(1)


def watch(
    request: Callable[[], int],
    *,
    sleep: Callable[[float], None] = time.sleep,
    exit: Callable[[], None] = die,
) -> None:
    """Call `exit` after WATCH_FAILURES failures in a row. Nothing counts
    before the first answer: the server may still be starting."""
    answered = False
    failures = 0
    while failures < WATCH_FAILURES:
        sleep(WATCH_INTERVAL_SECONDS)
        try:
            status = request()
        except Exception:
            status = None
        answered = answered or status is not None
        failures = failures + 1 if answered and status != 200 else 0
    exit()


def start_watchdog(host: str, port: int) -> None:
    threading.Thread(
        target=watch, args=(lambda: request_health(host, port),), name="watchdog", daemon=True
    ).start()
