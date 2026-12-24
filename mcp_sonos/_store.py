"""Saved state: versioned JSON files in one folder, and the URL secret.

A cycle-free leaf module. One writer thread does all writing: it notes the
change number, then asks the snapshot function of each changed file for its
data, then writes a temporary file, flushes it to disk and renames it.
`changed()` only raises the number, so it is safe under any lock; `wait()`
blocks until a write covering the changes so far is done, so call it with no
lock held.

Loading happens before the first `add()`, so nothing is written until then.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable

log = logging.getLogger("mcp_sonos.store")

VERSION = 1
SECRET_BYTES = 32
# How long `wait` gives a write that neither succeeds nor fails.
WAIT_SECONDS = 10.0
# Copies set aside that are kept for each file, and the files there are.
KEPT_COPIES = 5
_NAMES = ("playlists.json", "playing.json", "secret")


def _reason(error: Exception) -> str:
    """Why, without the path an `OSError` message would carry."""
    return getattr(error, "strerror", None) or type(error).__name__


def _replace(path: Path, data: bytes) -> None:
    """Set `path`'s contents atomically; the file is readable by us only."""
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)
    folder = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(folder)  # or the rename may not survive a power cut
    finally:
        os.close(folder)


def _aside_name(path: Path) -> Path:
    return path.with_name(f"{path.name}.bad-{time.time_ns()}-{secrets.token_hex(4)}")


def _trim(path: Path) -> None:
    """Delete all but the newest copies set aside from `path`."""
    stamp = re.compile(re.escape(path.name) + r"\.bad-(\d+)-")
    try:
        copies = [(int(m[1]), p) for p in path.parent.iterdir() if (m := stamp.match(p.name))]
        for _, old in sorted(copies, reverse=True)[KEPT_COPIES:]:
            old.unlink()
    except OSError as e:
        log.warning("cannot remove old copies of %s: %s", path.name, _reason(e))


def _set_aside(path: Path) -> None:
    path.rename(_aside_name(path))
    _trim(path)


class Store:
    """`folder=None` keeps nothing: nothing is written and `wait` succeeds."""

    def __init__(self, folder: Path | None):
        self.folder = folder
        self._cond = threading.Condition()
        self._files: dict[str, Callable[[], dict]] = {}
        self._changes = 0
        self._dirty: set[str] = set()  # files changed since they were written
        self._attempted = 0  # the change number the last write covered
        self._error: str | None = None  # how that write ended
        self._blocked: str | None = None  # why nothing may be written
        self.intact = True  # False once a state file was not loaded in full
        self._closed = False
        self._thread: threading.Thread | None = None
        if folder is None:
            log.warning("MCP_STATE_DIR is not set: playlists are kept in memory only")
            return
        try:
            if not folder.is_dir():
                folder.mkdir(parents=True)
                folder.chmod(0o700)
        except OSError as e:
            log.error("cannot use the state folder, running from memory: %s", e)
        for name in _NAMES:
            _trim(folder / name)
            for left in folder.glob(f"{name}.*.tmp"):  # from a crash mid-write
                try:
                    left.unlink()
                except OSError as e:
                    log.warning("cannot remove %s: %s", left.name, _reason(e))

    # ---- reading (at startup) -----------------------------------------------

    def secret(self) -> bytes:
        """The saved random key, created on first use. Never logged."""
        fresh = secrets.token_bytes(SECRET_BYTES)
        if self.folder is None:
            return fresh
        path = self.folder / "secret"
        try:
            try:
                saved = path.read_bytes()
            except FileNotFoundError:
                pass
            except OSError:
                _set_aside(path)
            else:
                if len(saved) == SECRET_BYTES:
                    return saved
                _set_aside(path)
            _replace(path, fresh)
        except OSError as e:
            log.warning("cannot save the URL secret; song URLs will change at a restart: %s", e)
        return fresh

    def load(self, name: str) -> dict | None:
        """A file's data, or None. A bad or newer file is renamed aside."""
        if self.folder is None:
            return None
        try:
            data = json.loads((self.folder / name).read_bytes())
            if not isinstance(data, dict) or data.get("version") != VERSION:
                raise ValueError(f"not a version {VERSION} state file")
        except FileNotFoundError:
            return None
        except (OSError, ValueError, RecursionError) as e:
            log.error("cannot load %s, starting without it: %s", name, e)
            self.set_aside(name)
            return None
        return data

    def set_aside(self, name: str) -> None:
        self.intact = False
        try:
            _set_aside(self.folder / name)
        except OSError as e:
            self._block(name, e)

    def keep_copy(self, name: str) -> None:
        """Keep the original of a file that was only partly loaded."""
        self.intact = False
        path = self.folder / name
        try:
            shutil.copyfile(path, _aside_name(path))
            _trim(path)
        except OSError as e:
            self._block(name, e)

    def _block(self, name: str, error: OSError) -> None:
        self._blocked = f"{name} could not be preserved, so nothing is written: {_reason(error)}"
        log.error("%s", self._blocked)

    # ---- writing ------------------------------------------------------------

    def add(self, name: str, snapshot: Callable[[], dict]) -> None:
        """Keep `name` up to date with what `snapshot` returns."""
        if self.folder is None:
            return
        with self._cond:
            self._files[name] = snapshot
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._write_loop, name="state-writer", daemon=True
                )
                self._thread.start()

    def changed(self, name: str | None = None) -> None:
        """`name` is the file it concerns; without one, all of them."""
        with self._cond:
            self._dirty |= {name} if name else set(self._files)
            self._changes += 1
            self._cond.notify_all()

    def wait(self, seconds: float | None = None) -> str | None:
        """Wait for the changes so far to be written; the reason if they were not."""
        if self.folder is None:
            return None
        seconds = WAIT_SECONDS if seconds is None else seconds
        with self._cond:
            number = self._changes
            if not self._cond.wait_for(lambda: self._attempted >= number, seconds):
                return f"the write did not finish within {seconds:g} s"
            return self._error

    def close(self) -> None:
        """Write what is pending and end the writer (tests)."""
        with self._cond:
            self._closed = True
            self._cond.notify_all()
        if self._thread:
            self._thread.join(WAIT_SECONDS)

    def _write_loop(self) -> None:
        while True:
            with self._cond:
                self._cond.wait_for(lambda: self._closed or self._changes > self._attempted)
                if self._changes <= self._attempted:
                    return
                number, names = self._changes, self._dirty
                self._dirty = set()
                files = [(n, s) for n, s in self._files.items() if n in names]
            error = self._blocked
            if error is None:
                try:
                    for name, snapshot in files:
                        data = {"version": VERSION, **snapshot()}
                        _replace(self.folder / name, json.dumps(data).encode("ascii"))
                except Exception as e:
                    error = f"could not write the state folder: {_reason(e)}"
                    log.error("%s", error)
            with self._cond:
                if error:
                    self._dirty |= names  # tried again with the next change
                self._attempted, self._error = number, error
                self._cond.notify_all()
