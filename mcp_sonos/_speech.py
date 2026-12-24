"""The speech folder: its size limit, and what may be deleted from it.

A cycle-free leaf module. One lock per process is held while a file is found
and its time refreshed, and while files are deleted, so nothing is deleted
between being found and counting as used. It is never held during synthesis,
and `protected` is called before it is taken.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path
from typing import Callable, Mapping

log = logging.getLogger("mcp_sonos.speech")

DEFAULT_LIMIT_MB = 500
RECENT_SECONDS = 3600  # a file used this recently is never deleted

lock = threading.Lock()


def limit_mb(env: Mapping[str, str]) -> int:
    raw = env.get("SPEECH_CACHE_MB", "").strip()
    if not raw:
        return DEFAULT_LIMIT_MB
    try:
        value = int(raw)
        if value > 0:
            return value
    except ValueError:
        pass
    log.warning("SPEECH_CACHE_MB must be a whole number above 0; using %d", DEFAULT_LIMIT_MB)
    return DEFAULT_LIMIT_MB


def use(path: Path) -> bool:
    """Whether the speech file is there; if so it now counts as just used."""
    with lock:
        try:
            if not path.stat().st_size:
                return False
        except OSError:
            return False
        try:
            os.utime(path)
        except OSError:
            pass
        return True


def prune(folder: Path, limit: int, protected: Callable[[], set[str]]) -> None:
    """Delete the least recently used speech until the folder holds at most
    `limit` bytes of it, sparing `protected()` names and recent files."""
    try:
        keep = protected()
        with lock:
            files = []
            for path in folder.glob("tts_*.wav"):
                info = path.stat()
                files.append((info.st_mtime, info.st_size, path))
            total = sum(size for _, size, _ in files)
            recent = time.time() - RECENT_SECONDS
            for used, size, path in sorted(files):
                if total <= limit or used > recent:
                    break
                if path.name not in keep:
                    path.unlink()
                    total -= size
    except Exception as e:
        log.warning("could not prune the speech folder: %s", e)


def remove_parts(folder: Path) -> None:
    """Remove half-written speech. Only at startup: later one may be in use."""
    for path in folder.glob("tts_*.part"):
        try:
            path.unlink()
        except OSError as e:
            log.warning("could not remove %s: %s", path.name, e)
