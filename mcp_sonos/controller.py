"""SonosController — all business logic, MCP-agnostic.

The FastMCP tool layer is a thin wrapper that validates inputs and
calls these methods. Keeping things here means we can unit-test the
behavior without the MCP transport.
"""

from __future__ import annotations

import logging
import os
import tempfile
import threading
import time
import urllib.error
import urllib.request
import wave
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.client import RemoteDisconnected
from pathlib import Path
from typing import Callable, TypeVar
from urllib.parse import unquote

from soco import SoCo
from soco import config as soco_config

from . import _health, _speech, _voices
from . import speakers as sp
from . import targeting
from ._activity import (
    ALL_CLAIMS,
    ANNOUNCEMENT,
    HALT,
    HALTED,
    MUSIC,
    MUSIC_REQUEST,
    PAUSED,
    PLAYING,
    REGROUPED,
    TAKEN,
    URL_REQUEST,
    Activity,
    ActivityRegistry,
)
from ._coordination import (
    ControlLock,
    GroupingError,
    clear_zgs_cache,
    command_following,
    coordinator_of as _coordinator_of,
    current_uri,
    play_at,
    play_queue_at,
    group_member_uids_of as _group_member_uids_of,
    group_members_of as _group_members_of,
    topology_lock,
)
from ._reach import SpeakerUnreachable, names_speaker, unreachable
from ._extract import extract_audio_urls
from ._urls import validate_http_url
from ._line import AnnouncementLine, Ticket
from ._startup import StartupError
from ._store import Store
from .audio_host import AudioHost
from .library import MusicLibrary, parse_roots
from .playlists import PlaylistManager, clock_seconds, saves
from ._resume import Placeholder
from .tts import synthesize


# Confirmation-poll cap for target-group formation (see `_confirm_final_membership`).
# Kept small and separate from TTS_TIMEOUT_SECONDS/PLAY_URL_RESUME_TIMEOUT_SECONDS —
# grouping settles in well under a second on real hardware (measured 2026-09-29:
# 0.16-0.32s), so 5s is a generous cap, not a tuning knob.
GROUP_CONFIRM_TIMEOUT_SECONDS = 5.0
GROUP_CONFIRM_POLL_INTERVAL_SECONDS = 0.1
# Before the one retry of a refused join.
JOIN_RETRY_SECONDS = 0.5

# Cap for `_sync_view(..., expect_coordinator=True)`'s resync-and-retry poll
# (coordinator-view hardening). Topology views are per-speaker and
# eventually consistent — see the CLAUDE.md grouping invariant. On hardware
# a genuine view-lag clears within SoCo's own 5s ZGS cache window, so 3s is
# a generous-but-bounded cap, not a tuning knob.
SYNC_VIEW_TIMEOUT_SECONDS = 3.0
SYNC_VIEW_POLL_INTERVAL_SECONDS = 0.1

_T = TypeVar("_T")

log = logging.getLogger(__name__)

# SoCo's default is 20s. An unplugged speaker adds one timeout to every call
# to it, and calls that change what speakers do wait for each other.
# `requests` takes (connect, answer). Connecting is quick on a LAN, and a new
# connection works at once after a short network blip, so give up early.
SOCO_CONNECT_TIMEOUT_SECONDS = 3
SOCO_REQUEST_TIMEOUT_SECONDS = 10
soco_config.REQUEST_TIMEOUT = (
    SOCO_CONNECT_TIMEOUT_SECONDS,
    SOCO_REQUEST_TIMEOUT_SECONDS,
)


# How long the end of a speech is awaited when its length cannot be read from
# the file (otherwise: its length plus SPEECH_GRACE_SECONDS).
TTS_TIMEOUT_SECONDS = 30

# Maximum time play_url() will block waiting for a clip to finish before
# giving up and (best-effort) resuming the queue.  Generous default covers
# most long-form content; live streams that never stop simply won't auto-
# resume after this cap (best-effort, swallowed).  Override via env var.
PLAY_URL_RESUME_TIMEOUT_SECONDS = int(
    os.environ.get("PLAY_URL_RESUME_TIMEOUT_SECONDS", "3600")
)

# Sonos has no documented UPnP/SoCo reboot action. The firmware exposes an
# undocumented HTTP endpoint on the device control port (1400); hitting it
# triggers a reboot. The device tears down the connection as it goes down, so
# a dropped/reset/timed-out request is the EXPECTED success signal — only a
# clean refusal (nothing listening) or a DNS failure means the command never
# landed. Behaviour is firmware-dependent and not exercised by the unit suite;
# validate against hardware via a smoke test.
SONOS_CONTROL_PORT = 1400
REBOOT_TIMEOUT_SECONDS = 5


def _reboot_via_http(ip: str, timeout: float = REBOOT_TIMEOUT_SECONDS) -> None:
    """Issue the reboot request to a speaker's control port.

    Returns normally if the reboot command was (best-effort) delivered —
    including when the device drops the connection mid-flight. Raises
    RuntimeError only when we can tell the command did not land.
    """
    url = f"http://{ip}:{SONOS_CONTROL_PORT}/reboot"
    try:
        with urllib.request.urlopen(url, timeout=timeout):  # noqa: S310 (LAN device, fixed scheme)
            return
    except (RemoteDisconnected, ConnectionResetError, TimeoutError):
        # Device went down before/while answering — that's the reboot.
        return
    except urllib.error.HTTPError:
        # Reached the device and it answered (some firmware 3xx/4xx the page
        # but still reboots). Treat as delivered.
        return
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, (RemoteDisconnected, ConnectionResetError, TimeoutError)):
            return
        raise RuntimeError(f"could not reach {url}: {reason}") from exc


def _track_state(speaker: SoCo) -> dict:
    """Return a JSON-safe snapshot of a speaker's playback state."""
    info = speaker.get_current_transport_info()
    track = speaker.get_current_track_info()
    return {
        "state": info.get("current_transport_state"),
        "title": track.get("title"),
        "artist": track.get("artist"),
        "album": track.get("album"),
        "position": track.get("position"),
        "duration": track.get("duration"),
        "uri": track.get("uri"),
    }


@dataclass
class TargetGroup:
    """Result of executing a `targeting.TargetPlan`."""

    coordinator: str
    members: list[str]
    stopped: list[str]
    detached: bool


@dataclass
class _Targets:
    """A target set resolved BEFORE the control lock is taken."""

    speakers: list[SoCo]  # deduped by UID, in request order
    names: list[str]
    household: list[SoCo]  # the speaker list to plan against


@dataclass
class _TargetPlanContext:
    """Everything `_execute_plan` needs, produced by `_plan_targets`.

    Read-only from the caller's perspective (nothing here has been mutated
    on the household yet) — `_execute_plan` is the only place that issues
    stop/unjoin/join calls.
    """

    plan: targeting.TargetPlan
    speakers_by_uid: dict[str, SoCo]
    target_names: list[str]
    c0: SoCo
    detach: bool


# `play_url` confirms the speaker plays: 30 reads, 0.2 s apart (6 s). Ten
# STOPPED reads (2 s) without ever playing, or two with an error status, mean
# it did not.
CLIP_CONFIRM_READS = 30
CLIP_CONFIRM_INTERVAL_SECONDS = 0.2
CLIP_STOPPED_READS = 10
CLIP_ERROR_READS = 2
SHORT_CLIP_SECONDS = 3
# The clip watcher's pace, and how many quiet reads end a clip that was never
# seen playing.
CLIP_POLL_SECONDS = 0.25
CLIP_NEVER_PLAYED_READS = 8

# `say` returns after this long at the latest; the speech goes on.
SAY_WAIT_SECONDS = 60.0
# The end of a speech clip is awaited for its own length plus this.
SPEECH_GRACE_SECONDS = 10.0
_AUDIBLE = ("PLAYING", "TRANSITIONING")


class _Replaced(Exception):
    """A newer `stop`, `pause` or music request has taken these speakers."""


class _Held(Exception):
    """An announcement took the speakers while this was starting; it starts
    the music when it gives them back."""


@dataclass
class _Underneath:
    """Music an announcement holds, and what it takes to put it back."""

    activity: Activity
    action: str | None = None  # "worker", "clip", "queue", "stream" or None
    uri: str = ""  # the URI the speaker was on for it
    args: tuple = ()
    hold: object = None  # the token it is held by
    spoken: set = field(default_factory=set)  # speech URIs played over it


@dataclass
class _Speech:
    """One `say` call, on its way through the line."""

    text: str
    url: str
    seconds: float
    volume: int | None
    detach: bool
    targets: _Targets | None  # None: ["all"]
    speakers: list  # everyone, for ["all"]
    ticket: Ticket
    result: dict
    done: threading.Event
    error: BaseException | None = None
    # uid -> (speaker, its volume before any speech, the announced volume)
    before: dict = field(default_factory=dict)
    # The music to give back: held by this announcement or handed to it.
    under: list = field(default_factory=list)


def _speech_seconds(path: Path) -> float:
    try:
        with wave.open(str(path)) as wav:
            return wav.getnframes() / wav.getframerate()
    except (OSError, wave.Error, EOFError):
        return float(TTS_TIMEOUT_SECONDS)


@dataclass
class _Request:
    """One starter's place in the order of arrival.

    `check()` runs under the control lock before each command: it raises
    `_Replaced` once a newer claim of one of `kinds` touches `uids`, or the
    activity has ended.
    """

    activities: ActivityRegistry
    seq: int
    uids: set
    kinds: tuple = ALL_CLAIMS
    activity: Activity | None = None
    interruptions: int = 0

    def check(self) -> None:
        if (
            self.activity and (self.activity.ended or self.activity.paused_underneath)
        ) or self.activities.superseded(self.uids, self.seq, self.kinds):
            raise _Replaced
        if self.activity and self.activity.interruptions > self.interruptions:
            raise _Held

    def start(self, kind: str, c0: SoCo, members, **kwargs) -> Activity:
        """Register the activity, before the first command."""
        self.uids |= {c0.uid, *members}
        self.check()
        old = self.activities.on(c0.uid)
        if old and old.recovering:
            c0.get_current_transport_info()  # fails here, leaving it to come back
        self.activity = self.activities.start(
            kind, c0.uid, members, self.seq, speaker=c0, **kwargs
        )
        return self.activity

def _speaker_dict(speaker: SoCo) -> dict:
    """Per-speaker UPnP reads (volume, mute, coordinator) for `list_speakers`.

    Deliberately guarded: `speaker.ip_address` is a plain attribute set at
    construction (no network call, see `soco.SoCo.__init__`), but
    `player_name`, `volume`, `mute`, and `_coordinator_of` all do — or can
    trigger — UPnP round-trips, and one speaker going unreachable mid-list
    (dropped off LAN, transient `ConnectionError`/`OSError`) must not sink
    every other speaker's entry. On any such failure this returns a
    degraded dict (`name`, `ip`, `error`) instead of raising. `name` is
    tried too since it's typically already warm from discovery (cached
    `zone_group_state`), but falls back to the IP if even that raises.
    """
    try:
        coord = _coordinator_of(speaker)
        return {
            "name": speaker.player_name,
            "ip": speaker.ip_address,
            "uid": speaker.uid,
            "is_coordinator": coord.uid == speaker.uid,
            "coordinator_name": coord.player_name,
            "volume": speaker.volume,
            "muted": speaker.mute,
        }
    except Exception as e:
        try:
            name = speaker.player_name
        except Exception:
            name = speaker.ip_address
        return {
            "name": name,
            "ip": speaker.ip_address,
            "error": str(e),
        }


class SonosController:
    """Stateful controller: speakers cache + music library + audio host."""

    def __init__(self, cache_dir: Path | None = None, audio_port: int | None = None):
        # The speech folder.
        speech_dir = os.environ.get("SPEECH_DIR", "").strip()
        if cache_dir or not speech_dir:
            self.cache_dir = Path(cache_dir or tempfile.gettempdir()) / "mcp-sonos-audio"
        else:
            self.cache_dir = Path(speech_dir).expanduser()
        state_dir = os.environ.get("MCP_STATE_DIR", "").strip()
        state = Path(state_dir).expanduser() if state_dir else None
        # The audio host serves the speech folder to the whole LAN.
        if state and state.resolve().is_relative_to(self.cache_dir.resolve()):
            raise StartupError(
                "MCP_STATE_DIR must not be the speech folder (SPEECH_DIR) or inside it: "
                "the audio host would serve the saved state"
            )
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.speech_limit_mb = _speech.limit_mb(os.environ)
        self._favorite_voices, self._unknown_favorites = _voices.parse_favorites(
            os.environ.get("FAVORITE_VOICES", "")
        )
        self._host_ip = sp.lan_host_ip()
        # Folder settings are parsed now and checked when used. No scan starts
        # here: `server.main()` calls `library.start()`.
        self.library = MusicLibrary(parse_roots(os.environ))
        self.store = Store(state)
        self.audio = AudioHost(
            self.cache_dir,
            host_ip=self._host_ip,
            port=audio_port,
            contains=self.library.contains,
            secret=self.store.secret(),
        )
        self._speakers: list[SoCo] = []
        self._speakers_ts: float = 0.0
        # See CLAUDE.md "Locks". The discovery lock admits one discovery at a
        # time; the freshness lock guards the generation that invalidation
        # raises. Neither is taken while the control lock is held.
        self._discovery_lock = threading.Lock()
        self._freshness_lock = threading.Lock()
        self._generation = 0
        self._control = ControlLock()
        # What is playing, and which request came last (`_activity.py`).
        self.activities = ActivityRegistry()
        # Name (casefolded) -> speaker, as last resolved.
        self._known: dict[str, SoCo] = {}
        self._clip_watchers: list[threading.Thread] = []
        self._line = AnnouncementLine()
        self._announcements: list[threading.Thread] = []
        self.playlists = PlaylistManager(
            resolve_coordinator=self._resolve_coordinator,
            host_ip=self._host_ip,
            audio_port=self.audio.port,
            control_lock=self._control,
            activities=self.activities,
            sleep=lambda seconds: self._sleep(seconds),
            synthesize_voice=self._synthesize_voice_url,
            resolve_voice=_voices.resolve,
            library=self.library,
            register_file=self.audio.register,
            audio=self.audio,
            store=self.store,
            ensure_speech=self._ensure_speech,
            speech_limit_mb=self.speech_limit_mb,
            find_speaker=self._find_speaker,
        )
        # Saved songs are registered before the port opens: a speaker may ask
        # for one the moment it does.
        self.playlists.restore()
        for uid, name in self.playlists.restore_playing():
            self._known[name.casefold()] = Placeholder(uid, name)
        self.audio.start()
        # Injectable sleep for topology-settle waits; defaults to the real
        # time.sleep so production behavior is unchanged.  Tests patch this to
        # a no-op so the 1.0s settle doesn't dominate the suite wall-clock.
        self._sleep = time.sleep

    def resume_playback(self) -> None:
        """Start on what was playing when the service went away. For
        `server.main()` only: nothing else built on a controller sends to
        speakers on its own."""
        self.playlists.resume_playback()
        self.playlists.restore_noted_volumes()

    def wait_saved(self) -> None:
        self.playlists.wait_saved()

    def respond(self, result: dict) -> dict:
        return self.playlists.respond(result)

    def _find_speaker(self, uid: str) -> SoCo | None:
        return next((s for s in self._speakers_fresh() if s.uid == uid), None)

    def _synthesize_voice_url(self, text: str, voice: str | None) -> str:
        """Playlist voice-item synthesizer: same pipeline `say` uses
        (speech engine -> TTS cache -> audio host URL). `synthesize` is looked up as
        a module global at call time so tests can patch it."""
        return self.audio.url_for(self._synthesize(text, voice=voice).name)

    def _ensure_speech(self, name: str, text: str, voice: str | None) -> None:
        """Make saved speech again, in its own voice, if its file is gone."""
        self._synthesize(text, name=name, voice=voice)

    def _synthesize(self, text: str, **options) -> Path:
        """`tts.synthesize` into the speech folder, then keep it within bounds."""
        path = synthesize(text, self.cache_dir, **options)
        self.prune_speech()
        return path

    def prune_speech(self) -> None:
        _speech.prune(self.cache_dir, self.speech_limit_mb << 20, self.playlists.speech_names)

    def clean_speech_at_startup(self) -> None:
        """For the server only: scripts share the folder and must not delete
        what it is writing."""
        _speech.remove_parts(self.cache_dir)
        # A playlist that did not load may still name files.
        if self.store.intact:
            self.prune_speech()

    # ---- health -------------------------------------------------------------

    async def health(self) -> str | None:
        """Why the service is broken, or None. Speakers are not asked."""
        since = self._control.held_since
        if since is not None and time.monotonic() - since > _health.HOLD_LIMIT_SECONDS:
            return "a speaker command has been stuck for over 10 minutes"
        if not await _health.audio_answers(self.audio.port):
            return "the audio host does not answer"
        return None

    # ---- voices -------------------------------------------------------------

    def list_voices(
        self,
        query: str | None = None,
        gender: str | None = None,
        language: str | None = None,
        engine: str | None = None,
        favorites_only: bool = False,
        *,
        limit: int = 30,
        offset: int = 0,
    ) -> dict:
        """A page of the voice catalog, favorites (`FAVORITE_VOICES`) first."""
        return _voices.search(
            self._favorite_voices,
            self._unknown_favorites,
            query=query,
            gender=gender,
            language=language,
            engine=engine,
            favorites_only=favorites_only,
            limit=limit,
            offset=offset,
        )

    # ---- music library ------------------------------------------------------

    def library_folders(self, refresh: bool = False, *, limit: int = 50, offset: int = 0) -> dict:
        """Music folders, song counts, scan state, and unreadable files."""
        return self.library.folders(refresh, limit=limit, offset=offset)

    def library_albums(
        self,
        query: str | None = None,
        artist: str | None = None,
        genre: str | None = None,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> dict:
        return self.library.albums(query, artist, genre, limit=limit, offset=offset)

    def library_songs(
        self,
        query: str | None = None,
        album_id: str | None = None,
        artist: str | None = None,
        genre: str | None = None,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> dict:
        return self.library.songs(query, album_id, artist, genre, limit=limit, offset=offset)

    # ---- discovery / lookup -------------------------------------------------

    def _speakers_fresh(self, max_age: float = 30.0) -> list[SoCo]:
        """The speaker list, discovering when it is missing, older than
        `max_age`, or invalidated. Never call this holding the control lock.

        One discovery runs at a time. While one runs because the list merely
        expired, other callers get the previous list; after an invalidation
        they wait for the new one.
        """
        speakers = self._speakers
        if self._is_fresh(max_age):
            return speakers
        plain_expiry = bool(speakers) and self._speakers_ts != 0.0
        if not self._discovery_lock.acquire(blocking=not plain_expiry):
            return speakers
        try:
            if self._is_fresh(max_age):
                return self._speakers
            with self._freshness_lock:
                generation = self._generation
            found = sp.discover_speakers()
            with self._freshness_lock:
                self._speakers = found
                # A list invalidated while it was being discovered is kept,
                # but not marked fresh.
                current = generation == self._generation
                self._speakers_ts = time.monotonic() if current else 0.0
            return found
        finally:
            self._discovery_lock.release()

    def _is_fresh(self, max_age: float) -> bool:
        ts = self._speakers_ts
        return bool(self._speakers) and ts != 0.0 and time.monotonic() - ts <= max_age

    def _invalidate_speakers(self) -> None:
        """Force the next speaker access to bypass both cache layers.

        Invalidates our own 30s TTL (`_speakers_ts`, and the generation, so a
        discovery already running cannot mark its list fresh) AND clears
        SoCo's own per-household `ZoneGroupState` cache
        (`POLLING_CACHE_TIMEOUT` = 5s) — otherwise a re-discovery that lands
        within 5s of the last poll would return the same stale topology even
        though our app cache was reset.

        This method never discovers anything itself — it only clears
        state so the *next* `_speakers_fresh()` / `refresh()` call is
        forced to.

        Used by every forced-refresh path: `refresh()`, the `_resolve()`
        name-miss retry and `reboot()`. Any new forced-refresh path must
        route through this too, or it will intermittently see stale topology.
        """
        with self._freshness_lock:
            self._generation += 1
            self._speakers_ts = 0.0
        self._clear_socos_zgs_cache(self._speakers)

    @staticmethod
    def _clear_socos_zgs_cache(speakers: list[SoCo]) -> None:
        """Clear SoCo's per-household `ZoneGroupState` cache WITHOUT touching
        our own 30s discovery TTL — the target-group planner needs a
        guaranteed-fresh topology read on every call, not a re-discovery.
        To keep another thread from refilling the cache before the read that
        follows, hold `topology_lock` around both."""
        clear_zgs_cache(speakers)

    def _sync_view(
        self,
        speaker: SoCo,
        *,
        expect_coordinator: bool = False,
        read: Callable[[SoCo], _T] | None = None,
    ) -> _T | None:
        """Force the next topology read touching `speaker` to come from
        `speaker`'s OWN `ZoneGroupState` view — not a cached view SoCo last
        polled through some other (possibly lagging) speaker — and return
        `read(speaker)`, taken before anything else can change that view.

        Topology views are per-speaker and eventually consistent; SoCo
        caches whichever speaker it last polled, per household, for 5s
        (see the CLAUDE.md grouping invariants). Reading
        `speaker.is_coordinator` after clearing the cache is what forces
        the fresh poll: it calls `zone_group_state.poll(speaker)`, i.e. a
        `GetZoneGroupState` request made TO `speaker` itself — see
        `soco/core.py:is_coordinator` and `soco/zonegroupstate.py:poll`.

        With `expect_coordinator=True`, re-polls (via `self._sleep`, never
        a raw `time.sleep`, so tests can no-op it) every
        `SYNC_VIEW_POLL_INTERVAL_SECONDS` up to `SYNC_VIEW_TIMEOUT_SECONDS`
        until `speaker.is_coordinator` reports True. Raises `GroupingError`,
        naming the view lag, if it never does within the cap. The topology
        lock is not held while sleeping.
        """
        deadline = None
        while True:
            with topology_lock:
                self._clear_socos_zgs_cache([speaker])
                if speaker.is_coordinator or not expect_coordinator:
                    return read(speaker) if read else None
            if deadline is None:
                deadline = time.monotonic() + SYNC_VIEW_TIMEOUT_SECONDS
            elif time.monotonic() >= deadline:
                break
            self._sleep(SYNC_VIEW_POLL_INTERVAL_SECONDS)
        raise GroupingError(
            f"{speaker.player_name!r}'s own topology view never reported "
            f"it as coordinator within {SYNC_VIEW_TIMEOUT_SECONDS}s "
            "(topology view lag)."
        )

    def _on_coordinator(self, c0: SoCo, action: Callable[[SoCo], _T]) -> _T:
        """Run a coordinator-only `action(c0)` on a FIXED coordinator,
        recovering once from a stale topology view. The caller holds the
        control lock. To follow a named speaker's current coordinator, use
        `command_following` instead.

        On `SoCoSlaveException`, forces a resync from `c0`'s own view
        (`_sync_view(c0, expect_coordinator=True)` — which itself raises
        `GroupingError` if `c0`'s view never catches up within the cap),
        then retries `action(c0)` exactly once. If the retry ALSO raises
        `SoCoSlaveException`, wraps it as `GroupingError` rather than
        letting the raw SoCo exception escape — callers (e.g. `play_stream`)
        rely on `GroupingError` being the one exception type a coordinator-
        view failure surfaces as.

        Use for any coordinator-only call on a planned coordinator, whose
        topology read may have gone through a different, lagging, speaker.
        """
        from soco.exceptions import SoCoSlaveException

        try:
            return action(c0)
        except SoCoSlaveException:
            self._sync_view(c0, expect_coordinator=True)
            try:
                return action(c0)
            except SoCoSlaveException as e2:
                raise GroupingError(
                    f"{c0.player_name!r} still raised a coordinator-only "
                    f"error after a topology-view resync: {e2}"
                ) from e2

    def refresh(self) -> list[dict]:
        """Force a fresh discovery, bypassing both cache layers.

        Invalidates the cached list and SoCo's topology cache, then
        re-discovers (seeds -> bounded-scan -> SSDP), waiting for any
        discovery already running. Use this after adding, renaming, or
        rebooting a speaker if you don't want to wait out the 30s TTL.
        """
        self._invalidate_speakers()
        return [_speaker_dict(s) for s in self._speakers_fresh()]

    def list_speakers(self) -> list[dict]:
        return [_speaker_dict(s) for s in self._speakers_fresh()]

    def _resolve(self, name: str) -> SoCo:
        """The speaker called `name`. One that discovery no longer finds is
        still found by the name it had, while it has live music."""
        key = name.strip().casefold()
        try:
            found = self._known[key] = self._discover(name)
        except (sp.SpeakerNotFound, sp.NoSpeakersFound):
            found = self._known.get(key)
            if found is None:
                raise
            if not self.activities.containing(found.uid):
                try:
                    found.player_name
                except Exception as e:
                    if unreachable(e):
                        raise SpeakerUnreachable(name, e) from e
                raise
        return found

    def _discover(self, name: str) -> SoCo:
        try:
            return sp.resolve_name(self._speakers_fresh(), name)
        except sp.SpeakerNotFound:
            # The cached list may be stale (speaker just added, renamed, or
            # rebooted). Force exactly one fresh discovery — bypassing
            # SoCo's own topology cache too — and retry once before giving
            # up. A NoSpeakersFound raised during this re-discovery
            # propagates as-is (not wrapped as SpeakerNotFound).
            self._invalidate_speakers()
            return sp.resolve_name(self._speakers_fresh(), name)

    def _resolve_coordinator(self, name: str) -> tuple[SoCo, SoCo]:
        """Return (named_speaker, its_coordinator).

        Transport commands (play_uri, pause, etc.) must run on the
        coordinator. Falls back to the speaker itself when SoCo
        reports `coordinator=None` (transient post-dissolve state).
        """
        s = self._resolve(name)
        return s, _coordinator_of(s)

    # ---- target-group planning / execution -----------------------------------
    #
    # The pure planning logic lives in `targeting.py` (`plan_target_group`);
    # everything here is the I/O half — name resolution, topology snapshot,
    # and issuing/confirming the mutations. See flight 2's design decisions
    # ("Detach algorithm", "Coordinator choice", "Plan / execute split
    # around queue resume", "Topology confirmation", "Partial failure").

    def _snapshot_topology(
        self, speakers_now: list[SoCo]
    ) -> tuple[list[targeting.GroupInfo], dict[str, SoCo]]:
        """Build a `targeting.GroupInfo` list plus a uid->SoCo map from the
        CURRENT live topology. Always goes through `_coordinator_of` /
        `_group_member_uids_of`, per the CLAUDE.md invariant.

        SoCo's ZGS cache is cleared first: a regroup made moments ago (Sonos
        app, another call) must never feed the planner stale topology.
        Transport states are read after the topology lock is released.
        """
        members: dict[str, tuple[str, ...]] = {}
        speakers_by_uid: dict[str, SoCo] = {}
        with topology_lock:
            self._clear_socos_zgs_cache(speakers_now)
            for s in speakers_now:
                speakers_by_uid[s.uid] = s
                coord = _coordinator_of(s)
                speakers_by_uid.setdefault(coord.uid, coord)
                if coord.uid not in members:
                    members[coord.uid] = tuple(_group_member_uids_of(coord))
        groups = []
        for uid, member_uids in members.items():
            try:
                state = speakers_by_uid[uid].get_current_transport_info().get(
                    "current_transport_state"
                )
            except Exception:
                state = None
            groups.append(targeting.GroupInfo(uid, member_uids, state))
        return groups, speakers_by_uid

    def _resolve_targets(self, names: list[str]) -> _Targets:
        """Validate and resolve a target list. May discover, so call it
        BEFORE taking the control lock.

        Raises `ValueError` for an empty or "all"-containing `names` list
        (only `say()` special-cases the `["all"]` sentinel, before ever
        calling this), `SpeakerNotFound` for an unresolvable name (no side
        effects), and lets `NoSpeakersFound` propagate unwrapped.
        """
        if not names:
            raise ValueError("at least one speaker is required")
        if any(n.strip().casefold() == "all" for n in names):
            raise ValueError(
                "'all' is only supported by say(); pass explicit speaker "
                "names to this tool, or call list_speakers to enumerate them."
            )

        resolved: list[SoCo] = []
        seen_uids: set[str] = set()
        for n in names:
            s = self._resolve(n)
            if s.uid not in seen_uids:
                seen_uids.add(s.uid)
                resolved.append(s)
        return _Targets(
            speakers=resolved,
            names=[s.player_name for s in resolved],
            household=self._speakers_fresh(),
        )

    def _plan_targets(self, targets: _Targets, *, detach: bool) -> _TargetPlanContext:
        """Snapshot the live topology and plan a target group. Read-only — no
        stop/unjoin/join is issued here. The caller holds the control lock
        from here through `_execute_plan`."""
        topology, speakers_by_uid = self._snapshot_topology(targets.household)
        for s in targets.speakers:
            speakers_by_uid.setdefault(s.uid, s)

        target_uids = [s.uid for s in targets.speakers]
        plan = targeting.plan_target_group(topology, target_uids, detach=detach)
        c0 = speakers_by_uid[plan.coordinator_uid]
        return _TargetPlanContext(
            plan=plan,
            speakers_by_uid=speakers_by_uid,
            target_names=targets.names,
            c0=c0,
            detach=detach,
        )

    def _execute_plan(
        self, ctx: _TargetPlanContext, request: _Request | None = None
    ) -> TargetGroup:
        """Issue `ctx.plan`'s stops, then unjoins, then joins, then confirm.
        The caller holds the control lock.

        `request.check()` runs before each command (raising `_Replaced`), and
        what the plan stops as a bystander is no longer playing anything.

        Raises `GroupingError` on a mid-execution exception or a
        confirmation timeout. No rollback (see `GroupingError`'s docstring).
        """
        from soco.exceptions import SoCoSlaveException

        plan = ctx.plan
        by_uid = ctx.speakers_by_uid
        check = request.check if request else (lambda: None)
        try:
            check()
            # An announcement decides for itself what to hold and what ends.
            if request and request.activity.layer == MUSIC:
                self.activities.cancel(
                    {*plan.stop, *plan.bystanders}, request.seq, reason=TAKEN
                )
            for uid in plan.stop:
                coord = by_uid[uid]
                # Force this stop's coordinator-only call to see a FRESH
                # view of ITSELF first — a stale cached view (last polled
                # through some other speaker) is exactly the class of bug
                # a hardware run hit (see CLAUDE.md's per-speaker
                # view-lag grouping invariant). If it still raises after
                # that, resync-and-retry once before letting it become a
                # GroupingError via the `except Exception` below.
                self._sync_view(coord)
                check()
                try:
                    coord.stop()
                except SoCoSlaveException:
                    self._sync_view(coord, expect_coordinator=True)
                    coord.stop()
            for uid in plan.unjoin:
                check()
                by_uid[uid].unjoin()
            c0 = by_uid[plan.coordinator_uid]
            for uid in plan.join:
                check()
                self._join(by_uid[uid], c0, check)
        except _Replaced:
            raise
        except Exception as e:
            raise self._grouping_error("mutation", ctx, str(e)) from e

        if not plan.fast_path:
            self._confirm_final_membership(ctx)
        self._confirm_bystanders_stopped(ctx)

        c0 = by_uid[plan.coordinator_uid]
        # The LAST poll before building the response — and before any
        # further coordinator-only call the caller makes on c0 — MUST come
        # from c0's own view. `_confirm_bystanders_stopped`'s last read goes
        # THROUGH each bystander, which can leave SoCo's shared 5s cache
        # holding a lagging bystander's stale view of c0 (seen on
        # hardware). Re-sync from c0 itself, unconditionally — even on
        # the fast path with no mutations and no bystanders, the cache may
        # still hold another speaker's view from `_plan_targets`' snapshot
        # — and read `group_members` from it.
        members = self._sync_view(c0, expect_coordinator=True, read=_group_members_of)
        stopped_names = [
            by_uid[uid].player_name for uid in plan.bystanders if uid in by_uid
        ]
        return TargetGroup(
            coordinator=c0.player_name,
            members=members,
            stopped=stopped_names,
            detached=ctx.detach,
        )

    def _join(self, speaker: SoCo, c0: SoCo, check: Callable[[], None]) -> None:
        """Join, retrying once: a speaker that has only just left a group can
        refuse (UPnP 1001). The caller holds the control lock."""
        from soco.exceptions import SoCoException

        try:
            speaker.join(c0)
        except SoCoException as e:
            log.warning("join refused, retrying: %s", e)
            self._sleep(JOIN_RETRY_SECONDS)
            self._sync_view(speaker, expect_coordinator=True)
            check()
            speaker.join(c0)

    def _form_party(
        self, coord: SoCo, speakers: list[SoCo], check: Callable[[], None] = lambda: None
    ) -> None:
        """Group `speakers`, already dissolved, under `coord`: wait until each
        is alone in its own view, join them, and confirm the membership."""

        def alone(s: SoCo) -> bool:
            return _coordinator_of(s).uid == s.uid and set(
                _group_member_uids_of(s)
            ) == {s.uid}

        waiting = list(speakers)

        def all_alone() -> bool:
            waiting[:] = [s for s in waiting if not self._sync_view(s, read=alone)]
            return not waiting

        self._await(all_alone, check, lambda: (
            "still grouped: " + ", ".join(sorted(s.player_name for s in waiting))
        ))
        for s in speakers:
            if s.uid != coord.uid:
                check()
                self._join(s, coord, check)
        expected = {s.uid for s in speakers}
        self._await(
            lambda: self._sync_view(
                coord, read=lambda c: expected <= set(_group_member_uids_of(c))
            ),
            check,
            lambda: f"{coord.player_name!r} never reported every speaker in its group",
        )

    def _await(
        self,
        ready: Callable[[], bool],
        check: Callable[[], None],
        problem: Callable[[], str],
    ) -> None:
        deadline = time.monotonic() + GROUP_CONFIRM_TIMEOUT_SECONDS
        while True:
            check()
            if ready():
                return
            if time.monotonic() >= deadline:
                raise GroupingError(f"grouping every speaker timed out: {problem()}")
            self._sleep(GROUP_CONFIRM_POLL_INTERVAL_SECONDS)

    def _confirm_final_membership(self, ctx: _TargetPlanContext) -> None:
        """Poll (never sleep-and-hope) until `ctx.c0`'s group equals
        `plan.final_members` — the flight's "planned membership", which for
        a `detach=False` merge is a superset of the target set. Clears
        SoCo's ZGS cache before every read (its own 5s cache would
        otherwise mask a just-issued join/unjoin)."""
        plan = ctx.plan
        c0 = ctx.speakers_by_uid[plan.coordinator_uid]
        expected = set(plan.final_members)
        deadline = time.monotonic() + GROUP_CONFIRM_TIMEOUT_SECONDS
        while True:
            with topology_lock:
                self._clear_socos_zgs_cache(self._speakers)
                current = set(_group_member_uids_of(c0))
            if current == expected:
                return
            if time.monotonic() >= deadline:
                raise self._grouping_error(
                    "confirmation",
                    ctx,
                    f"timed out waiting for group membership {sorted(expected)}; "
                    f"last observed {sorted(current)}",
                )
            self._sleep(GROUP_CONFIRM_POLL_INTERVAL_SECONDS)

    def _confirm_bystanders_stopped(self, ctx: _TargetPlanContext) -> None:
        """Cheap insurance against a delegate handoff resuming playback: read
        each bystander's CURRENT coordinator transport state once
        (cache-cleared) and raise if any is PLAYING."""
        plan = ctx.plan
        if not plan.bystanders:
            return
        with topology_lock:
            self._clear_socos_zgs_cache(self._speakers)
            followed = [
                (s, _coordinator_of(s))
                for s in (ctx.speakers_by_uid.get(uid) for uid in plan.bystanders)
                if s is not None
            ]
        for s, coord in followed:
            try:
                state = coord.get_current_transport_info().get("current_transport_state")
            except Exception:
                state = None
            if state == "PLAYING":
                raise self._grouping_error(
                    "bystander-confirmation",
                    ctx,
                    f"bystander {s.player_name!r}'s coordinator "
                    f"{coord.player_name!r} is still PLAYING",
                )

    def _grouping_error(self, step: str, ctx: _TargetPlanContext, detail: str) -> GroupingError:
        # Deliberately NO `_sync_view(c0, expect_coordinator=True)` here,
        # unlike the success path in `_execute_plan`: a `GroupingError`
        # always aborts the caller (raised straight through `play_url` /
        # `play_stream` / `playlist_play`; `_execute_plan`'s own callers
        # never issue another coordinator-only call on this ctx afterwards),
        # so there is no subsequent call a stale view could break. The
        # clear-cache-then-read below is diagnostic only, best-effort, and
        # reads whatever view happens to be cached after clearing it once —
        # it does not attempt to resolve per-speaker view lag.
        self._clear_socos_zgs_cache(self._speakers)
        involved_uids = (
            list(ctx.plan.stop)
            + list(ctx.plan.unjoin)
            + list(ctx.plan.join)
            + list(ctx.plan.bystanders)
            + [ctx.plan.coordinator_uid]
        )
        seen: set[str] = set()
        observed: list[dict] = []
        for uid in involved_uids:
            if uid in seen:
                continue
            seen.add(uid)
            s = ctx.speakers_by_uid.get(uid)
            if s is None:
                continue
            try:
                coord = _coordinator_of(s)
                observed.append(
                    {
                        "speaker": s.player_name,
                        "coordinator": coord.player_name,
                        "group_members": _group_members_of(coord),
                    }
                )
            except Exception:
                continue
        return GroupingError(
            f"target-group {step} failed for targets {ctx.target_names}: {detail}. "
            f"Observed topology: {observed}"
        )

    # ---- queries ------------------------------------------------------------

    def _followers_first(self, speakers: list[SoCo]) -> list[SoCo]:
        """The order to detach speakers in. A playing coordinator that leaves
        its group takes nothing with it, so its followers go first. A speaker
        that cannot be read goes last, for its `unjoin` to report."""

        def _coordinates(s: SoCo) -> bool:
            try:
                return _coordinator_of(s).uid == s.uid
            except Exception:
                return True

        with topology_lock:
            self._clear_socos_zgs_cache(speakers)
            return sorted(speakers, key=_coordinates)

    @names_speaker
    def now_playing(self, name: str) -> dict:
        s, coord = self._resolve_coordinator(name)
        return {
            "speaker": s.player_name,
            "coordinator": coord.player_name,
            "group_members": _group_members_of(coord),
            **_track_state(coord),
        }

    def list_groups(self) -> list[dict]:
        out: dict[str, dict] = {}
        for s in self._speakers_fresh():
            coord = _coordinator_of(s)
            if coord.uid not in out:
                out[coord.uid] = {
                    "coordinator": coord.player_name,
                    "members": [],
                }
            out[coord.uid]["members"].append(s.player_name)
        for g in out.values():
            g["members"].sort()
        return sorted(out.values(), key=lambda g: g["coordinator"])

    # ---- transport ----------------------------------------------------------

    @saves
    @names_speaker
    def play_url(
        self,
        speakers: list[str],
        url: str,
        title: str | None = None,
        *,
        detach: bool = True,
        duration: float | None = None,
    ) -> dict:
        """Play any HTTP URL on a target set of speakers, grouped together.

        By default (``detach=True``) the targets are detached from any
        existing groups and grouped only with each other; bystanders left
        behind are stopped. Pass ``detach=False`` to keep today's per-group
        behavior instead (each target's existing group plays, merged
        together if the targets span more than one group). See the flight's
        "Detach algorithm" / "Opt-out semantics" design decisions.

        Returns once the speaker plays, not when the clip ends; `now_playing`
        tells that. Playing files one after another needs a playlist, since a
        second call cuts the first one off. `duration`, if known, exempts a
        very short clip from the check below.

        Raises RuntimeError if the speaker did not play it. A speaker still
        TRANSITIONING after 6 s is returned as it is. If a native queue was
        playing on the chosen coordinator, a background watcher returns to it
        when the clip ends (best-effort).
        """
        return self._play_url(
            self.activities.next_seq(),
            speakers,
            url,
            title,
            detach=detach,
            duration=duration,
        )

    def _play_url(
        self,
        seq: int,
        speakers: list[str],
        url: str,
        title: str | None,
        *,
        detach: bool,
        duration: float | None,
    ) -> dict:
        """`play_url` for a caller that took its arrival number `seq` earlier."""
        # Defence in depth: the MCP tool surface already validates, but
        # direct/test callers reach this method without that gate.
        validate_http_url(url)
        targets = self._resolve_targets(speakers)
        request = self._claim(targets, seq, URL_REQUEST)
        result_box: list[TargetGroup] = []

        def _run(ctx: _TargetPlanContext) -> None:
            result_box.append(self._execute_plan(ctx, request))
            request.activity.formed = True
            request.check()
            self._on_coordinator(
                ctx.c0, lambda c: c.play_uri(url, title=title or "MCP playback")
            )

        ctx = None
        replaced = held = False
        try:
            ctx = self._start_clip(
                request,
                {"url": url, "title": title or "MCP playback"},
                lambda: self._plan_targets(targets, detach=detach),
                _run,
            )
        except _Replaced:
            replaced = True
        if ctx is not None:
            seen_playing = False
            try:
                seen_playing = self._confirm_clip(request, url, duration)
            except _Replaced:
                replaced = True
            except _Held:
                held = True
            finally:
                # A clip that failed still has a queue to hand back.
                self._watch_in_background(request, url, seen_playing)
        result = {"targets": targets.names, "url": url}
        if result_box:
            group = result_box[0]
            result.update(
                coordinator=group.coordinator,
                group_members=group.members,
                stopped=group.stopped,
                detached=group.detached,
                **_track_state(request.activity.speaker),
            )
        if replaced:
            result["replaced"] = True
        if held:
            result["after_announcement"] = True
        return result

    def _confirm_clip(
        self, request: _Request, url: str, duration: float | None
    ) -> bool:
        """Wait, without the control lock, until the speaker plays `url`.
        Returns whether it was seen playing."""
        stopped = errors = 0
        for read in range(CLIP_CONFIRM_READS):
            if read:
                self._sleep(CLIP_CONFIRM_INTERVAL_SECONDS)
            request.check()
            speaker = request.activity.speaker
            transport = speaker.get_current_transport_info()
            state = transport.get("current_transport_state")
            if state == "PLAYING":
                request.activity.data["seen"] = True
                return True
            if state != "STOPPED":
                stopped = errors = 0
                continue
            length = duration or clock_seconds(
                speaker.get_current_track_info().get("duration")
            )
            if length and length < SHORT_CLIP_SECONDS:
                return False  # it may well be over already
            stopped += 1
            healthy = transport.get("current_transport_status") in (None, "OK")
            errors = 0 if healthy else errors + 1
            if errors >= CLIP_ERROR_READS or stopped >= CLIP_STOPPED_READS:
                raise RuntimeError(f"{speaker.player_name!r} did not play {url}")
        return False

    def _watch_in_background(
        self, request: _Request, url: str, seen_playing: bool
    ) -> None:
        watcher = threading.Thread(
            target=self._watch_clip,
            args=(request, url, seen_playing),
            name="clip-watcher",
            daemon=True,
        )
        watcher.start()
        self._clip_watchers = [
            *(t for t in self._clip_watchers if t.is_alive()),
            watcher,
        ]

    def _watch_clip(self, request: _Request, url: str, seen_playing: bool) -> None:
        """One per `play_url`: when the clip ends, hand back what it
        interrupted. Ends with the clip, its activity, or the timeout; it does
        nothing while the activity is held or paused."""
        activity = request.activity
        deadline = time.monotonic() + PLAY_URL_RESUME_TIMEOUT_SECONDS
        pause = threading.Event()  # not `time.sleep`: tests patch that
        quiet = 0
        while not activity.ended and time.monotonic() < deadline:
            pause.wait(CLIP_POLL_SECONDS)
            version = activity.version
            if activity.state != PLAYING:
                quiet = 0
                continue
            try:
                speaker = activity.speaker
                state = speaker.get_current_transport_info().get(
                    "current_transport_state"
                )
                uri = speaker.get_current_track_info().get("uri") or ""
            except Exception:
                continue
            if activity.version != version:
                continue
            foreign = bool(uri) and unquote(uri) != unquote(url)
            if state == "PLAYING":
                if foreign:  # taken over from outside: nothing comes back
                    with self._control:  # or recovery was just sending
                        if activity.version != version:
                            continue
                    break
                seen_playing, quiet = True, 0
                activity.data["seen"] = True
                continue
            quiet = quiet + 1 if state in ("STOPPED", "PAUSED_PLAYBACK") else 0
            if quiet < (2 if seen_playing else CLIP_NEVER_PLAYED_READS):
                continue
            with self._control:
                if activity.version != version:
                    continue
                if foreign:
                    break
                self._finish_clip(activity)
            if not activity.recovering:
                return
        # Taken over, cancelled or timed out: give up without interrupting.
        with self._control:  # a newer clip may be inheriting the queue
            activity.data["queue"] = None
            if time.monotonic() < deadline:
                self.activities.end(activity)

    def _claim(self, targets: _Targets, seq: int, kind: str) -> _Request:
        """Claim the target speakers for a starter that arrived at `seq`."""
        uids = {s.uid for s in targets.speakers}
        self.activities.claim(uids, seq, kind)
        return _Request(self.activities, seq, uids)

    @saves
    @names_speaker
    def play_stream(
        self,
        speakers: list[str],
        url: str,
        title: str | None = None,
        *,
        detach: bool = True,
    ) -> dict:
        """Play a live radio stream (endless) on a target set — non-blocking.

        Forms the target group first (see `play_url`'s `detach` semantics —
        identical here), then starts the stream on the chosen coordinator.

        Unlike ``play_url`` (which is for finite clips), this is for never-ending
        Icecast/Shoutcast-style streams.
        It returns as soon as the stream is confirmed started.

        Sonos models disagree on how to start a live stream: newer zones take
        a plain ``http://…`` URI, while others (e.g. older Connect/Amp) reject
        it with a 714 ``Illegal MIME-Type`` or stall to STOPPED and only play
        the same URL wrapped in the ``x-rincon-mp3radio://`` scheme. We try
        plain first, confirm the transport actually reaches PLAYING, and fall
        back to the radio scheme (with a short retry for the transient
        701 ``Transition not available``) otherwise. Raises RuntimeError if
        neither scheme sustains playback (a genuine scheme rejection or a
        stall to STOPPED — see the "incompatible" wording below).

        A coordinator-view failure is a DIFFERENT exception: `stop`
        and `play_uri` here run through `_on_coordinator`, which retries once
        after a forced resync and, if that still fails, raises
        `GroupingError`. That propagates immediately — no scheme fallback,
        no "may be incompatible" wording — because the failure has nothing
        to do with the speaker's codec/format support.
        """
        seq = self.activities.next_seq()
        validate_http_url(url)
        targets = self._resolve_targets(speakers)
        request = self._claim(targets, seq, MUSIC_REQUEST)
        group: TargetGroup | None = None
        held = False
        stream = {"url": url, "title": title, "sent": None}
        try:
            with self._control:
                ctx = self._plan_targets(targets, detach=detach)
                request.start("stream", ctx.c0, ctx.plan.final_members, data=stream)
                group = self._execute_plan(ctx, request)
                request.activity.formed = True
            scheme = self._start_stream(request, ctx.c0, stream)
        except _Replaced:
            scheme = None
        except _Held:
            scheme, held = None, True
        except Exception:
            if request.activity:
                self.activities.end(request.activity)
            raise
        result = {"targets": targets.names, "url": url}
        if group:
            result.update(
                coordinator=group.coordinator,
                group_members=group.members,
                stopped=group.stopped,
                detached=group.detached,
            )
        if held:
            result["after_announcement"] = True
        elif scheme is None:
            result["replaced"] = True
        else:
            result.update(scheme=scheme, **_track_state(ctx.c0))
        return result

    def _start_stream(self, request: _Request, coord: SoCo, stream: dict) -> str:
        """Start the stream on `coord` and return the scheme that sustained,
        noting the URI sent in `stream["sent"]`.

        The control lock is taken per command, never across the settle and
        confirm waits; each command is preceded by `request.check()`, which
        is also asked after each wait."""

        def _send(action) -> None:
            with self._control:
                request.check()
                self._on_coordinator(coord, action)

        url, title = stream["url"], stream["title"]
        attempts = (("plain", url), ("radio", "x-rincon-mp3radio://" + url))
        last_reason = ""
        for label, uri in attempts:
            # A clean transport state matters: a 701 "transition not available"
            # is almost always residual state from a just-prior stop/play. Give
            # the coordinator a moment to settle before driving it.
            try:
                _send(lambda c: c.stop())
            except (GroupingError, _Replaced, _Held):
                raise
            except Exception as e:
                if unreachable(e):
                    raise
            self._sleep(1.5)
            started = False
            for _ in range(3):  # transient 701 retry (radio scheme esp.)
                try:
                    _send(lambda c: c.play_uri(uri, title=title or "Live stream"))
                    started = True
                    break
                except (GroupingError, _Replaced, _Held):
                    raise
                except Exception as e:
                    if unreachable(e):
                        raise
                    last_reason = str(e)
                    if "701" in last_reason:
                        self._sleep(1.2)
                        continue
                    break  # non-transient (e.g. 714) → try next scheme
            if not started:
                continue
            # Confirm it actually sustains, not just TRANSITIONING→STOPPED.
            for _ in range(12):
                self._sleep(0.5)
                state = coord.get_current_transport_info().get(
                    "current_transport_state"
                )
                request.check()  # a STOPPED may be someone's `stop`
                if state == "PLAYING":
                    stream["sent"] = uri
                    return label
                if state == "STOPPED":
                    last_reason = f"{label} scheme stalled to STOPPED"
                    break
        raise RuntimeError(
            f"Could not start stream {url} on {coord.player_name}: {last_reason}. "
            "The stream may be incompatible with this speaker model."
        )

    def playlist_from_page(
        self,
        playlist: str,
        page_url: str,
        limit: int = 5,
        offset: int = 0,
        shuffle: bool = False,
        speakers: list[str] | None = None,
        *,
        detach: bool = True,
    ) -> dict:
        """Build a named playlist from audio links found on a web page.

        Fetches ``page_url`` server-side, extracts up to ``limit`` direct
        ``.mp3`` links, and loads them into the named playlist (creating it
        if absent, replacing its contents if it already exists). The audio
        URLs never pass through the calling model — only a compact summary
        (playlist name, source, count, titles) is returned.

        ``offset`` pages through the page's links (skip the first ``offset``
        matches, then take ``limit``). ``shuffle=True`` instead loads a random
        sample of ``limit`` links from anywhere on the page (``offset`` ignored).

        If ``speakers`` is given, playback is started on that target set
        right away — equivalent to a follow-up ``playlist_play`` — through
        the exact same target-group path (see ``playlist_play`` for the
        ``detach`` contract). The response gains the target-set keys
        (``targets``, ``coordinator``, ``group_members``, ``stopped``,
        ``detached``) plus ``engine`` in that case. When ``speakers`` is
        omitted (``None``) the playlist is only built, as before; start it
        later with ``playlist_play``.

        An explicit ``speakers=[]`` is NOT treated the same as omitted — it
        is rejected with the same ``ValueError`` every other target-set
        tool raises for an empty target list (via ``_plan_targets``,
        through ``playlist_play``), for consistency with ``play_url`` /
        ``play_stream`` / ``say``. The playlist itself is still built
        before that error is raised (creation is unconditional; only the
        optional play step can fail this way).

        Raises RuntimeError if no audio links are found (or ``offset`` is past
        the last link).
        """
        # Taken on entry: a `stop` sent while the page loads must win.
        seq = self.activities.next_seq()
        validate_http_url(page_url)
        items = extract_audio_urls(page_url, limit, offset=offset, shuffle=shuffle)
        if not items:
            raise RuntimeError(
                f"No audio (.mp3) links found at {page_url} "
                f"(limit={limit}, offset={offset}). The page may not list "
                "direct audio files, or offset is past the last link."
            )
        # Create-or-replace in one step: idempotent across re-runs with the
        # same name, and a failure leaves the old contents.
        self.playlists.replace(playlist, items)
        result = {
            "playlist": playlist,
            "source": page_url,
            "count": len(items),
            "selection": "random" if shuffle else f"page-order[{offset}:{offset + limit}]",
            "titles": [it["title"] for it in items],
        }
        if speakers is not None:
            play = self.playlist_play(speakers, playlist, detach=detach, seq=seq)
            result["playing"] = True
            result.update(play)
        else:
            result["playing"] = False
        return self.playlists.respond(result)

    @saves
    @names_speaker
    def playlist_play(
        self,
        speakers: list[str],
        name: str,
        *,
        shuffle: bool = False,
        start_index: int = 0,
        detach: bool = True,
        seq: int | None = None,
    ) -> dict:
        """Start continuous playback of a named playlist on a target set.

        `seq` is the arrival number of the call this is part of, if it has one.
        Returns `replaced: true` if a newer request takes the speakers first.

        Forms the target group first — same ``detach`` contract as
        ``play_url``/``say``: by default the targets are detached from any
        existing groups and grouped only with each other, and any
        bystander left behind is stopped. See ``play_url``'s docstring and
        the flight's "Detach algorithm" / "Opt-out semantics" design
        decisions for the full algorithm; ``"all"`` is rejected here too
        (only ``say`` accepts it).

        Grouping and the engine start happen under one hold of the control
        lock. Unlike ``play_url``/``say``, this calls ``_plan_targets`` then
        ``_execute_plan`` directly — no queue-resume wrapper. A playlist
        call always starts a NEW playback session rather than resuming an
        old one, so there is nothing to snapshot (flight 2's "Playlist
        sessions" design decision).

        The playlist engine is started on ``c0`` (the chosen coordinator),
        via ``self.playlists.play(c0.player_name, ...)``. Passing ``c0``'s
        own player name makes it the playlist engine's "named speaker",
        which keys the worker session on ``c0``'s UID — preserving the
        speaker-UID session-keying invariant (see CLAUDE.md's "Session
        keying" section) now that the "named speaker" may be a coordinator
        chosen from among several targets rather than the sole speaker the
        agent asked for.

        Response shape: the engine's own dict — which includes ``engine``
        and, per-engine, a ``speaker`` key — merged with the target-set
        keys ``targets``, ``coordinator``, ``group_members``, ``stopped``,
        ``detached``. ``speaker`` and ``coordinator`` end up holding the
        SAME value here (``c0``'s player name) precisely because ``c0`` is
        both the resolved target-group coordinator and the playlist
        engine's named speaker — both keys are kept rather than merged,
        since ``speaker`` is the engine response's own established key
        (also used by ``playlist_next``/``previous``/``stop``/``status``)
        and ``coordinator`` is the target-set contract's key shared by
        every audio tool.
        """
        if seq is None:
            seq = self.activities.next_seq()
        targets = self._resolve_targets(speakers)
        # Checked before claiming, so a bad request replaces nothing.
        self.playlists.check_playable(name, start_index)
        request = self._claim(targets, seq, MUSIC_REQUEST)
        group: TargetGroup | None = None
        try:
            with self._control:
                ctx = self._plan_targets(targets, detach=detach)
                request.start("starting", ctx.c0, ctx.plan.final_members)
                group = self._execute_plan(ctx, request)
                request.activity.formed = True
                request.check()
                c0 = ctx.c0
                engine_result = self.playlists.play(
                    c0.player_name,
                    name,
                    shuffle=shuffle,
                    start_index=start_index,
                    speaker=c0,
                    seq=seq,
                )
        except _Replaced:
            engine_result = {"started": False, "replaced": True, "playlist": name}
        except Exception:
            if request.activity:
                self.activities.end(request.activity)
            raise
        if engine_result.get("replaced") and request.activity:
            self.activities.end(request.activity)
        result = {**engine_result, "targets": targets.names}
        if group:
            result.update(
                coordinator=group.coordinator,
                group_members=group.members,
                stopped=group.stopped,
                detached=group.detached,
            )
        return result

    @saves
    @names_speaker
    def play_file(
        self,
        speakers: list[str],
        path: str,
        title: str | None = None,
        *,
        detach: bool = True,
    ) -> dict:
        """Play a file from a music folder, served in place by the audio host.

        `path` is a library path (`<folder name>/<relative path>`) or an
        absolute path inside a music folder. Shares `play_url`'s path, so the
        target-set/`detach` contract and queue-resume behavior are identical —
        see `play_url`.
        """
        # Taken before any file access: a music folder can be slow to read, and
        # what is sent meanwhile is newer than this call.
        seq = self.activities.next_seq()
        if not self.library.roots:
            raise ValueError("play_file is disabled; set AUDIO_MEDIA_ROOT to enable")
        if not any(root.path.is_dir() for root in self.library.roots):
            missing = os.pathsep.join(str(root.path) for root in self.library.roots)
            raise ValueError(f"AUDIO_MEDIA_ROOT={missing} does not exist or is not a directory")
        song = self.library.song(path)
        url = self.audio.register(song.file)
        result = self._play_url(
            seq,
            speakers,
            url,
            title or song.title,
            detach=detach,
            duration=song.duration,
        )
        result["staged_file"] = str(song.file)
        return result

    # `stop`, `pause`, `resume` and the skips share `PlaylistManager`'s paths,
    # so that these tools and the playlist tools cannot differ.

    @saves
    @names_speaker
    def pause(self, name: str) -> dict:
        return self._halt(name, "pause")

    @saves
    @names_speaker
    def stop(self, name: str) -> dict:
        return self._halt(name, "stop")

    def _halt(self, name: str, kind: str) -> dict:
        seq = self.activities.next_seq()
        s = self._resolve(name)
        coord, _, replaced = self.playlists.halt(s, kind, seq)
        result = {"coordinator": coord.player_name, **_track_state(coord)}
        if replaced:
            result["replaced"] = True
        return result

    @saves
    @names_speaker
    def resume(self, name: str) -> dict:
        seq = self.activities.next_seq()
        s = self._resolve(name)
        reloaded = self._resume_stream(s, seq)
        if reloaded is not None:
            return reloaded
        with self._control:
            coord, overtaken = self.playlists.overtaken(s, seq)
            if overtaken:
                return self._replaced_transport(coord)
            music = self.activities.on(s.uid) or self.activities.on(coord.uid)
            recovering = bool(music and music.recovering)
            coord, sess = self.playlists.resume(s)
            if recovering and not sess and music.step is None:
                music.step = self._resume_step(music)
        if recovering:  # nothing was sent, and it may not answer a read
            result = {"coordinator": name, "recovering": True}
        else:
            result = {"coordinator": coord.player_name, **_track_state(coord)}
        if sess:
            result["engine"] = "worker"
        return result

    def _resume_step(self, activity: Activity) -> Callable[[], None]:
        """What carries out a `resume` of a recovering queue, stream or clip.
        Recovery drops it for a later `pause`, and if it already plays."""
        def step() -> None:
            if activity.kind == "stream":
                self._restart_stream(self._stream_request(activity))
                return
            # A pause left it on the speaker; speech took it off.
            off = activity.displaced or self.playlists.on_speech(activity.speaker)
            step.reloaded = off
            if not (off and self.playlists.reload(activity)):
                command_following(activity.speaker, lambda c: c.play())

        step.resume = True  # recovery treats it apart
        step.reloaded = False
        return step

    def _resume_stream(self, s: SoCo, seq: int) -> dict | None:
        """A stream cannot be un-paused, only loaded again. Returns None if
        `s` is not on a quiet stream this service started."""
        with self._control:
            coord, overtaken = self.playlists.overtaken(s, seq)
            if overtaken:
                return self._replaced_transport(coord)
            self.playlists.refuse_during_announcement(s, coord)
            activity = self.activities.on(s.uid) or self.activities.on(coord.uid)
            if not activity or activity.kind != "stream" or activity.recovering:
                return None
            state = coord.get_current_transport_info().get("current_transport_state")
            stream = activity.data
            if state in _AUDIBLE:
                return None
            if not (
                activity.displaced
                or current_uri(coord) == stream["sent"]
                or self.playlists.on_speech(coord)
            ):
                return None
            self.activities.unpause(activity)
            activity.displaced = False
        request = _Request(
            self.activities,
            seq,
            set(activity.members),
            activity=activity,
            interruptions=activity.interruptions,
        )
        replaced = held = False
        try:
            self._start_stream(request, coord, stream)
        except _Replaced:
            replaced = True
        except _Held:
            held = True
        except Exception:
            self.activities.pause([coord.uid], self.activities.next_seq())
            raise
        result = {"coordinator": coord.player_name, **_track_state(coord)}
        if replaced:
            result["replaced"] = True
        if held:
            result["after_announcement"] = True
        return result

    @saves
    @names_speaker
    def next_track(self, name: str) -> dict:
        return self._skip(name, "next")

    @saves
    @names_speaker
    def previous_track(self, name: str) -> dict:
        return self._skip(name, "previous")

    @staticmethod
    def _replaced_transport(coord: SoCo) -> dict:
        """For a `resume` or skip that a newer request got ahead of."""
        return {
            "coordinator": coord.player_name,
            **_track_state(coord),
            "replaced": True,
        }

    def _skip(self, name: str, signal: str) -> dict:
        seq = self.activities.next_seq()
        s = self._resolve(name)
        with self._control:
            coord, overtaken = self.playlists.overtaken(s, seq)
            if overtaken:
                return self._replaced_transport(coord)
            coord, sess = self.playlists.skip(s, signal)
        result = {"coordinator": coord.player_name, **_track_state(coord)}
        if sess:
            # The playlist worker does the move; this only asked for it.
            result.update(engine="worker", signaled=signal)
        return result

    # ---- volume -------------------------------------------------------------

    @names_speaker
    def set_volume(self, name: str, level: int) -> dict:
        if not 0 <= level <= 100:
            raise ValueError("volume must be 0..100")
        s = self._resolve(name)
        s.volume = level
        return {"speaker": s.player_name, "volume": s.volume, "muted": s.mute}

    @names_speaker
    def mute(self, name: str) -> dict:
        s = self._resolve(name)
        s.mute = True
        return {"speaker": s.player_name, "muted": s.mute}

    @names_speaker
    def unmute(self, name: str) -> dict:
        s = self._resolve(name)
        s.mute = False
        return {"speaker": s.player_name, "muted": s.mute}

    # ---- maintenance --------------------------------------------------------

    @names_speaker
    def reboot(self, name: str) -> dict:
        """Reboot a single speaker via its firmware HTTP control port.

        Per-speaker (not group-wide): only the named speaker restarts. The
        speaker drops off the LAN for ~30-60s while it boots; callers should
        refresh the speaker cache afterwards before driving it again. Best
        effort — see `_reboot_via_http` for the delivery semantics.
        """
        s = self._resolve(name)
        _reboot_via_http(s.ip_address)
        # The cached SoCo for this speaker is about to become unreachable;
        # force a fresh discovery (bypassing SoCo's topology cache too) on
        # the next access.
        self._invalidate_speakers()
        return {"speaker": s.player_name, "ip": s.ip_address, "rebooting": True}

    # ---- grouping -----------------------------------------------------------

    @contextmanager
    def _regrouping(self, speakers: list[SoCo]):
        """Around a grouping call, under the control lock. Announcements on the
        speakers it touches end. Music there is held meanwhile (so the playlist
        worker does not take a coordinator leaving for a stop), then stays,
        moves with the music to a new coordinator, or ends."""
        seq = self.activities.next_seq()
        touched: set = set()
        for s in speakers:
            touched |= {s.uid, *_group_member_uids_of(s)}
        self.activities.cancel(touched, seq, ANNOUNCEMENT, reason=REGROUPED)
        before = []
        hold = object()
        for activity in self.activities.live(MUSIC):
            if activity.speaker is None or not activity.members & touched:
                continue
            # The announcement judges speech-held music when it gives it back,
            # and recovery judges its own by the groups it finds.
            if activity.speech_held or activity.recovering:
                continue
            seen = self._observe(activity, speakers)
            self.activities.hold(activity, hold)
            before.append((activity, seen))
        try:
            yield
        finally:
            try:
                if any(seen and seen[2] for _, seen in before):
                    self._sleep(0.5)  # a leaving coordinator takes a moment
                for activity, seen in before:
                    self._reconcile(activity, seen)
            finally:
                for activity, _ in before:
                    self.activities.release(activity, hold)

    def _observe(self, activity: Activity, speakers: list[SoCo]) -> tuple | None:
        """(transport state, track URI, the other group members) of the
        activity's coordinator, or None if it cannot be read."""
        owner = activity.owner
        try:
            uids = self._sync_view(activity.speaker, read=_group_member_uids_of)
            known = {m.uid: m for m in [*self._speakers, *speakers]}
            others = [known[u] for u in uids if u != owner and u in known]
            state = activity.speaker.get_current_transport_info().get(
                "current_transport_state"
            )
            uri = activity.speaker.get_current_track_info().get("uri") or ""
        except Exception:
            return None
        return state, uri, others

    def _reconcile(self, activity: Activity, before: tuple | None) -> None:
        owner = activity.speaker
        try:
            coordinates, members = self._sync_view(
                owner,
                read=lambda s: (
                    _coordinator_of(s).uid == s.uid,
                    _group_member_uids_of(s),
                ),
            )
            state = owner.get_current_transport_info().get("current_transport_state")
        except Exception:
            return  # unreachable: leave it as it is
        if coordinates and state != "STOPPED":
            self.activities.set_members(activity, members)
            return
        was, uri, others = before or (None, "", [])
        audible = was in ("PLAYING", "PAUSED_PLAYBACK")
        if audible and uri:
            heir = self._heir(activity.owner, was, uri, others)
            if heir is not None:
                coord, heir_members = heir
                if activity.kind == "clip":
                    activity.data["queue"] = None  # it stayed behind
                self.activities.move(activity, coord.uid, heir_members, coord)
                if activity.kind == "worker":
                    self.playlists.rehome(activity.data, coord)
                return
        if not coordinates or (audible and others):
            self.activities.end(activity)
        else:
            self.activities.set_members(activity, members)

    def _heir(self, owner: str, was: str, uri: str, others: list[SoCo]):
        """The coordinator that carried `uri` on for the members `owner` left
        behind, with its members, or None."""
        states = (
            ("PLAYING", "TRANSITIONING")
            if was == "PLAYING"
            else ("PAUSED_PLAYBACK", "PLAYING")
        )
        for member in others:
            try:
                coord = self._sync_view(member, read=_coordinator_of)
                if coord.uid == owner:
                    continue
                state = coord.get_current_transport_info().get(
                    "current_transport_state"
                )
                if state in states and coord.get_current_track_info().get("uri") == uri:
                    return coord, _group_member_uids_of(coord)
            except Exception:
                continue
        return None

    @saves
    @names_speaker
    def group(self, coordinator: str, members: list[str]) -> dict:
        coord = self._resolve(coordinator)
        coord_name = coord.player_name
        # Every name is resolved before the lock, so an unknown one fails
        # before anything moves.
        others = [
            self._resolve(n) for n in members if n.casefold() != coord_name.casefold()
        ]
        with self._control, self._regrouping([coord, *others]):
            # Coordinator must be a coordinator-of-one or already a coordinator.
            if self._sync_view(coord, read=_coordinator_of).uid != coord.uid:
                coord.unjoin()
                time.sleep(0.3)
            joined: list[str] = []
            for m in others:
                m_name = m.player_name
                # Read m's OWN view fresh before deciding whether it needs
                # peeling off first — a cached view last polled through some
                # other speaker could under-report its membership. If m
                # currently coordinates other speakers, join() on it is
                # unreliable (firmware delegates coordination instead of
                # moving it) — unjoin it first so the join lands on a
                # standalone speaker. See squawk 0006.
                coordinates_others = self._sync_view(
                    m,
                    read=lambda s: _coordinator_of(s).uid == s.uid
                    and len(_group_members_of(s)) > 1,
                )
                if coordinates_others:
                    m.unjoin()
                    time.sleep(0.3)
                self._join(m, coord, lambda: None)
                joined.append(m_name)
            time.sleep(0.5)  # let topology broadcast settle
            group_members = _group_members_of(coord)
        return {
            "coordinator": coord_name,
            "joined": joined,
            "group_members": group_members,
        }

    @saves
    @names_speaker
    def ungroup(self, name: str) -> dict:
        s = self._resolve(name)
        speaker_name = s.player_name
        with self._control, self._regrouping([s]):
            try:
                s.unjoin()
            except Exception as e:
                raise GroupingError(f"could not ungroup {speaker_name!r}: {e}") from e
        return {"speaker": speaker_name, "is_coordinator": True}

    @saves
    @names_speaker
    def partymode(self, coordinator: str) -> dict:
        coord = self._resolve(coordinator)
        speakers = self._speakers_fresh()
        coord_name = coord.player_name
        with self._control, self._regrouping(speakers):
            # Dissolve everything first so partymode has a clean slate.
            for s in self._followers_first(speakers):
                # The coordinator-to-be leaves too if it is only a follower.
                if s.uid != coord.uid or _coordinator_of(s).uid != coord.uid:
                    try:
                        s.unjoin()
                    except Exception:
                        pass
            self._form_party(coord, speakers)
            group_members = _group_members_of(coord)
        return {"coordinator": coord_name, "group_members": group_members}

    @saves
    def dissolve_all_groups(self) -> dict:
        speakers = self._speakers_fresh()
        failed: list[str] = []
        with self._control, self._regrouping(speakers):
            for s in self._followers_first(speakers):
                try:
                    s.unjoin()
                except Exception as e:
                    try:
                        label = s.player_name
                    except Exception:
                        label = s.ip_address
                    failed.append(f"{label}: {e}")
            time.sleep(0.5)
        if failed:
            raise GroupingError(
                f"could not ungroup {len(failed)} of {len(speakers)} speakers "
                f"(the others were ungrouped): {'; '.join(failed)}"
            )
        return {"dissolved": True, "count": len(speakers)}

    # ---- TTS ----------------------------------------------------------------

    @saves
    @names_speaker
    def say(
        self,
        speakers: list[str],
        text: str,
        *,
        volume: int | None = None,
        lang: str = "en",
        detach: bool = True,
        voice: str | None = None,
    ) -> dict:
        """Speak `text` on a target set of speakers, or on ["all"] for a
        synchronized whole-house broadcast, then give the speakers back to
        what they were playing.

        By default (`detach=True`) the targets are detached from any
        existing groups and grouped only with each other; bystanders left
        behind are stopped. Pass `detach=False` to keep each target's
        existing group instead (merged together if the targets span more
        than one group). `detach` is ignored for `speakers=["all"]` — that
        broadcast is already whole-house. `speakers=["all"]` mixed with any
        other name raises `ValueError`; `"all"` is not accepted by any
        other audio tool.

        `voice` is a voice id from `list_voices`; without one the default
        speaks. An unknown one is refused before anything happens.

        Overlapping announcements wait in line, in arrival order; the line
        holds 8 and the next raises `LineFull`. Each runs on its own thread,
        which this waits for up to SAY_WAIT_SECONDS, waiting in line included:
        after that it returns `finished: false` and the speech goes on.
        Returns `interrupted: true` if a `stop`, `pause`, newer music or a
        grouping call cut it off.
        """
        if not text.strip():
            raise ValueError("text is empty")
        if not speakers:
            raise ValueError("at least one speaker is required")
        everywhere = len(speakers) == 1 and speakers[0].strip().casefold() == "all"
        if not everywhere and any(n.strip().casefold() == "all" for n in speakers):
            raise ValueError(
                "'all' cannot be combined with other speaker names; call "
                "say(['all'], ...) alone for a whole-house announcement."
            )
        chosen = (voice or "").strip()
        voice_id = _voices.resolve(chosen, None) if chosen else None
        self._line.check_room()
        path = self._synthesize(text, lang=lang, voice=voice_id)
        url = self.audio.url_for(path.name)

        targets = None
        household: list[SoCo] = []
        if everywhere:
            household = self._speakers_fresh()
            coord = sorted(household, key=lambda s: s.player_name)[0]
            result = {
                "spoken_on": "all",
                "coordinator_used": coord.player_name,
                "speakers": [s.player_name for s in household],
                "text": text,
            }
            touched = None
        else:
            targets = self._resolve_targets(speakers)
            result = {"targets": targets.names, "text": text}
            touched = self._touched(targets.speakers)

        speech = _Speech(
            text=text,
            url=url,
            seconds=_speech_seconds(self.cache_dir / path.name),
            volume=volume,
            detach=detach,
            targets=targets,
            speakers=household,
            ticket=self._line.join(touched),
            result=result,
            done=threading.Event(),
        )
        thread = threading.Thread(
            target=self._announce,
            args=(speech,),
            name=f"announce/{threading.current_thread().name}",
            daemon=True,
        )
        try:
            thread.start()
        except BaseException:
            try:
                self._give_back(speech, None)  # anything handed to it already
            finally:
                self._line.leave(speech.ticket)
            raise
        self._announcements = [
            *(t for t in self._announcements if t.is_alive()),
            thread,
        ]
        if not speech.done.wait(SAY_WAIT_SECONDS):
            return {**speech.result, "finished": False}
        if speech.error is not None:
            raise speech.error
        return dict(speech.result)

    def _touched(self, speakers: list[SoCo]) -> set:
        """The speakers a plan for `speakers` would touch: their whole groups."""
        with topology_lock:
            self._clear_socos_zgs_cache(speakers)
            touched: set = set()
            for s in speakers:
                touched |= {s.uid, *_group_member_uids_of(s)}
        return touched

    def _announce(self, speech: _Speech) -> None:
        """The announcement's own thread: wait for the turn, take the
        speakers, speak, give them back."""
        activity = None
        try:
            while True:
                self._line.wait_turn(speech.ticket)
                with self._control:
                    ctx = None
                    if speech.targets is not None:
                        ctx = self._plan_targets(speech.targets, detach=speech.detach)
                        plan = ctx.plan
                        touched = {*plan.final_members, *plan.bystanders}
                        if not self._line.widen(speech.ticket, touched):
                            continue  # someone else has them now: wait again
                    activity = self._speak(speech, ctx)
                break
            if activity is not None:
                coord = activity.speaker
                self._wait_until_stopped(
                    coord,
                    timeout=speech.seconds + SPEECH_GRACE_SECONDS,
                    cancelled=activity.done,
                )
        except BaseException as e:
            log.warning("announcement failed: %s", e)
            speech.error = e
        finally:
            try:
                self._give_back(speech, activity)
            finally:
                self._line.leave(speech.ticket)
                speech.done.set()

    @staticmethod
    def _inherit(speech: _Speech) -> None:
        """Take over what earlier announcements left in the ticket. The caller
        holds the control lock."""
        for music, volumes in speech.ticket.carry:
            speech.under.append(music)
            for uid, (speaker, original, announced) in volumes.items():
                mine = speech.before.get(uid)
                speech.before[uid] = (speaker, original, mine[2] if mine else announced)
        speech.ticket.carry = []

    def _speak(
        self, speech: _Speech, ctx: _TargetPlanContext | None
    ) -> Activity | None:
        """Hold the music, form the group and start the speech, under one hold
        of the control lock. Returns the announcement's activity."""
        # Newer than the music it interrupts; only a later stop or pause, or
        # music that gets the lock afterwards, ends it.
        seq = self.activities.next_seq()
        if ctx is None:
            household = speech.speakers
            coord = sorted(household, key=lambda s: s.player_name)[0]
            members = {s.uid for s in household}
            stopped: set = set()
        else:
            household = speech.targets.household
            coord = ctx.c0
            members = set(ctx.plan.final_members)
            stopped = {*ctx.plan.stop, *ctx.plan.bystanders}
        speakers = {s.uid: s for s in household}
        if ctx is not None:
            speakers.update(ctx.speakers_by_uid)
        self._inherit(speech)
        self._hold_music(seq, speech.under, speakers, members, stopped)
        for music in speech.under:
            music.spoken.add(speech.url)
        request = _Request(self.activities, seq, set(members), kinds=(HALT,))
        activity = self.activities.start(
            "speech", coord.uid, members, seq, layer=ANNOUNCEMENT, speaker=coord
        )
        request.activity = activity
        try:
            if ctx is None:
                self._speak_everywhere(speech, request, household, coord)
            else:
                self._speak_on_targets(speech, request, ctx)
        except _Replaced:
            if not activity.ended:
                self.activities.end(activity, HALTED)
        except BaseException:
            self.activities.end(activity)  # the music may still come back
            raise
        return activity

    def _speak_on_targets(
        self, speech: _Speech, request: _Request, ctx: _TargetPlanContext
    ) -> None:
        if speech.volume is not None:
            # Exactly `final_members`: pulled-in non-targets (detach=False
            # merges) get it because they're playing; stopped bystanders
            # never do.
            members = [ctx.speakers_by_uid.get(u) for u in ctx.plan.final_members]
            members = [m for m in members if m is not None]
            self._announce_volumes(speech, members)
            self._set_volumes(speech, members)
        group = self._execute_plan(ctx, request)
        speech.result.update(
            coordinator=group.coordinator,
            group_members=group.members,
            stopped=group.stopped,
            detached=group.detached,
        )
        request.check()
        self._on_coordinator(
            ctx.c0, lambda c: c.play_uri(speech.url, title=f"Say: {speech.text[:40]}")
        )

    def _speak_everywhere(
        self, speech: _Speech, request: _Request, speakers: list[SoCo], coord: SoCo
    ) -> None:
        if speech.volume is not None:
            self._announce_volumes(speech, speakers)
        self._ungroup_everyone(speakers, request.check)
        if speech.volume is not None:
            self._set_volumes(speech, speakers)
        request.check()
        try:
            self._form_party(coord, speakers, request.check)
            request.check()
            self._on_coordinator(
                coord,
                lambda c: c.play_uri(speech.url, title=f"Say-all: {speech.text[:40]}"),
            )
        except _Replaced:
            raise
        except Exception:
            self._ungroup_everyone(speakers)  # undo what this grouped
            raise

    def _announce_volumes(self, speech: _Speech, speakers: list[SoCo]) -> None:
        """Read every volume and note it, then set them: the request to save
        the note comes before the first command."""
        for speaker in speakers:
            current = speaker.volume
            owed = self.playlists.volumes.get(speaker.uid)
            earlier = speech.before.get(speaker.uid)
            if earlier is None and owed:
                earlier = (speaker, owed["original"], owed["announced"])
            if earlier and current == earlier[2]:
                current = earlier[1]  # still the last announcement's
            speech.before[speaker.uid] = (speaker, current, speech.volume)
            self.playlists.volumes.note(
                speaker.uid,
                name=speaker.player_name,
                original=current,
                announced=speech.volume,
                speech=speech.url,
                speaker=speaker,
            )

    def _set_volumes(self, speech: _Speech, speakers: list[SoCo]) -> None:
        for speaker in speakers:
            speaker.volume = speech.volume

    def _restore_volume(self, speech: _Speech, uids) -> None:
        """Back to the volume from before the speech, unless someone has
        changed it since. One that cannot be reached stays noted."""
        for uid in uids:
            if uid in speech.before:
                speaker = speech.before.pop(uid)[0]
                self.playlists.restore_volume(uid, speaker)

    def _ungroup_everyone(
        self, speakers: list[SoCo], check: Callable[[], None] = lambda: None
    ) -> None:
        for s in self._followers_first(speakers):
            check()
            try:
                s.unjoin()
            except Exception:
                pass

    def _hold_music(
        self,
        seq: int,
        under: list[_Underneath],
        speakers: dict[str, SoCo],
        members: set,
        stopped: set,
    ) -> None:
        """Before the first command that disturbs anything: hold the music of
        the coordinators that will speak, noting where it is; end a
        bystander's; and start tracking a native queue started elsewhere.
        What `under` already holds keeps the position noted for it."""
        hold = object()
        owners = set()
        handed = [music.activity for music in under]
        for activity in self.activities.live(MUSIC):
            if activity.owner not in members:
                if activity.members & stopped:
                    self.activities.end(activity, TAKEN)
                continue
            if activity in handed:
                owners.add(activity.owner)
                continue
            found = self._note_position(activity)
            if found is None:
                self.activities.end(activity)  # taken over outside the service
                continue
            found.hold = hold
            self.activities.hold(activity, hold, speech=True)
            under.append(found)
            owners.add(activity.owner)
        for uid in sorted(members - owners):
            speaker = speakers.get(uid)
            if speaker is None:
                continue
            try:
                queue = self._queue_position(speaker, ("PLAYING", "PAUSED_PLAYBACK"))
            except Exception:
                continue  # unreachable: the speech itself will say so
            if queue is None:
                continue
            position_in_queue, state = queue
            paused = state == "PAUSED_PLAYBACK"
            activity = self.activities.start(
                "queue",
                uid,
                _group_member_uids_of(speaker),
                0,  # it predates every request still waiting for the lock
                speaker=speaker,
                data={"position_in_queue": position_in_queue},
                paused=paused,
            )
            activity.formed = True
            activity.displaced = paused
            self.activities.hold(activity, hold, speech=True)
            under.append(
                _Underneath(
                    activity,
                    None if paused else "queue",
                    f"x-rincon-queue:{uid}#0",
                    position_in_queue,
                    hold,
                )
            )

    def _note_position(self, activity: Activity) -> _Underneath | None:
        """What it takes to put `activity` back, or None if its coordinator is
        on something else (someone took over outside the service)."""
        # Lost to earlier speech already, or for recovery to judge.
        if activity.displaced or activity.recovering:
            return _Underneath(activity)
        speaker = activity.speaker
        try:
            if _coordinator_of(speaker).uid != speaker.uid:
                return None
            # The track first, so that a playing state vouches for its position.
            track = speaker.get_current_track_info()
            state = speaker.get_current_transport_info().get("current_transport_state")
            on = current_uri(speaker)
            queue = None
            if activity.kind == "queue":
                queue = self._queue_position(speaker, (state,))
        except Exception as e:
            if unreachable(e):
                self.playlists.recover(activity)
                raise
            return None
        uri, position = track.get("uri") or "", track.get("position")
        audible = state in _AUDIBLE
        if state == "PAUSED_PLAYBACK" and not activity.paused_underneath:
            # Paused from outside the service: it stays paused all the same.
            self.activities.pause({activity.owner}, self.activities.next_seq())
        paused = activity.paused_underneath
        data = activity.data
        if activity.kind == "stream":
            starting = data["sent"] is None
            if not starting and on != data["sent"]:
                return None
            found = _Underneath(activity, "stream" if audible or starting else None, on)
        elif activity.kind == "queue":
            if on != f"x-rincon-queue:{speaker.uid}#0":
                return None
            found = _Underneath(activity, None, on)
            if queue is not None:
                activity.data = {"position_in_queue": queue[0]}
                if audible:
                    found.action, found.args = "queue", queue[0]
        elif activity.kind == "worker":
            item = data.current_item
            if item is None or data.started is not item:
                # Chosen but not sent yet: the worker sends it afterwards.
                return _Underneath(activity)
            matches = unquote(uri) == unquote(item.url)
            if not matches and state != "STOPPED":
                return None
            found = _Underneath(activity, None, uri if matches else "")
            if matches:  # for recovery, should the music not come back
                duration = clock_seconds(track.get("duration"))
                data.seen = (clock_seconds(position), duration)
                data.alive_at = self.playlists.wall()
            if matches and audible:
                title = item.title or data.playlist_name
                found.action, found.args = "worker", (item.url, title, position)
            if matches and paused:
                data.resume = (item, position)
        elif activity.kind == "clip":
            matches = unquote(uri) == unquote(data["url"])
            if not matches and state != "STOPPED":
                return None
            found = _Underneath(activity, None, uri if matches else "")
            if matches and paused:
                activity.resume_at = position
            elif not audible and data.get("seen"):
                found.action = "finished"
            else:  # playing, or not heard yet: from where it was
                found.action = "clip"
                found.args = (data["url"], data["title"], position if matches else None)
        else:
            return None
        if paused:
            activity.displaced = True
            found.action = None
        return found

    def _queue_position(self, speaker: SoCo, states: tuple) -> tuple | None:
        """((index, play mode, position), state) of the native queue `speaker`,
        as coordinator of its group, is on in one of `states`, or None. A
        follower reports PLAYING whatever its group does."""
        try:
            if _coordinator_of(speaker).uid != speaker.uid:
                return None
            if current_uri(speaker) != f"x-rincon-queue:{speaker.uid}#0":
                return None
            size = speaker.queue_size
            # The track first, as in `_note_position`.
            track = speaker.get_current_track_info()
            state = speaker.get_current_transport_info().get("current_transport_state")
            number = int(track.get("playlist_position", "0"))
        except Exception as e:
            if unreachable(e):
                raise
            return None
        if size <= 0 or number <= 0 or state not in states:
            return None
        return (number - 1, speaker.play_mode, track.get("position")), state

    def _give_back(self, speech: _Speech, activity: Activity | None) -> None:
        """After the speech: put the music back, unless a stop, a pause or
        newer music ended the announcement. Music the next announcement in
        line wants stays held and is left to it."""
        streams: list[_Request] = []
        with self._control:
            self._inherit(speech)
            cut_off = activity is not None and activity.ended
            reason = activity.end_reason if cut_off else None
            if cut_off:
                speech.result["interrupted"] = True
            returning = reason in (None, REGROUPED)
            if reason == REGROUPED:
                self._stop_speech(speech, activity.speaker)
            if speech.targets is None and activity is not None and not cut_off:
                self._ungroup_everyone(speech.speakers)
            for music in speech.under:
                handed = False
                try:
                    if music.activity.recovering:
                        if returning:  # recovery brings the music back
                            self._restore_volume(speech, music.activity.members)
                        continue
                    if returning and not music.activity.ended:
                        handed = self._hand_on(speech, activity, music)
                    if not handed and not music.activity.ended:
                        self._put_back(speech, activity, music, returning, streams)
                except Exception as e:
                    log.warning("could not give the music back: %s", e)
                    if unreachable(e):
                        self._lose(speech, music)
                    else:
                        self.activities.end(music.activity)
                finally:
                    # Last, so a worker cannot act in between.
                    if not handed:
                        self.activities.release(music.activity, music.hold)
            speech.under = []
            for uid in speech.before:  # left at the speech's level on purpose
                self.playlists.volumes.drop(uid)
            if activity is not None:
                self.activities.end(activity)
        # A stream takes seconds to start: outside the lock, a command at a time.
        for request in streams:
            self._restart_stream(request)

    def _lose(self, speech: _Speech, music: _Underneath) -> None:
        """The music cannot be given back because its speaker cannot be
        reached: hand it to recovery, with the command that puts it back."""
        activity = music.activity
        for uid in activity.members:
            speech.before.pop(uid, None)  # stays noted, for recovery
        # Paused music gets one too, for a `resume` meanwhile.
        action = music.action or (activity.displaced and activity.kind)
        data = activity.data
        if action == "queue" and data.get("position_in_queue"):
            position = data["position_in_queue"]
            activity.step = lambda: play_queue_at(activity.speaker, *position)
        elif action == "clip":
            position = music.args[2] if music.args else activity.resume_at
            activity.resume_at = position
            activity.step = lambda: play_at(
                activity.speaker, data["url"], data["title"], position
            )
        elif action == "stream":
            activity.step = lambda: self._restart_stream(self._stream_request(activity))
        self.playlists.recover(activity)

    def _stream_request(self, activity: Activity) -> _Request:
        """For starting a held or recovered stream again. Numbered now, so that
        a `pause` or `stop` sent from here on wins."""
        return _Request(
            self.activities,
            self.activities.next_seq(),
            set(activity.members),
            activity=activity,
            interruptions=activity.interruptions,
        )

    def _hand_on(
        self, speech: _Speech, announcement: Activity | None, music: _Underneath
    ) -> bool:
        """Leave `music`, still held, to the next announcement waiting for it."""
        heir = self._line.heir(speech.ticket, music.activity.owner)
        if heir is None:
            return False
        if self._still_ours(speech, announcement, music) is None:
            self.activities.end(music.activity)  # taken over: nothing to keep
            return False
        volumes = {
            uid: speech.before.pop(uid)
            for uid in music.activity.members
            if uid in speech.before
        }
        heir.carry.append((music, volumes))
        return True

    def _stop_speech(self, speech: _Speech, speaker: SoCo) -> None:
        """Stop speech still playing on the coordinator that spoke. The caller
        holds the control lock."""
        try:
            coordinates = self._sync_view(
                speaker, read=lambda s: _coordinator_of(s).uid == s.uid
            )
            if coordinates and speaker.get_current_track_info().get("uri") == speech.url:
                speaker.stop()
        except Exception as e:
            log.warning("could not stop the speech: %s", e)

    def _still_ours(
        self, speech: _Speech, announcement: Activity | None, music: _Underneath
    ) -> list | None:
        """The members of the music's group if its speaker still coordinates
        and nobody outside the service has taken it, else None."""
        speaker = music.activity.speaker
        coordinates, members = self._sync_view(
            speaker,
            read=lambda s: (
                _coordinator_of(s).uid == s.uid,
                _group_member_uids_of(s),
            ),
        )
        if not coordinates:
            return None
        # The one that spoke must be on the speech or the music; one that only
        # followed it for `["all"]` must merely not be playing something else.
        uri = speaker.get_current_track_info().get("uri") or ""
        ours = (
            uri in ("", speech.url, *music.spoken)
            or unquote(uri) == unquote(music.uri)
            # A queue is named by the transport, not by the track.
            or (bool(music.uri) and current_uri(speaker) == music.uri)
        )
        if not ours:
            state = speaker.get_current_transport_info().get("current_transport_state")
            spoke = announcement and announcement.speaker.uid == speaker.uid
            if spoke or state == "PLAYING":
                return None
        return members

    def _put_back(
        self,
        speech: _Speech,
        announcement: Activity,
        music: _Underneath,
        returning: bool,
        streams: list[_Request],
    ) -> None:
        activity = music.activity
        if not returning:
            if not activity.paused_underneath:
                self.activities.end(activity)
            return
        members = self._still_ours(speech, announcement, music)
        if members is None:
            self.activities.end(activity)
            return
        speaker = activity.speaker
        self.activities.set_members(activity, members)
        # Before the music starts, so none of it plays at the speech's volume.
        self._restore_volume(speech, members)
        if music.action in ("worker", "clip"):
            play_at(speaker, *music.args)
        elif music.action == "queue":
            play_queue_at(speaker, *music.args)
        elif music.action == "stream":
            # `resume` must load it again until it has restarted.
            activity.displaced = True
            streams.append(self._stream_request(activity))
        elif music.action == "finished":
            self._finish_clip(activity, held=True)

    def _restart_stream(self, request: _Request) -> None:
        activity = request.activity
        try:
            self._start_stream(request, activity.speaker, activity.data)
            activity.displaced = False
        except (_Replaced, _Held):
            pass
        except Exception as e:
            log.warning("could not restart the stream: %s", e)
            if not unreachable(e):
                self.activities.end(activity)
                return
            activity.step = lambda: self._restart_stream(self._stream_request(activity))
            self.playlists.recover(activity)

    # ---- clips --------------------------------------------------------------

    def _start_clip(
        self,
        request: _Request,
        data: dict,
        prepare: Callable[[], _TargetPlanContext],
        run_clip: Callable[[_TargetPlanContext], None],
    ) -> _TargetPlanContext:
        """Plan, register the clip's activity with the native queue it will
        have to hand back, and run `run_clip(ctx)`, all under one hold of the
        control lock."""
        with self._control:
            ctx = prepare()
            coord = ctx.c0
            members = set(ctx.plan.final_members)
            request.uids |= members
            request.check()
            data["queue"] = self._queue_to_return(coord)
            try:
                request.start("clip", coord, members, data=data)
                run_clip(ctx)
            except BaseException:
                if request.activity:
                    self.activities.end(request.activity)
                raise
        return ctx

    def _queue_to_return(self, coord: SoCo) -> tuple | None:
        """What a clip on `coord` must hand back: the queue an earlier clip
        still owes, or the one playing now."""
        playing = self.activities.on(coord.uid)
        if playing and playing.owner == coord.uid:
            if playing.kind == "queue" and playing.speech_held:
                # The speaker is on speech: the announcement noted the place.
                if playing.no_return:
                    return None
                return (playing.data or {}).get("position_in_queue")
            if playing.kind == "worker":
                return None
            if playing.kind == "clip":
                return None if playing.no_return else playing.data["queue"]
        found = self._queue_position(coord, ("PLAYING",))
        return found[0] if found else None

    def _finish_clip(self, activity: Activity, *, held: bool = False) -> None:
        """The clip is over: return to the queue it interrupted, unless it was
        paused. The caller holds the control lock."""
        queue = activity.data["queue"]
        activity.data["queue"] = None
        if queue and not activity.no_return:
            try:
                play_queue_at(activity.speaker, *queue)
            except Exception as e:
                if unreachable(e):  # still owed: recovery sends it
                    activity.data["queue"] = queue
                    activity.step = lambda: self._finish_clip(activity, held=held)
                    activity.step.returns = True  # the queue return itself
                    self.playlists.recover(activity)
                    return
        if held or activity.state != PAUSED:
            self.activities.end(activity)

    @staticmethod
    def _wait_until_stopped(
        speaker: SoCo,
        timeout: float,
        cancelled: threading.Event,
    ) -> None:
        """Wait for speech to end. `cancelled` wakes it at once."""
        deadline = time.monotonic() + timeout
        cancelled.wait(0.4)  # let playback actually start
        while time.monotonic() < deadline and not cancelled.is_set():
            try:
                state = speaker.get_current_transport_info().get(
                    "current_transport_state"
                )
            except Exception as e:
                if not unreachable(e):
                    raise
                state = None  # out of reach is not the end of the speech
            if state in ("STOPPED", "PAUSED_PLAYBACK"):
                return
            cancelled.wait(0.25)
