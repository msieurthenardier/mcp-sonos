"""What is kept in `playing.json` about playback, besides the live sessions.

A leaf: of this package it imports only `_reach`. The records themselves are
built and restored by `PlaylistManager`.
"""

from __future__ import annotations

import math
import threading
from typing import Callable, Optional

import requests

SAVE_FILE = "playing.json"


class Placeholder:
    """A saved speaker before it is found: its UID and name. Anything else
    fails as a speaker that cannot be reached does, so every path that takes a
    speaker works on it."""

    def __init__(self, uid: str, name: str):
        object.__setattr__(self, "uid", uid)
        object.__setattr__(self, "player_name", name)

    def __getattr__(self, attribute):
        raise requests.ConnectionError(f"{self.player_name!r} has not been found yet")

    def __setattr__(self, attribute, value):
        self.__getattr__(attribute)


def text(value) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"not a string: {value!r}")
    return value


def number(value, *, optional: bool = False):
    if optional and value is None:
        return None
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(f"not a number: {value!r}")
    return value


class Volumes:
    """Speaker volumes an announcement has changed and not yet put back, by
    UID: `name`, `original`, `announced` and the `speech` URL, plus the
    `speaker` object, which is not saved. Its own leaf lock; `on_change` is
    called outside it."""

    def __init__(self, on_change: Callable[[], None] = lambda: None):
        self.on_change = on_change
        self._lock = threading.Lock()
        self._owed: dict[str, dict] = {}

    def get(self, uid: str) -> Optional[dict]:
        with self._lock:
            return self._owed.get(uid)

    def uids(self) -> list[str]:
        with self._lock:
            return list(self._owed)

    def note(self, uid: str, **entry) -> None:
        with self._lock:
            self._owed[uid] = entry
        self.on_change()

    def drop(self, uid: str) -> None:
        with self._lock:
            found = self._owed.pop(uid, None)
        if found:
            self.on_change()

    def saved(self) -> dict:
        with self._lock:
            return {
                uid: {k: v for k, v in e.items() if k not in ("speaker", "loaded")}
                for uid, e in self._owed.items()
            }

    def load(self, saved: dict) -> bool:
        """Whether every entry was loaded. Loaded ones are marked `loaded`,
        until a new announcement notes them again."""
        complete = True
        for uid, raw in saved.items():
            try:
                entry = {
                    "name": text(raw["name"]),
                    "original": int(number(raw["original"])),
                    "announced": int(number(raw["announced"])),
                    "speech": text(raw["speech"]),
                }
            except (KeyError, TypeError, ValueError):
                complete = False
                continue
            with self._lock:
                self._owed[uid] = {**entry, "speaker": None, "loaded": True}
        return complete
