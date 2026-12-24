"""Locks and coordinator helpers shared by `controller.py` and `playlists.py`.

A cycle-free leaf module: of this package it imports only `_reach`.

Two locks matter here (see CLAUDE.md "Locks"):

- The **control lock** (`ControlLock`, one per `SonosController`) covers
  every regroup and transport command, and the topology reads that decide
  them.
- The **topology lock** (`topology_lock`, one per process) is a leaf that
  serializes SoCo's `ZoneGroupState` polls and cache clears. SoCo locks its
  own set updates, but not "clear, poll, then read": another thread could
  clear or refill the shared cache from a different speaker in between.
"""

from __future__ import annotations

import logging
import threading
import time
from functools import wraps
from typing import Callable, Optional

from soco import SoCo
from soco.exceptions import SoCoSlaveException
from soco.services import Service
from soco.zonegroupstate import ZoneGroupState

from ._reach import never_connected, unreachable


log = logging.getLogger(__name__)

topology_lock = threading.RLock()


def serialized(method: Callable) -> Callable:
    """Run `method` under the topology lock."""

    @wraps(method)
    def inner(*args, **kwargs):
        with topology_lock:
            return method(*args, **kwargs)

    return inner


def _install_topology_lock() -> None:
    """Wrap `ZoneGroupState.poll` and `clear_cache` once, at class level.

    Class level because discovery creates and polls these objects before the
    controller ever sees them, and SoCo's own `@only_on_master` checks,
    `join` and `unjoin` poll and clear them too.
    """
    if getattr(ZoneGroupState, "_mcp_serialized", False):
        return
    ZoneGroupState.poll = serialized(ZoneGroupState.poll)
    ZoneGroupState.clear_cache = serialized(ZoneGroupState.clear_cache)
    ZoneGroupState._mcp_serialized = True


# A connection that was never made is tried once more, after this pause.
CONNECT_RETRY_PAUSE_SECONDS = 0.3


def retrying_connect(send: Callable) -> Callable:
    @wraps(send)
    def inner(*args, **kwargs):
        try:
            return send(*args, **kwargs)
        except Exception as e:
            if not never_connected(e):
                raise
            log.warning("could not connect, trying once more: %s", e)
        time.sleep(CONNECT_RETRY_PAUSE_SECONDS)
        return send(*args, **kwargs)

    return inner


def _install_connect_retry() -> None:
    """Wrap `Service.send_command`, which sends every UPnP action, once. Safe
    for commands too: without a connection nothing was sent."""
    if getattr(Service, "_mcp_retries_connect", False):
        return
    Service.send_command = retrying_connect(Service.send_command)
    Service._mcp_retries_connect = True


_install_topology_lock()
_install_connect_retry()


class ControlLock:
    """A re-entrant lock that can say whether this thread holds it."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._owner: int | None = None
        self._depth = 0
        # When the present outermost hold began; the health check reads it.
        self.held_since: float | None = None

    def __enter__(self) -> "ControlLock":
        self._lock.acquire()
        self._owner = threading.get_ident()
        self._depth += 1
        if self._depth == 1:
            self.held_since = time.monotonic()
        return self

    def __exit__(self, *exc) -> None:
        self._depth -= 1
        if not self._depth:
            self._owner = self.held_since = None
        self._lock.release()

    def held(self) -> bool:
        return self._owner == threading.get_ident()


class GroupingError(RuntimeError):
    """Raised when forming a target group fails mid-execution, its resulting
    topology can't be confirmed within the poll cap, a speaker cannot be
    ungrouped, or a coordinator-only command still fails after a
    topology-view resync.

    No rollback is attempted: because the executor stops bystanders before
    unjoining or joining anyone, a mid-sequence failure leaves at most
    silence and partial grouping — never a bystander left playing target
    audio. For a grouping failure the message names the failing step, the
    requested target names, and a cache-cleared snapshot of the observed
    topology of every speaker the plan touched, so the caller (agent) can
    decide whether to retry.
    """


def coordinator_of(speaker: SoCo) -> SoCo:
    """Return the coordinator for `speaker`, or `speaker` itself.

    SoCo briefly returns `group.coordinator = None` after rapid topology
    changes. In that state the speaker is effectively a coordinator-of-
    one, so we report it as such. This makes every downstream call
    (transport, now-playing, group lookups) robust against the lull.
    """
    with topology_lock:
        try:
            group = speaker.group
            if group and group.coordinator is not None:
                return group.coordinator
        except Exception:
            pass
        return speaker


def group_members_of(speaker: SoCo) -> list[str]:
    """Names of `speaker`'s group members (guarded like `coordinator_of`)."""
    with topology_lock:
        try:
            group = speaker.group
            if group and group.members:
                return sorted(m.player_name for m in group.members)
        except Exception:
            pass
        return [speaker.player_name]


def group_member_uids_of(speaker: SoCo) -> list[str]:
    """Same guarded shape as `group_members_of`, but UIDs instead of names."""
    with topology_lock:
        try:
            group = speaker.group
            if group and group.members:
                return sorted(m.uid for m in group.members)
        except Exception:
            pass
        return [speaker.uid]


def seek_quietly(speaker, position: Optional[str]) -> None:
    """Seek, or stay at the start if the host cannot (no range support). A
    speaker that cannot be reached raises: the position is still wanted."""
    if position and position != "0:00:00":
        try:
            speaker.seek(position)
        except Exception as e:
            if unreachable(e):
                raise


def restore_volumes(owed: dict) -> None:
    """Put back each `uid -> (speaker, volume, announced)` unless someone has
    changed it since. One that cannot be reached stays in `owed`."""
    for uid, (speaker, volume, announced) in list(owed.items()):
        try:
            if speaker.volume == announced:
                speaker.volume = volume
        except Exception as e:
            log.warning("could not restore a volume: %s", e)
            if unreachable(e):
                continue
        owed.pop(uid, None)


def play_at(speaker, url: str, title: str, position: Optional[str]):
    """Play `url` again from `position`. Returns the coordinator used."""
    coord = command_following(speaker, lambda c: c.play_uri(url, title=title))
    seek_quietly(coord, position)
    return coord


def play_queue_at(speaker, index: int, play_mode: str, position: Optional[str]):
    """Play the speaker's own queue again from where it was. The play mode is
    restored only if the queue started."""
    coord = command_following(speaker, lambda c: c.play_from_queue(index))
    seek_quietly(coord, position)
    coord.play_mode = play_mode
    return coord


def current_uri(speaker) -> str:
    """The URI `speaker`'s transport is on: `x-rincon-queue:<uid>#0` for its
    own queue, `x-rincon:<uid>` for a follower. Not the track's URI."""
    info = speaker.avTransport.GetMediaInfo([("InstanceID", 0)])
    return info.get("CurrentURI") or ""


def clear_zgs_cache(speakers: list[SoCo]) -> None:
    """Clear SoCo's `ZoneGroupState` cache, once per household, for every
    speaker in `speakers`. Never discovers. A speaker with no usable
    `household_id` is skipped."""
    with topology_lock:
        seen: set[str] = set()
        for s in speakers:
            try:
                household = s.household_id
            except Exception:
                continue
            if household in seen:
                continue
            seen.add(household)
            try:
                s.zone_group_state.clear_cache()
            except Exception:
                continue


def command_following(speaker: SoCo, action: Callable[[SoCo], object]) -> SoCo:
    """Run a transport command on `speaker`'s CURRENT coordinator and return
    that coordinator. The caller holds the control lock.

    On `SoCoSlaveException`, re-reads the coordinator from `speaker`'s own,
    freshly polled view and retries once. That covers both a stale view and a
    speaker that really moved to another coordinator. It never discovers.
    A second failure raises `GroupingError`.
    """
    coord = coordinator_of(speaker)
    try:
        action(coord)
        return coord
    except SoCoSlaveException:
        with topology_lock:
            clear_zgs_cache([speaker])
            coord = coordinator_of(speaker)
        try:
            action(coord)
        except SoCoSlaveException as e:
            raise GroupingError(
                f"the coordinator of {speaker.player_name!r} still raised a "
                f"coordinator-only error after a topology-view resync: {e}"
            ) from e
        return coord
