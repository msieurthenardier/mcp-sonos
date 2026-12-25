"""Named playlists with continuous background playback.

Each playlist is a named list of `PlaylistItem`s. Calling `play()` spawns
a worker thread keyed by the originally-named *speaker's UID* (not the
group coordinator's UID). The worker re-resolves the group coordinator on
every iteration so the playlist follows the speaker through grouping
changes. Keying by coordinator UID breaks the moment someone groups the
speaker — see CLAUDE.md for the design history. New music (`play_url()`,
`play_stream()`), a stop, or something else taking over the speaker ends the
session; a `say()` only holds it.

Item kinds: a *track* (an audio `url`) or a *voice* item (`text`
synthesized at add time to an MCP-hosted WAV via the injected
`synthesize_voice`). A track can also be added by library path (`file`) or
as a whole `album`: the injected `library` resolves it and `register_file`
gives the song an MCP-hosted URL. Voice and library items carry hosted
URLs, so a playlist with any of them routes to the worker engine. On the worker engine, items
appended while the playlist is still playing are picked up: the worker
schedules item *objects* (identity, not indices) and extends its play
order from `playlist.items` under `self._lock` when it reaches the end.

With a `Store`, playlists are saved as they change and loaded by `restore()`.
Hosted URLs are not saved, only what they name (a library path or a speech
file), and are rebuilt for the current address. Worker sessions are saved in
`playing.json` and come back as recovering music (`restore_playing()`, then
`resume_playback()`).
"""

from __future__ import annotations

import logging
import os
import random
import secrets
import threading
import time
from functools import partial, wraps
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import quote, unquote, urlparse

import requests
from soco import SoCo
from soco.data_structures import DidlMusicTrack, DidlResource
from soco.exceptions import SoCoException

from ._activity import (
    ANNOUNCEMENT,
    ENDED,
    HALT,
    HELD,
    MUSIC,
    MUSIC_REQUEST,
    PAUSED,
    Activity,
    ActivityRegistry,
    AnnouncementPlaying,
)
from ._coordination import (
    ControlLock,
    GroupingError,
    clear_zgs_cache,
    command_following,
    coordinator_of,
    current_uri,
    group_member_uids_of,
    play_at,
    play_queue_at,
    restore_volumes,
    seek_quietly,
    topology_lock,
)
from ._reach import names_speaker, unreachable
from ._resume import SAVE_FILE as PLAYING_FILE
from ._resume import Placeholder, Volumes, number, text
from .audio_host import AudioHost
from .library import LibraryError, MusicLibrary, Song
from ._store import Store
from ._speech import use as use_speech
from ._urls import any_mcp_hosted, is_mcp_hosted, validate_http_url


# Parent ID used for DIDL items loaded into the native Sonos queue.
# Must NOT be "-1" — Flight 1 hardware testing confirmed that "-1" causes
# title metadata to be discarded by the firmware; any other value preserves
# the title field. "A:TRACKS" is the conventional music-library container.
# Audit any future DidlMusicTrack construction to ensure this invariant holds.
QUEUE_PARENT_ID = "A:TRACKS"

# Hard cap on voice-item text (DD-4). Over-cap text is an error, never
# truncated. Long-form narration should use `say`.
MAX_VOICE_TEXT_CHARS = 1000

# Most songs (`file` and `album` items, expanded) one add call may append.
MAX_SONGS_PER_ADD = 500

_SOURCES = ("url", "text", "file", "album")
_SOURCE_NAMES = "'url', 'text', 'file', or 'album'"

# How much can be saved. A loaded file may be over; then only what raises the
# same quantity is refused.
MAX_PLAYLISTS = 200
MAX_PLAYLIST_ITEMS = 2000
MAX_TOTAL_ITEMS = 20000

SAVE_FILE = "playlists.json"
# Times a saved record is recovered before it is dropped, unless the service
# then lives this long.
MAX_ATTEMPTS = 3
STABLE_SECONDS = 60
# How often a playing song's position is saved, and how long the next song
# waits for the record that names it.
POSITION_SAVE_SECONDS = 5
SEND_SAVE_SECONDS = 1
# After `RECOVERY_SECONDS`, how often a speaker not found yet is looked up.
LOOKUP_SECONDS = 300

# The URL of a saved song that has no file to build one from: a 404 on our own
# host, so the playlist still runs on the worker.
_PLACEHOLDER = "/m/missing-"


log = logging.getLogger("mcp_sonos.playlists")


# How often the worker polls transport state. 500 ms is responsive
# enough for skip/stop without hammering UPnP.
POLL_INTERVAL = 0.5

# Tolerance for "did the track finish naturally vs get interrupted":
# Sonos briefly reports STOPPED at the boundary between two play_uri
# calls, so we require N consecutive STOPPED reads before advancing.
STOPPED_CONFIRMATIONS = 2

# A song that stops with more than this left was stopped by someone (the Sonos
# app, a button); it ends the playlist. Hardware-verified 2026-12-23: a song
# that finishes was last seen within 2 s of its end.
STOPPED_EARLY_SECONDS = 5

# How long `stop` and `pause` wait to see the speaker quiet before they retry
# once, and then raise: 30 reads, 0.1 s apart (about 3 s).
VERIFY_READS = 30
VERIFY_INTERVAL_SECONDS = 0.1
_AUDIBLE = ("PLAYING", "TRANSITIONING")

# Recovery of a speaker that cannot be reached (DD-4, DD-5). How long it is
# tried for, from the last good reading; the waits between tries, the last one
# repeating.
RECOVERY_SECONDS = 300
PAUSED_RECOVERY_SECONDS = 24 * 3600
RETRY_SECONDS = (1, 2, 5)
# No good reading for longer than this is a gap.
GAP_SECONDS = 5
# After a gap, a speaker can still run out of buffer: a STOPPED this soon is
# played on once.
RUN_DRY_SECONDS = 60
# A speaker holds more than this in its buffer, so within it a song cannot have
# run dry: one that should have reached its end by then did.
ENDED_GAP_SECONDS = 20
# How long TRANSITIONING is read again before it counts as PLAYING.
TRANSITION_SECONDS = 15


class PlaybackError(RuntimeError):
    """A transport command did not take effect."""


def clock_seconds(clock: Optional[str]) -> Optional[int]:
    """`"0:03:01"` -> 181; `None` for anything else."""
    try:
        hours, minutes, seconds = (int(part) for part in str(clock).split(":"))
    except ValueError:
        return None
    return hours * 3600 + minutes * 60 + seconds


def _remaining(seen: Optional[tuple]) -> Optional[int]:
    """Seconds left when the song was last seen playing, `None` if it never
    was or its duration is unknown."""
    if not seen:
        return None
    position, duration = seen
    if position is None or not duration:
        return None
    return duration - position


def _position(seen: Optional[tuple]) -> Optional[str]:
    """The place in the song last seen, as `seek` takes it."""
    if not seen or seen[0] is None:
        return None
    minutes, seconds = divmod(seen[0], 60)
    return f"{minutes // 60}:{minutes % 60:02d}:{seconds:02d}"


def saves(method):
    """A call that changes what plays returns, or raises, once that is
    written. Call with no lock held."""

    @wraps(method)
    def inner(self, *args, **kwargs):
        try:
            result = method(self, *args, **kwargs)
        except BaseException:
            self.wait_saved()
            raise
        return self.respond(result)

    return inner


def _outage_over(activity: Activity, since: float, now: float) -> bool:
    """Whether music not heard of since `since` is given up. A clock that ran
    backwards counts as too long."""
    limit = PAUSED_RECOVERY_SECONDS if activity.paused_underneath else RECOVERY_SECONDS
    return not 0 <= now - since < limit


@dataclass
class PlaylistItem:
    # NOTE: dataclass value equality. Scheduling/removal checks in the worker
    # use identity (`is` / `id()`), never `==` / `in` on item lists.
    url: str
    title: Optional[str] = None
    text: Optional[str] = None  # set only for voice items
    # Set for library songs; `file` is the library path.
    artist: Optional[str] = None
    album: Optional[str] = None
    duration: Optional[float] = None  # seconds
    file: Optional[str] = None
    # The file behind `url`, if it is speech.
    speech: Optional[str] = None
    # The voice id a voice item was made with (none: saved before 1.4.0).
    voice: Optional[str] = None
    id: str = field(default_factory=lambda: secrets.token_hex(8), compare=False)

    @property
    def kind(self) -> str:
        return "voice" if self.text is not None else "track"

    def to_dict(self) -> dict:
        d = {"id": self.id, "kind": self.kind, "url": self.url, "title": self.title}
        if self.text is not None:
            d["text"] = self.text
        if self.voice is not None:
            d["voice"] = self.voice
        # Left out when empty, so other items' responses are unchanged.
        for key in ("artist", "album", "duration", "file"):
            value = getattr(self, key)
            if value not in (None, ""):
                d[key] = value
        return d

    def saved(self) -> dict:
        """What the state file keeps: a hosted URL is left to be rebuilt."""
        d = {"id": self.id, "kind": self.kind, "title": self.title}
        for key in ("text", "voice", "speech", "file", "artist", "album", "duration"):
            if getattr(self, key) is not None:
                d[key] = getattr(self, key)
        if self.file is None and self.speech is None:
            d["url"] = self.url
        return d


@dataclass
class Playlist:
    name: str
    items: list[PlaylistItem] = field(default_factory=list)
    # The voice of spoken items added without one of their own.
    voice: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            **({"voice": self.voice} if self.voice is not None else {}),
            "count": len(self.items),
            "items": [it.to_dict() for it in self.items],
        }


@dataclass
class PlaybackSession:
    playlist_name: str
    speaker_uid: str         # UID of the speaker the agent asked us to play on
    speaker_name: str        # human-readable for status reporting
    current_index: int = 0
    shuffle: bool = False
    started_at: float = field(default_factory=time.monotonic)

    # Play order as item object references (permuted when shuffled), and the
    # id() of every item ever placed in `order` (DD-5, identity scheduling).
    order: list = field(default_factory=list)
    scheduled_ids: set = field(default_factory=set)
    # The item the worker is on (DD-9); start item initially.
    current_item: Optional["PlaylistItem"] = None
    # The last item sent to the speaker: `current_item` is chosen before that.
    started: Optional[PlaylistItem] = None

    # Signaling. Worker checks each on every poll cycle.
    stop_event: threading.Event = field(default_factory=threading.Event)
    skip_event: threading.Event = field(default_factory=threading.Event)
    back_event: threading.Event = field(default_factory=threading.Event)
    # Set by `resume` when the speaker is not merely paused: the worker then
    # replays the song, or moves on if it had finished.
    resume_event: threading.Event = field(default_factory=threading.Event)
    # The speaker was seen paused: a STOPPED after that is someone's stop.
    paused_seen: bool = False
    # The coordinator the playlist was moved to by a grouping call, and how
    # often that happened.
    home: Optional[SoCo] = None
    moves: int = 0
    activity: Optional[Activity] = None
    thread: Optional[threading.Thread] = None
    # The speaker the playlist was started on, kept for when it cannot be
    # looked up.
    speaker: Optional[SoCo] = None
    # (position, duration) of the song when last read playing or paused.
    seen: Optional[tuple] = None
    # (time, the activity's interruptions) when last read playing, in this
    # process: never saved.
    played: Optional[tuple] = None
    # Time of the last good reading, and how long a STOPPED still counts as
    # the speaker running dry after a gap.
    good: float = 0.0
    window: Optional[float] = None
    # Wall-clock time of the last good reading of our own song, for the record,
    # and when the position was last saved.
    alive_at: float = 0.0
    saved: float = 0.0
    # (item, position) to seek to when `item` is sent or found again.
    resume: Optional[tuple] = None
    # (track URI, transport URI) before the first command; None if not read.
    before: Optional[tuple] = None
    # Group members' names by UID, for the record.
    names: dict = field(default_factory=dict)
    # Restored from a record and not yet found; how often it has been.
    restored: bool = False
    attempts: int = 0
    looked: Optional[float] = None  # the last lookup of a speaker not found

    def to_dict(self) -> dict:
        return {
            "playlist": self.playlist_name,
            "speaker": self.speaker_name,
            "current_index": self.current_index,
            "shuffle": self.shuffle,
            "uptime_seconds": round(time.monotonic() - self.started_at, 1),
            "running": self.thread is not None and self.thread.is_alive(),
        }


class PlaylistError(ValueError):
    pass


def _loaded_item(raw: dict) -> PlaylistItem:
    """One saved item, its `url` still unset unless it is external. Raises on
    anything not as `saved()` writes it."""
    fields = {}
    for key in ("id", "title", "text", "voice", "speech", "file", "artist", "album", "url"):
        value = raw.get(key)
        if value is not None and not isinstance(value, str):
            raise ValueError(f"{key} is not a string")
        fields[key] = value
    fields["voice"] = fields["voice"] or None
    duration = raw.get("duration")
    if duration is not None and not isinstance(duration, (int, float)):
        raise ValueError("duration is not a number")
    if not fields["id"]:
        raise ValueError("no id")
    speech = fields["speech"]
    if speech is not None and (Path(speech).name != speech or not speech.endswith(".wav")):
        raise ValueError("speech is not a speech file name")
    if fields["file"] is None and speech is None:
        validate_http_url(fields["url"] or "")
    else:
        fields["url"] = ""
    return PlaylistItem(duration=duration, **fields)


class PlaylistManager:
    """Owns named playlists and at-most-one playback session per coordinator."""

    def __init__(
        self,
        resolve_coordinator: Callable[[str], tuple[SoCo, SoCo]],
        *,
        host_ip: str = "",
        audio_port: int = 0,
        control_lock: Optional[ControlLock] = None,
        synthesize_voice: Optional[Callable[[str, Optional[str]], str]] = None,
        resolve_voice: Optional[Callable[[Optional[str], Optional[str]], str]] = None,
        library: Optional[MusicLibrary] = None,
        register_file: Optional[Callable[[Path], str]] = None,
        activities: Optional[ActivityRegistry] = None,
        sleep: Callable[[float], None] = time.sleep,
        audio: Optional[AudioHost] = None,
        store: Optional[Store] = None,
        ensure_speech: Optional[Callable[[str, str, Optional[str]], object]] = None,
        speech_limit_mb: Optional[int] = None,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        volumes: Optional[Volumes] = None,
        find_speaker: Callable[[str], Optional[SoCo]] = lambda uid: None,
        retry_wait: Callable[[threading.Event, float], object] = threading.Event.wait,
    ):
        """`resolve_coordinator(name) -> (named_speaker, coordinator)` is
        injected so tests / future refactors don't pull in the whole
        SonosController.

        `host_ip` and `audio_port` are the MCP in-process audio server's
        coordinates, used by `play()` to classify URLs and decide whether to
        use the native Sonos queue path or the worker-thread engine.  When both
        are zero/empty the classification falls back to the worker engine for
        everything (safe default; the production controller always supplies
        real values).

        `control_lock` is the controller's control lock: every command to a
        speaker is sent under it. A bare construction gets its own.
        `resolve_coordinator` may discover, so it is always called outside
        that lock. Lock order: control, then `self._lock` or the topology
        lock, never both of those.

        `activities` is the controller's `ActivityRegistry`; `sleep` paces the
        `stop`/`pause` verification.

        `synthesize_voice(text, voice_id) -> hosted_url` synthesizes a voice
        item's text to an MCP-hosted audio URL at add time. `None` (bare test
        construction) makes adding a voice item a `PlaylistError`. It is
        always called outside `self._lock`.

        `resolve_voice(chosen, inherited) -> voice_id` names the voice new
        speech is made with: the caller's `chosen` one, else the playlist's
        `inherited` one, else the default. It raises for a voice it does not
        know. Without it a given voice is refused and `synthesize_voice` gets
        None.

        `library` resolves `file` and `album` items and `register_file(path)
        -> hosted_url` serves their songs; without both, adding one is a
        `PlaylistError`. Also only used outside `self._lock`: resolving may
        wait on a scan.

        `audio` is the audio host: it says what a URL on it names, and builds
        the URLs of loaded items. `store` saves the playlists. `ensure_speech(
        file_name, text)` makes a speech file again if it is gone; it can take
        long, so it is only called outside both locks. `speech_limit_mb` bounds
        the speech that saved playlists use (needs `audio`).
        """
        self._audio = audio
        self._store = store
        self._ensure_speech = ensure_speech
        self._speech_limit_mb = speech_limit_mb
        # File name -> bytes, read outside `_lock` before a file enters a
        # playlist, so that limits are checked without file access.
        self._speech_sizes: dict[str, int] = {}
        self._library = library
        self._register_file = register_file
        self._synthesize_voice = synthesize_voice
        self._resolve_voice = resolve_voice
        self._resolve_coordinator = resolve_coordinator
        self._host_ip = host_ip
        self._audio_port = audio_port
        self._control = control_lock or ControlLock()
        self._activities = activities or ActivityRegistry()
        self._sleep = sleep
        self._clock = clock
        self.wall = wall
        self.volumes = volumes or Volumes()
        self._find_speaker = find_speaker
        self.stable_timer: Optional[threading.Timer] = None
        self._retry_wait = retry_wait
        self._playlists: dict[str, Playlist] = {}
        self._sessions: dict[str, PlaybackSession] = {}  # speaker_uid -> session
        self._lock = threading.Lock()
        # Test-observability hook — production code never waits on this.
        self._iteration_event = threading.Event()

    # ---- saved state -------------------------------------------------------

    def restore(self) -> None:
        """Load the saved playlists, then save every change from here on. Call
        before anything else can use the manager."""
        if self._store is None:
            return
        data = self._store.load(SAVE_FILE)
        if data is not None:
            if not isinstance(data.get("playlists"), list):
                log.error("%s holds no list of playlists", SAVE_FILE)
                self._store.set_aside(SAVE_FILE)
            elif not self._load(data["playlists"]):
                self._store.keep_copy(SAVE_FILE)
        self._store.add(SAVE_FILE, self._snapshot)

    def _load(self, saved: list) -> bool:
        """Whether everything in `saved` was loaded."""
        complete = True
        for entry in saved:
            try:
                name = self._validate_name(entry["name"])
                if name in self._playlists or not isinstance(entry["items"], list):
                    raise ValueError("duplicate name or no items")
            except Exception as e:
                log.error("a saved playlist was skipped: %s", e)
                complete = False
                continue
            voice = entry.get("voice")
            if voice is not None and not isinstance(voice, str):
                log.error("saved playlist %r: its voice was dropped: not a string", name)
                complete = False
                voice = None
            # Whether it is a voice is judged when a segment needs it.
            pl = self._playlists[name] = Playlist(name=name, voice=voice or None)
            for i, raw in enumerate(entry["items"]):
                try:
                    item = _loaded_item(raw)
                    self._host_item(item)
                    self._measure(item.speech)
                except Exception as e:
                    log.error("saved playlist %r: item %d was skipped: %s", name, i, e)
                    complete = False
                    continue
                pl.items.append(item)
        return complete

    def _host_item(self, item: PlaylistItem) -> None:
        """Give a loaded song or speech item its URL at the current address."""
        if item.speech is not None:
            item.url = self._audio.url_for(item.speech)
        if item.file is None:
            return
        try:
            path = self._library.path_of(item.file)
            if path is not None:
                item.url = self._register_file(path)
                return
        except (OSError, ValueError) as e:
            log.warning("cannot serve %r: %s", item.file, e)
        suffix = Path(item.file).suffix.lower()
        item.url = self._audio.url_for(f"{_PLACEHOLDER[1:]}{item.id}{suffix}")

    def _snapshot(self) -> dict:
        with self._lock:
            return {
                "playlists": [
                    {
                        "name": pl.name,
                        **({"voice": pl.voice} if pl.voice is not None else {}),
                        "items": [it.saved() for it in pl.items],
                    }
                    for pl in self._playlists.values()
                ]
            }

    def _changed(self) -> None:
        if self._store:
            self._store.changed(SAVE_FILE)

    def _saving(self) -> None:
        """What plays has changed. Safe under any lock."""
        if self._store:
            self._store.changed(PLAYING_FILE)

    def wait_saved(self, seconds: Optional[float] = None) -> Optional[str]:
        return self._store.wait(seconds) if self._store else None

    def respond(self, result: "Playlist | dict") -> dict:
        """A changing call's response, once the change is written. Adds
        `saved: false` and `save_error` if it could not be. Call with no lock."""
        if isinstance(result, Playlist):
            result = self.describe(result)
        error = self.wait_saved()
        if error:
            result = {**result, "saved": False, "save_error": error}
        return result

    def describe(self, pl: "Playlist") -> dict:
        """`pl.to_dict()`, marking items whose source is missing. Reads files:
        call with no lock."""
        with self._lock:
            items = list(pl.items)
        out = []
        for item in items:
            missing = not self._available(item)  # may give the item its URL
            out.append({**item.to_dict(), **({"available": False} if missing else {})})
        voice = {"voice": pl.voice} if pl.voice is not None else {}
        return {"name": pl.name, **voice, "count": len(out), "items": out}

    def _available(self, item: PlaylistItem) -> bool:
        """Whether the item's source is there now."""
        try:
            if item.file is not None:
                if self._library is None:
                    return False
                path = self._library.path_of(item.file)
                if path is None or not path.is_file():
                    return False
                if urlparse(item.url).path.startswith(_PLACEHOLDER):
                    item.url = self._register_file(path)
            elif item.text is None and item.speech is not None and self._audio:
                return (self._audio.root / item.speech).is_file()
        except (OSError, ValueError):
            return False
        return True

    def _playable(self, item: PlaylistItem) -> bool:
        """For the worker, outside both locks: make missing speech again, mark
        the speech file as used, and say whether there is something to send."""
        if item.speech is None or self._audio is None:
            return self._available(item)
        if item.text is not None and self._ensure_speech is not None:
            try:
                self._ensure_speech(item.speech, item.text, item.voice)
            except Exception as e:
                log.warning("cannot synthesize %r again: %s", item.title, e)
                return False
            self._measure(item.speech)
            return True
        return use_speech(self._audio.root / item.speech)

    def restore_speech(self) -> threading.Thread:
        """Synthesize missing saved speech in the background."""
        with self._lock:
            items = [it for pl in self._playlists.values() for it in pl.items if it.text is not None]

        def run():
            for item in items:
                self._playable(item)

        thread = threading.Thread(target=run, name="speech-restore", daemon=True)
        thread.start()
        return thread

    # ---- saved playback ----------------------------------------------------

    def restore_playing(self) -> list[tuple[str, str]]:
        """Recreate the saved sessions as recovering music, without their
        threads (`resume_playback`), and save every change from here on. Call
        after `restore()`, before anything else. Returns the (UID, name) of
        every speaker they know."""
        if self._store is None:
            return []
        known: list[tuple[str, str]] = []
        data = self._store.load(PLAYING_FILE)
        if data is not None:
            records, volumes = data.get("records"), data.get("volumes", {})
            if not isinstance(records, list) or not isinstance(volumes, dict):
                log.error("%s is not as expected", PLAYING_FILE)
                self._store.set_aside(PLAYING_FILE)
            else:
                complete = self.volumes.load(volumes)
                for record in records:
                    try:
                        known += self._restore_record(record)
                    except Exception as e:
                        log.error("a saved playback record was skipped: %s", e)
                        complete = False
                if not complete:
                    self._store.keep_copy(PLAYING_FILE)
        self._store.add(PLAYING_FILE, self._playing_snapshot)
        self._activities.on_change = self.volumes.on_change = self._saving
        return known

    def _restore_record(self, raw: dict) -> list:
        """Raises if the record is malformed; one that only no longer applies
        is dropped."""
        uid, name = text(raw["uid"]), text(raw["name"])
        playlist_name, current = text(raw["playlist"]), text(raw["current"])
        members = {text(u): text(n) for u, n in raw["members"]}
        order_ids = [text(i) for i in raw["order"]]
        if current not in order_ids:
            raise ValueError("the current song is not in the play order")
        position = number(raw["position"], optional=True)
        duration = number(raw["duration"], optional=True)
        alive_at = number(raw["alive_at"])
        attempts = int(number(raw["attempts"]))
        paused, unsent = raw["paused"] is True, raw["unsent_pause"] is True
        sent = None
        if raw["sent"] is not None:
            sent = _loaded_item(raw["sent"])

        pl = self._playlists.get(playlist_name)
        items = {it.id: it for it in pl.items} if pl else {}
        outage = self.wall() - alive_at
        limit = PAUSED_RECOVERY_SECONDS if paused else RECOVERY_SECONDS
        reason = None
        if current not in items:
            reason = "its playlist or song is gone"
        elif not 0 <= outage < limit:
            reason = "it is too old"
        elif attempts >= MAX_ATTEMPTS:
            reason = f"it was recovered {attempts} times without the service living on"
        elif uid in self._sessions:
            reason = "its speaker has another"
        if reason:
            log.warning("saved playback on %r dropped: %s", name, reason)
            return []

        if sent is not None:
            if sent.id in items:
                sent = items[sent.id]
            else:
                self._host_item(sent)  # only to know it on the speaker
        order = [items[i] for i in order_ids if i in items]
        speaker = Placeholder(uid, name)
        session = PlaybackSession(
            playlist_name=playlist_name,
            speaker_uid=uid,
            speaker_name=name,
            current_index=order.index(items[current]),
            shuffle=raw["shuffle"] is True,
            order=order,
            scheduled_ids={id(it) for it in order},
            current_item=items[current],
            started=sent,
            speaker=speaker,
            seen=None if position is None else (position, duration),
            good=self._clock() - outage,
            alive_at=alive_at,
            names=members,
            restored=True,
            attempts=attempts + 1,
        )
        others = {u for s in self._sessions.values() for u in (s.speaker_uid, *s.names)}
        members = {u: n for u, n in members.items() if u not in others}
        activity = self._activities.start(
            "worker", uid, set(members), 0, speaker=speaker, data=session, paused=paused
        )
        activity.formed = True
        self._activities.recover(activity)
        activity.unsent_pause = unsent
        activity.unsent_resume = raw.get("unsent_resume") is True
        session.activity = activity
        self._sessions[uid] = session
        return [(uid, name), *members.items()]

    def resume_playback(self) -> None:
        """Start the threads of the restored sessions, for the server only.
        The count of attempts is saved first: without that, a crash loop could
        not be counted, and nothing is resumed."""
        sessions = [s for s in self._sessions.values() if s.restored]
        if not sessions:
            return
        self._saving()
        error = self.wait_saved()
        if error:
            log.error("saved playback is not resumed: %s", error)
            for session in sessions:
                self._signal_stop(session)
                self._end_activity(session)
                self._sessions.pop(session.speaker_uid, None)
            return
        for session in sessions:
            self._start_worker(session, self._playlists[session.playlist_name])
        self.stable_timer = threading.Timer(STABLE_SECONDS, self._mark_stable)
        self.stable_timer.daemon = True
        self.stable_timer.start()

    def _mark_stable(self) -> None:
        with self._lock:
            for session in self._sessions.values():
                session.attempts = 0
        self._saving()

    def _playing_snapshot(self) -> dict:
        records = []
        with self._lock:
            for session in self._sessions.values():
                activity = session.activity
                item = session.current_item
                if not activity or activity.ended or session.stop_event.is_set():
                    continue
                sent, seen = session.started, session.seen
                position, duration = seen or (None, None)
                records.append(
                    {
                        "uid": session.speaker_uid,
                        "name": session.speaker_name,
                        "members": [
                            [u, session.names[u]]
                            for u in sorted(activity.members)
                            if u in session.names
                        ],
                        "playlist": session.playlist_name,
                        "order": [it.id for it in session.order],
                        "current": item.id,
                        "shuffle": session.shuffle,
                        "sent": sent and sent.saved(),
                        "position": position,
                        "duration": duration,
                        "alive_at": session.alive_at,
                        "paused": activity.paused_underneath,
                        "unsent_pause": activity.unsent_pause,
                        "unsent_resume": activity.unsent_resume,
                        "attempts": session.attempts,
                    }
                )
        return {"records": records, "volumes": self.volumes.saved()}

    # ---- limits ------------------------------------------------------------

    def speech_names(self) -> set[str]:
        """The speech files saved playlists use."""
        with self._lock:
            items = [it for pl in self._playlists.values() for it in pl.items]
            # What a session is on may have left its playlist.
            for session in self._sessions.values():
                items += filter(None, (session.current_item, session.started))
        return {it.speech for it in items if it.speech}

    def _measure(self, speech: Optional[str]) -> None:
        if speech is None or self._audio is None:
            return
        try:
            self._speech_sizes[speech] = (self._audio.root / speech).stat().st_size
        except OSError:
            self._speech_sizes[speech] = 0

    def _speech_bytes(self, names: set) -> int:
        return sum(self._speech_sizes.get(n, 0) for n in names)

    def _speech_over(self, total: int) -> bool:
        return self._speech_limit_mb is not None and total > self._speech_limit_mb << 20

    def _speech_refusal(self, where: str = "") -> PlaylistError:
        return PlaylistError(
            f"{where}saved playlists may hold at most {self._speech_limit_mb} MB of speech "
            "(SPEECH_CACHE_MB); remove some spoken items or raise the limit"
        )

    def _check_room(self, name: str, old: int, new: int) -> None:
        """Refuse a change of playlist `name` from `old` to `new` items that
        would go over a count limit. The caller holds `_lock`."""
        if name not in self._playlists and len(self._playlists) >= MAX_PLAYLISTS:
            raise PlaylistError(
                f"there are already {MAX_PLAYLISTS} playlists, the limit; delete one first"
            )
        if new <= old:
            return
        if new > MAX_PLAYLIST_ITEMS:
            raise PlaylistError(
                f"playlist {name!r} would hold {new} items; the limit is {MAX_PLAYLIST_ITEMS}"
            )
        total = sum(len(pl.items) for pl in self._playlists.values()) - old + new
        if total > MAX_TOTAL_ITEMS:
            raise PlaylistError(
                f"all playlists together would hold {total} items; the limit is {MAX_TOTAL_ITEMS}"
            )

    def _check_commit(self, name: str, items: list) -> None:
        """Refuse to make `items` the contents of playlist `name` if that
        raises a quantity over its limit. The caller holds `_lock`."""
        pl = self._playlists.get(name)
        self._check_room(name, len(pl.items) if pl else 0, len(items))
        lists = {p.name: p.items for p in self._playlists.values()}
        before = self._speech_bytes({it.speech for li in lists.values() for it in li})
        lists[name] = items
        after = self._speech_bytes({it.speech for li in lists.values() for it in li})
        if after > before and self._speech_over(after):
            raise self._speech_refusal()

    def _build_within_limits(
        self, name: str, normalized: list, wheres: list[str], *, replacing: bool
    ) -> list["PlaylistItem"]:
        """Resolve and build the items to add to `name`, or to replace its
        contents. What is over a limit already is refused before synthesis."""
        resolved = self._resolve_songs(normalized, wheres)
        count = sum(
            len(n[1]) if not isinstance(n, PlaylistItem) and n[0] == "songs" else 1
            for n in resolved
        )
        for n in resolved:
            if isinstance(n, PlaylistItem):
                self._measure(n.speech)  # a URL naming a speech file
        with self._lock:
            pl = self._playlists.get(name)
            old = len(pl.items) if pl else 0
            self._check_room(name, old, count if replacing else old + count)
            lists = [p.items for p in self._playlists.values()]
            saved = self._speech_bytes({it.speech for li in lists for it in li})
            kept = {
                it.speech
                for p in self._playlists.values()
                if not (replacing and p.name == name)
                for it in p.items
            }
        kept |= {n.speech for n in resolved if isinstance(n, PlaylistItem)}
        for i, n in enumerate(resolved):
            if not isinstance(n, PlaylistItem) and n[0] == "text":
                limit = self._speech_limit_mb
                if limit is not None and self._speech_bytes(kept) >= limit << 20:
                    raise self._speech_refusal(wheres[i])
                break
        return self._build_items(resolved, wheres, kept, saved)

    # ---- playlist CRUD -----------------------------------------------------

    def create(self, name: str, voice: Optional[str] = None) -> Playlist:
        """Create an empty playlist. `voice` is what its spoken items are made
        with unless they name their own."""
        name = self._validate_name(name)
        if voice is not None and not isinstance(voice, str):
            raise PlaylistError("voice must be a string")
        chosen = (voice or "").strip()
        voice = self._voice_for(chosen, None) if chosen else None
        with self._lock:
            if name in self._playlists:
                raise PlaylistError(
                    f"Playlist {name!r} already exists: see it with playlist_get, add to it "
                    "with playlist_add, empty it with playlist_clear, or remove it with "
                    "playlist_delete"
                )
            self._check_room(name, 0, 0)
            pl = Playlist(name=name, voice=voice)
            self._playlists[name] = pl
        self._changed()
        return pl

    def delete(self, name: str) -> None:
        name = self._validate_name(name)
        with self._lock:
            if name not in self._playlists:
                raise PlaylistError(f"No playlist named {name!r}")
            # If any session is playing this playlist, stop it first.
            stopped = [
                sess for sess in self._sessions.values() if sess.playlist_name == name
            ]
            for sess in stopped:
                self._signal_stop(sess)
            del self._playlists[name]
        self._changed()
        for sess in stopped:
            self._end_activity(sess)

    def clear(self, name: str) -> Playlist:
        name = self._validate_name(name)
        pl = self._get_playlist(name)
        with self._lock:
            pl.items.clear()
        self._changed()
        return pl

    def _voice_for(
        self, chosen: str, inherited: Optional[str], where: str = ""
    ) -> Optional[str]:
        """The id of the voice to speak in (see `resolve_voice`)."""
        if self._resolve_voice is None:
            if chosen:
                raise PlaylistError(f"{where}voices are unavailable: none are configured")
            return None
        try:
            return self._resolve_voice(chosen or None, inherited)
        except ValueError as e:
            raise PlaylistError(f"{where}{e}") from e

    def _normalize_item(
        self, raw: dict, *, where: str = "", inherited: Optional[str] = None
    ) -> "PlaylistItem | tuple":
        """Validate the shape of one add request. Returns a ready URL
        `PlaylistItem`, or a pending `(source, value, title)` for a file or
        album item and `("text", text, title, voice_id)` for a voice item.
        `where` is an error-message prefix (`items[i]: `); `inherited` is the
        playlist's voice.
        """
        for label in (*_SOURCES, "title", "voice"):
            val = raw.get(label)
            if val is not None and not isinstance(val, str):
                raise PlaylistError(f"{where}{label} must be a string")
        title = raw.get("title")
        given = {k: raw[k] for k in _SOURCES if raw.get(k) is not None and raw[k].strip()}
        if len(given) > 1:
            raise PlaylistError(
                f"{where}give exactly one of {_SOURCE_NAMES}, not "
                + " and ".join(repr(k) for k in given)
            )
        if not given:
            raise PlaylistError(f"{where}needs a non-empty {_SOURCE_NAMES}")
        (source, value), = given.items()
        voice = (raw.get("voice") or "").strip()
        if voice and source != "text":
            raise PlaylistError(f"{where}'voice' only goes with 'text'")
        if source == "url":
            url = value.strip()
            try:
                validate_http_url(url)
            except ValueError as e:
                raise PlaylistError(f"{where}{e}")
            try:
                known = self._audio.identify(url) if self._audio else None
            except ValueError as e:
                raise PlaylistError(f"{where}{e}")
            if known is None:
                return PlaylistItem(url=url, title=title)
            kind, path = known
            if kind == "speech":
                return PlaylistItem(url=url, title=title, speech=path.name)
            source, value = "file", str(path)  # saved as the song it is
        if source == "text":
            text = value.strip()
            if len(text) > MAX_VOICE_TEXT_CHARS:
                raise PlaylistError(
                    f"{where}text is {len(text)} chars; max is {MAX_VOICE_TEXT_CHARS} "
                    "(use `say` for long-form narration)"
                )
            if self._synthesize_voice is None:
                raise PlaylistError(
                    f"{where}voice items are unavailable: no speech synthesizer is configured"
                )
            return ("text", text, title, self._voice_for(voice, inherited, where))
        if self._library is None or self._register_file is None:
            raise PlaylistError(
                f"{where}library items are unavailable: no music library is configured"
            )
        if source == "album":
            if title:
                raise PlaylistError(f"{where}'title' cannot be used with 'album'")
            return ("album", value.strip(), None)
        return ("file", value, title)  # not stripped: it is a file name

    def _resolve_songs(self, normalized: list, wheres: list[str]) -> list:
        """Replace each pending file or album entry by `("songs", [Song], title)`.

        Reads only; the whole call is refused before anything is synthesized
        or registered. All albums are looked up in one library call, so they
        share its wait and rescan.
        """
        out = list(normalized)
        for i, n in enumerate(normalized):
            if not isinstance(n, PlaylistItem) and n[0] == "file":
                try:
                    out[i] = ("songs", [self._library.song(n[1])], n[2])
                except LibraryError as e:
                    raise PlaylistError(f"{wheres[i]}{e}") from e
        wanted = {
            i: n[1]
            for i, n in enumerate(normalized)
            if not isinstance(n, PlaylistItem) and n[0] == "album"
        }
        if wanted:
            try:
                albums = self._library.get_albums(list(wanted.values()))
            except LibraryError as e:
                i = next((i for i, a in wanted.items() if a == e.album_id), min(wanted))
                raise PlaylistError(f"{wheres[i]}album {wanted[i]!r}: {e}") from e
            for i, album_id in wanted.items():
                out[i] = ("songs", list(albums[album_id].songs), None)
        total = 0
        for i, n in enumerate(out):
            if not isinstance(n, PlaylistItem) and n[0] == "songs":
                total += len(n[1])
                if total > MAX_SONGS_PER_ADD:
                    raise PlaylistError(
                        f"{wheres[i]}one call adds at most {MAX_SONGS_PER_ADD} songs; "
                        "split it into several calls"
                    )
        return out

    def _build_items(
        self, resolved: list, wheres: list[str], kept: set, saved: int
    ) -> list["PlaylistItem"]:
        """Turn validated entries into items (outside the lock), in order:
        all speech is synthesized first, then songs are registered, so a
        synthesis failure registers nothing. An album yields several items,
        and every call yields new objects (the worker compares identity).

        Synthesis stops at the first file that takes the speech of `kept` and
        the new items over the limit and over `saved`, what is saved now."""
        voices: dict[int, PlaylistItem] = {}
        for i, n in enumerate(resolved):
            if isinstance(n, PlaylistItem) or n[0] != "text":
                continue
            _, text, title, voice = n
            try:
                url = self._synthesize_voice(text, voice)
            except Exception as e:
                raise PlaylistError(f"{wheres[i]}voice synthesis failed: {e}") from e
            speech = None
            if is_mcp_hosted(url, self._host_ip, self._audio_port):
                speech = unquote(urlparse(url).path.lstrip("/"))
            voices[i] = PlaylistItem(
                url=url,
                title=title or f"DJ: {text[:40]}",
                text=text,
                speech=speech,
                voice=voice,
            )
            self._measure(speech)
            kept.add(speech)
            total = self._speech_bytes(kept)
            if total > saved and self._speech_over(total):
                raise self._speech_refusal(wheres[i])

        out: list[PlaylistItem] = []
        for i, n in enumerate(resolved):
            if isinstance(n, PlaylistItem):
                out.append(n)
            elif i in voices:
                out.append(voices[i])
            else:
                _, songs, title = n
                out.extend(self._song_item(song, title, wheres[i]) for song in songs)
        return out

    def _song_item(self, song: Song, title: Optional[str], where: str) -> "PlaylistItem":
        try:
            url = self._register_file(song.file)
        except (OSError, ValueError) as e:
            raise PlaylistError(f"{where}{e}") from e
        return PlaylistItem(
            url=url,
            title=title or song.title,
            artist=song.artist,
            album=song.album,
            duration=None if song.duration is None else round(song.duration, 1),
            file=song.path,
        )

    def _append(self, pl: "Playlist", normalized: list, wheres: list[str]) -> "Playlist":
        built = self._build_within_limits(pl.name, normalized, wheres, replacing=False)
        with self._lock:
            self._check_commit(pl.name, pl.items + built)
            pl.items.extend(built)
        self._changed()
        return pl

    def add(
        self,
        name: str,
        url: Optional[str] = None,
        *,
        text: Optional[str] = None,
        title: Optional[str] = None,
        file: Optional[str] = None,
        album: Optional[str] = None,
        voice: Optional[str] = None,
    ) -> Playlist:
        """Append a track (`url` or `file`), an `album`'s songs, or a voice
        item (`text`) — exactly one."""
        pl = self._get_playlist(self._validate_name(name))
        raw = {
            "url": url,
            "text": text,
            "title": title,
            "file": file,
            "album": album,
            "voice": voice,
        }
        return self._append(pl, [self._normalize_item(raw, inherited=pl.voice)], [""])

    def add_many(self, name: str, items: list[dict]) -> Playlist:
        """Bulk-add. Each dict has exactly one of `url` / `text` / `file` /
        `album`; `title` is optional (not with `album`), `voice` only with
        `text`. Every item is checked
        before anything is synthesized or registered; the playlist is
        unchanged if anything fails."""
        pl = self._get_playlist(self._validate_name(name))
        return self._append(pl, *self._normalize_items(items, pl.voice))

    def replace(self, name: str, items: list[dict]) -> Playlist:
        """Set a playlist's whole contents in one step, creating it if absent.

        Takes `add_many`'s items. Everything is built first, so a failure
        leaves the old contents (or no playlist), and two callers cannot
        interleave. A running worker sees the new items."""
        name = self._validate_name(name)
        with self._lock:
            old = self._playlists.get(name)
        normalized, wheres = self._normalize_items(items, old.voice if old else None)
        built = self._build_within_limits(name, normalized, wheres, replacing=True)
        with self._lock:
            self._check_commit(name, built)
            pl = self._playlists.setdefault(name, Playlist(name=name))
            pl.items[:] = built  # in place: a worker holds this object
        self._changed()
        return pl

    def _normalize_items(
        self, items: list[dict], inherited: Optional[str]
    ) -> tuple[list, list[str]]:
        normalized, wheres = [], []
        for i, raw in enumerate(items):
            if not isinstance(raw, dict):
                raise PlaylistError(f"items[{i}] must be an object")
            wheres.append(f"items[{i}]: ")
            normalized.append(
                self._normalize_item(raw, where=wheres[i], inherited=inherited)
            )
        return normalized, wheres

    def remove(self, name: str, index: int) -> Playlist:
        pl = self._get_playlist(self._validate_name(name))
        with self._lock:
            if not 0 <= index < len(pl.items):
                raise PlaylistError(
                    f"index {index} out of range (playlist has {len(pl.items)} items)"
                )
            pl.items.pop(index)
        self._changed()
        return pl

    def get(self, name: str) -> Playlist:
        return self._get_playlist(self._validate_name(name))

    def list_all(self) -> list[dict]:
        with self._lock:
            return [
                {"name": pl.name, "count": len(pl.items)}
                for pl in sorted(self._playlists.values(), key=lambda p: p.name)
            ]

    # ---- playback ----------------------------------------------------------

    def check_playable(self, name: str, start_index: int = 0) -> None:
        """Raise `PlaylistError` unless `play` could start this playlist now."""
        pl = self._get_playlist(self._validate_name(name))
        with self._lock:
            count = len(pl.items)
        if not count:
            raise PlaylistError(f"Playlist {pl.name!r} is empty")
        if not 0 <= start_index < count:
            raise PlaylistError(
                f"start_index {start_index} out of range (0..{count - 1})"
            )

    def play(
        self,
        speaker_name: str,
        playlist_name: str,
        shuffle: bool = False,
        start_index: int = 0,
        *,
        speaker: Optional[SoCo] = None,
        seq: Optional[int] = None,
    ) -> dict:
        """Start a playlist. `speaker`, if the caller already resolved it,
        saves resolving `speaker_name` (which may discover). `seq` is the
        caller's arrival number, if it has claimed its speakers already.

        Returns `replaced: true` without starting if a newer `stop`, `pause`
        or music request has claimed the group."""
        claimed = seq is not None
        if seq is None:
            seq = self._activities.next_seq()
        playlist_name = self._validate_name(playlist_name)
        pl = self._get_playlist(playlist_name)
        if not pl.items:
            raise PlaylistError(f"Playlist {playlist_name!r} is empty")
        if speaker is None:
            speaker, _ = self._resolve_coordinator(speaker_name)
        if not claimed:
            self._activities.claim([speaker.uid], seq, MUSIC_REQUEST)

        with self._control:
            # One snapshot: the contents can be replaced at any moment.
            with self._lock:
                items = list(pl.items)
            if not items:
                raise PlaylistError(f"Playlist {playlist_name!r} is empty")
            if not 0 <= start_index < len(items):
                raise PlaylistError(
                    f"start_index {start_index} out of range (0..{len(items) - 1})"
                )
            args = (speaker, pl, items, playlist_name, shuffle, start_index)

            # Route: classify URLs only when we have a known host/port.
            # - any MCP-hosted URL → worker engine (audio server must stay reachable)
            # - all-external       → native Sonos queue (survives MCP restarts)
            # - no host/port       → worker engine (safe conservative fallback;
            #                        can't classify without coordinates)
            urls = [item.url for item in items]
            if not self._host_ip or not self._audio_port:
                engine = self._play_via_worker
            elif any_mcp_hosted(urls, self._host_ip, self._audio_port):
                log.debug(
                    "playlist %r: MCP-hosted URL detected — using worker engine",
                    playlist_name,
                )
                engine = self._play_via_worker
            else:
                engine = self._play_via_queue

            uid = speaker.uid
            members = {uid, *group_member_uids_of(speaker)}
            recovering = self._activities.on(uid)
            if recovering and recovering.recovering:
                # Fails here, leaving that music to come back.
                speaker.get_current_transport_info()
            if self._activities.superseded(members, seq):
                return self._replaced(speaker, playlist_name)
            # Registered before the first command; ends whatever shares a speaker.
            activity = self._activities.start(
                "worker" if engine == self._play_via_worker else "queue",
                uid,
                members,
                seq,
                speaker=speaker,
            )
            activity.formed = True
            try:
                return engine(*args, activity)
            except Exception:
                self._activities.end(activity)
                raise

    @staticmethod
    def _replaced(speaker: SoCo, playlist_name: str) -> dict:
        return {
            "started": False,
            "replaced": True,
            "playlist": playlist_name,
            "speaker": speaker.player_name,
        }

    def _play_via_worker(
        self,
        speaker: SoCo,
        pl: "Playlist",
        items: list,
        playlist_name: str,
        shuffle: bool,
        start_index: int,
        activity: Activity,
    ) -> dict:
        """Worker-thread engine path (MCP-hosted / voice / fallback).

        The caller holds the control lock, so a replaced worker cannot be in
        the middle of a command, and sends no more: it is not joined."""
        # Captured before `self._lock`: reading a name can poll topology.
        uid, speaker_name = speaker.uid, speaker.player_name
        names = {uid: speaker_name, **self._names_of(speaker)}
        try:
            before = (
                unquote(speaker.get_current_track_info().get("uri") or ""),
                unquote(current_uri(speaker)),
            )
        except Exception as e:
            log.warning("could not note what %r is on: %s", speaker_name, e)
            before = None
        with self._lock:
            # Stop any pre-existing session on this speaker.
            prev = self._sessions.get(uid)
            if prev:
                self._signal_stop(prev)

            # Build the whole session — play order included — under the same
            # lock that registers it, so the worker can never see a
            # half-initialized session (DD-5).
            start_item = items[start_index]
            if shuffle:
                rest = items[:start_index] + items[start_index + 1:]
                random.shuffle(rest)
                order = [start_item] + rest
                cur_index = 0  # index into `order`, not the playlist
            else:
                order = items
                cur_index = start_index
            session = PlaybackSession(
                playlist_name=playlist_name,
                speaker_uid=uid,
                speaker_name=speaker_name,
                current_index=cur_index,
                shuffle=shuffle,
                order=order,
                scheduled_ids={id(it) for it in order},
                current_item=start_item,
                activity=activity,
                speaker=speaker,
                good=self._clock(),
                alive_at=self.wall(),
                names=names,
                before=before,
            )
            activity.data = session
            self._sessions[uid] = session
            first_item = start_item
            total_items = len(items)

        self._saving()
        self._start_worker(session, pl)

        return {
            "started": True,
            "playlist": playlist_name,
            "speaker": speaker_name,
            "total_items": total_items,
            "start_index": start_index,
            "shuffle": shuffle,
            "first_item": first_item.to_dict(),
            "engine": "worker",
        }

    def _start_worker(self, session: PlaybackSession, pl: "Playlist") -> None:
        session.thread = threading.Thread(
            target=self._worker,
            args=(session, pl),
            name=f"playlist-{session.playlist_name}@{session.speaker_name}",
            daemon=True,
        )
        session.thread.start()

    @staticmethod
    def _names_of(speaker: SoCo) -> dict:
        """UID -> name for `speaker`'s group, as far as it can be read."""
        try:
            with topology_lock:
                return {m.uid: m.player_name for m in speaker.group.members}
        except Exception:
            return {}

    def _play_via_queue(
        self,
        speaker: SoCo,
        pl: "Playlist",
        playlist_items: list,
        playlist_name: str,
        shuffle: bool,
        start_index: int,
        activity: Activity,
    ) -> dict:
        """Native Sonos queue engine path for all-external playlists.

        DD-D: evict any live worker session BEFORE touching the queue. The
        caller holds the control lock and the session is deregistered here,
        so its worker sends no more commands.
        """
        uid, speaker_name = speaker.uid, speaker.player_name
        with self._lock:
            prev = self._sessions.pop(uid, None)
            if prev:
                self._signal_stop(prev)

        if prev:
            try:
                command_following(speaker, lambda c: c.stop())
            except Exception:
                pass

        # Build DIDL items per the Leg 1 recipe + DD-E.
        items = []
        for i, item in enumerate(playlist_items):
            # Title: use the playlist item's title; fall back to the filename
            # derived from the URL when the title field is empty.
            title = item.title
            if not title:
                path = urlparse(item.url).path
                title = os.path.basename(path) or f"track-{i + 1}"

            # URL-encode the URI as required by DidlResource (RFC 3986).
            encoded_uri = quote(item.url, safe=":/?=&#@+%")

            resource = DidlResource(
                uri=encoded_uri,
                protocol_info="http-get:*:audio/mpeg:*",
            )
            didl_item = DidlMusicTrack(
                title=title,
                parent_id=QUEUE_PARENT_ID,  # DD-E: must NOT be "-1"
                item_id=f"track-{i}",
                resources=[resource],
            )
            items.append(didl_item)

        # clear_queue and play_from_queue are @only_on_master on real SoCo;
        # add_multiple_to_queue is not (verified in soco/core.py).
        coord = command_following(speaker, lambda c: c.clear_queue())
        coord.add_multiple_to_queue(items)

        # DD-B: SHUFFLE_NOREPEAT intentional — one pass, like worker path.
        # SoCo's "SHUFFLE" mode implies repeat=True (loops forever); we want
        # a single pass through the shuffled order, so SHUFFLE_NOREPEAT is
        # the correct constant here.
        coord.play_mode = "SHUFFLE_NOREPEAT" if shuffle else "NORMAL"

        # A stop or newer request may have arrived while the queue loaded.
        if activity.ended or self._activities.superseded(activity.members, activity.seq):
            return self._replaced(speaker, playlist_name)
        command_following(speaker, lambda c: c.play_from_queue(start_index))

        first_item = playlist_items[start_index]
        return {
            "started": True,
            "playlist": playlist_name,
            "speaker": speaker_name,
            "total_items": len(playlist_items),
            "start_index": start_index,
            "shuffle": shuffle,
            "first_item": first_item.to_dict(),
            "engine": "native_queue",  # DD-C: so Flight 2 can detect engine type
        }

    @staticmethod
    def _live_track_dict(track: dict, speaker_name: str) -> dict:
        """Build the native-queue live-track response dict from a raw
        ``get_current_track_info()`` result.

        Used by ``next_track``, ``previous_track``, and ``status`` (no-session
        paths) to avoid triplicated dict construction.

        Key defaults use ``""`` (empty string) throughout — deliberately
        different from ``controller._track_state``, which uses ``.get(key)``
        (→ ``None``) and carries a ``state`` key but neither ``engine``,
        ``speaker``, nor ``playlist_position``.  The two readers serve
        different consumers; do not merge them into a shared base.
        """
        return {
            "engine": "native_queue",
            "speaker": speaker_name,
            "title": track.get("title", ""),
            "artist": track.get("artist", ""),
            "album": track.get("album", ""),
            "position": track.get("position", ""),
            "duration": track.get("duration", ""),
            "uri": track.get("uri", ""),
            "playlist_position": track.get("playlist_position", ""),
        }

    @saves
    @names_speaker
    def next_track(self, speaker_name: str) -> dict:
        return self._skip_by_name(speaker_name, "next")

    @saves
    @names_speaker
    def previous_track(self, speaker_name: str) -> dict:
        return self._skip_by_name(speaker_name, "previous")

    def overtaken(self, speaker: SoCo, seq: int) -> tuple[SoCo, bool]:
        """`speaker`'s coordinator, and whether a `stop`, `pause` or music
        request numbered after `seq` has the group. The caller holds the
        control lock, and on True sends nothing."""
        coord = coordinator_of(speaker)
        uids = {speaker.uid, coord.uid, *group_member_uids_of(coord)}
        return coord, self._activities.superseded(
            uids, seq
        ) or self._activities.newer_than(coord.uid, seq)

    def _skip_by_name(self, speaker_name: str, signal: str) -> dict:
        seq = self._activities.next_seq()
        speaker, _ = self._resolve_coordinator(speaker_name)
        with self._control:
            coord, overtaken = self.overtaken(speaker, seq)
            if overtaken:
                sess = self._session_for(speaker, coord)
                return {
                    "engine": "worker" if sess else "native_queue",
                    "speaker": speaker.player_name,
                    **(sess.to_dict() if sess else {}),
                    "replaced": True,
                }
            coord, sess = self.skip(speaker, signal)
        if sess is not None:
            return {"engine": "worker", "signaled": signal, **sess.to_dict()}
        try:
            track = coord.get_current_track_info()
        except Exception:
            track = {}  # the command went through; only the read-back failed
        return self._live_track_dict(track, speaker.player_name)

    @saves
    @names_speaker
    def stop(self, speaker_name: str) -> dict:
        seq = self._activities.next_seq()
        speaker, _ = self._resolve_coordinator(speaker_name)
        _, sess, replaced = self.halt(speaker, "stop", seq)
        result = {
            "engine": "worker" if sess else "native_queue",
            "stopped": not replaced,
            "speaker": speaker.player_name,
            **(sess.to_dict() if sess else {}),
        }
        if replaced:
            result["replaced"] = True
        return result

    # The transport paths, shared by the playlist tools and the controller's.

    def halt(
        self, speaker: SoCo, kind: str, seq: int
    ) -> tuple[SoCo, Optional[PlaybackSession], bool]:
        """Verified `stop` or `pause`. Returns the coordinator, the worker
        session it found, and whether newer music made it do nothing.

        Older activities are cancelled first, without the control lock, so a
        starter or worker holding it sees that at its next command. Only what
        is older than `seq` is touched."""
        uid = speaker.uid
        self._forget_departed(speaker, uid)
        uids = self._activities.members_with(uid)
        sess = self._session_for(speaker, coordinator_of(speaker))
        waiting = self._waiting_for(speaker)
        for activity in waiting:
            uids |= activity.members
        # A refused pause gives a pending `resume` back too.
        wanted = [a for a in self._activities.live(MUSIC) if a.unsent_resume]
        paused = self._claim_halt(uids, kind, seq)
        for activity in waiting:
            if kind == "stop":
                self._signal_stop(activity.data)
            else:
                activity.unsent_pause = True
                self._saving()
        with self._control:
            coord = coordinator_of(speaker)
            uids |= {coord.uid, *group_member_uids_of(coord)}
            sess = self._session_for(speaker, coord) or sess
            paused += self._claim_halt(uids, kind, seq)
            if self._activities.newer_than(coord.uid, seq):
                return coord, None, True
            speech = self._activities.on(coord.uid, ANNOUNCEMENT)
            if speech and speech.seq > seq:
                # Its turn began while this waited for the lock: it ends too,
                # and nothing comes back. No new claim, which would also beat
                # music sent after this call.
                self._activities.cancel(uids, speech.seq + 1)
            if sess and kind == "stop":
                self._signal_stop(sess)
                self._end_activity(sess)
            try:
                coord, state = self._quiet(speaker, kind)
            except Exception as e:
                if not unreachable(e):
                    for activity in paused:  # it did not pause after all
                        activity.unsent_resume = activity in wanted
                        self._activities.undo_pause(activity)
                elif kind == "pause":
                    self._hold_unsent_pause(speaker, coord)
                raise
            if sess and kind == "pause" and state == "PAUSED_PLAYBACK":
                sess.paused_seen = True
        return coord, sess, False

    def _forget_departed(self, speaker: SoCo, uid: str) -> None:
        """Drop `uid` from formed activities whose group it has left (a regroup
        in the Sonos app), so that halting it leaves them alone."""
        others = [
            a for a in self._activities.containing(uid)
            if a.formed and a.speaker is not None and a.owner != uid
        ]
        if others:
            clear_zgs_cache([speaker])
        for activity in others:
            try:
                with topology_lock:
                    members = [m.uid for m in activity.speaker.group.members]
            except Exception:
                continue  # unreadable: keep them, and do not stop the halt
            if uid not in members:
                self._activities.set_members(activity, members)

    def _waiting_for(self, speaker: SoCo) -> list[Activity]:
        """Restored music whose speaker is not found yet and was saved under
        `speaker`'s name: the name may mean another speaker by now."""
        try:
            name = speaker.player_name.casefold()
        except Exception:
            return []
        return [
            activity
            for activity in self._activities.live(MUSIC)
            if activity.recovering
            and isinstance(activity.speaker, Placeholder)
            and activity.owner != speaker.uid
            and activity.speaker.player_name.casefold() == name
        ]

    def _hold_unsent_pause(self, speaker: SoCo, coord: SoCo) -> None:
        """A `pause` that could not be sent stays in force: the music recovers
        as paused. The caller holds the control lock."""
        activity = self._music_on(speaker, coord)
        if activity:
            self.recover(activity)
            activity.unsent_pause = True
            self._saving()

    def _claim_halt(self, uids: set, kind: str, seq: int) -> list[Activity]:
        """Returns the activities this paused."""
        self._activities.claim(uids, seq, HALT)
        if kind == "pause":
            return self._activities.pause(uids, seq)
        self._activities.cancel(uids, seq)
        return []

    def _quiet(self, speaker: SoCo, kind: str) -> tuple[SoCo, str]:
        """Send `stop` or `pause` and read the coordinator until it is not
        playing. An already stopped speaker is a success. The caller holds the
        control lock."""
        for attempt in (1, 2):
            refusal = None
            try:
                coord = command_following(speaker, lambda c: getattr(c, kind)())
            except GroupingError:
                raise
            except Exception as e:
                if unreachable(e):
                    raise
                refusal = e
                coord = coordinator_of(speaker)
            for _ in range(VERIFY_READS):
                state = coord.get_current_transport_info().get(
                    "current_transport_state"
                )
                if state not in _AUDIBLE:
                    return coord, state
                if refusal is not None:
                    break  # it said no; waiting will not change that
                self._sleep(VERIFY_INTERVAL_SECONDS)
            if attempt == 1:
                clear_zgs_cache([speaker])  # resync before the one retry
        name = speaker.player_name
        if kind == "pause":
            why = f" ({refusal})" if refusal else ""
            raise PlaybackError(
                f"{name!r} is still playing: this source did not pause{why}. "
                "Use stop instead."
            ) from refusal
        why = f": {refusal}" if refusal else ""
        raise PlaybackError(f"{name!r} is still playing after stop{why}") from refusal

    def resume(self, speaker: SoCo) -> tuple[SoCo, Optional[PlaybackSession]]:
        """Resume the paused music on `speaker`'s group. A speaker that
        refuses raises."""
        with self._control:
            coord = coordinator_of(speaker)
            self.refuse_during_announcement(speaker, coord)
            sess = self._session_for(speaker, coord)
            activity = sess.activity if sess else self._music_on(speaker, coord)
            if activity and activity.recovering:
                if sess:
                    sess.good = self._clock()
                    sess.alive_at = self.wall()
                    activity.unsent_resume = True
                self._activities.resume_held(activity)  # recovery plays it
                return coord, sess
            if sess is None:
                # Speech may be there though it was never noted (recovering).
                if (
                    activity
                    and (activity.displaced or self.on_speech(coord))
                    and self.reload(activity)
                ):
                    coord = coordinator_of(speaker)
                else:
                    try:
                        coord = command_following(speaker, lambda c: c.play())
                    except SoCoException as e:
                        if activity or unreachable(e):
                            raise
                        # A stream started before a restart is no longer known.
                        raise PlaybackError(
                            f"{speaker.player_name!r} refused to resume ({e}); "
                            "if it was playing radio, play it again"
                        ) from e
                if activity:
                    self._activities.unpause(activity)
                return coord, None
            state = coord.get_current_transport_info().get("current_transport_state")
            was_paused = activity is not None and self._activities.unpause(activity)
            displaced = activity is not None and activity.displaced
            if activity:
                activity.displaced = False
            if state == "PAUSED_PLAYBACK" and not displaced:
                sess.resume = None  # the speaker has its own place
                coord = command_following(speaker, lambda c: c.play())
            elif was_paused:
                # Paused between songs, or the speaker no longer holds the song.
                sess.resume_event.set()
        return coord, sess

    def skip(self, speaker: SoCo, signal: str) -> tuple[SoCo, Optional[PlaybackSession]]:
        """`next` or `previous`: signal the worker session, or with none,
        command the coordinator. A command the speaker refuses raises."""
        with self._control:
            coord = coordinator_of(speaker)
            self.refuse_during_announcement(speaker, coord)
            sess = self._session_for(speaker, coord)
            activity = sess.activity if sess else self._music_on(speaker, coord)
            # Fails before anything changes if the speaker cannot be reached.
            coord.get_current_transport_info()
            if activity:
                activity.resume_at = None  # another song is wanted
            if sess:
                sess.resume = None
            if sess is None:
                if activity and activity.displaced:
                    self.reload(activity)
                coord = command_following(speaker, lambda c: getattr(c, signal)())
            else:
                (sess.skip_event if signal == "next" else sess.back_event).set()
            if activity:
                if activity.recovering:
                    self._activities.resume_held(activity)
                else:
                    self._activities.unpause(activity)
        return coord, sess

    def on_speech(self, speaker: SoCo) -> bool:
        return self._is_speech(speaker.get_current_track_info().get("uri") or "")

    def reload(self, activity: Activity) -> bool:
        """Load paused music that speech displaced, a native queue or a clip,
        at its old position. The caller holds the control lock."""
        data = activity.data or {}
        if activity.kind == "queue" and data.get("position_in_queue"):
            play_queue_at(activity.speaker, *data["position_in_queue"])
        elif activity.kind == "clip":
            play_at(activity.speaker, data["url"], data["title"], activity.resume_at)
        else:
            return False
        activity.displaced = False
        return True

    def _music_on(self, speaker: SoCo, coord: SoCo) -> Optional[Activity]:
        uid, coord_uid = speaker.uid, coord.uid
        return self._activities.on(uid) or self._activities.on(coord_uid)

    def refuse_during_announcement(self, speaker: SoCo, coord: SoCo) -> None:
        for uid in (speaker.uid, coord.uid):
            music = self._activities.on(uid)
            # Held for speech between two announcements counts too.
            if self._activities.on(uid, ANNOUNCEMENT) or (music and music.speech_held):
                raise AnnouncementPlaying(
                    f"an announcement is playing on {speaker.player_name!r}; "
                    "try again when it ends, or stop it"
                )

    @names_speaker
    def status(self, speaker_name: str) -> dict:
        speaker, coord = self._resolve_coordinator(speaker_name)
        sess = self._session_for(speaker, coord)
        if not sess:
            # No worker session — read live coordinator state.
            try:
                transport = coord.get_current_transport_info()
                state = transport.get("current_transport_state", "STOPPED")
                track = coord.get_current_track_info()
            except Exception as e:
                if unreachable(e):
                    raise
                return {"running": False, "engine": "native_queue", "speaker": speaker.player_name}
            # Early-return guard stays here, before the helper call, so the
            # helper never has to reason about stopped/empty states.
            if state in ("STOPPED", "") or not track.get("uri"):
                return {"running": False, "engine": "native_queue", "speaker": speaker.player_name}
            return {**self._live_track_dict(track, speaker.player_name), "state": state}
        info = {"engine": "worker", **sess.to_dict()}
        activity = sess.activity
        if activity and activity.recovering:
            info["recovering"] = True
        if activity and (
            activity.paused_underneath if activity.recovering else activity.state == PAUSED
        ):
            info["paused"] = True
        with self._lock:
            pl = self._playlists.get(sess.playlist_name)
            cur = sess.current_item
            pidx = -1
            if pl is not None and cur is not None:
                for i, it in enumerate(pl.items):
                    if it is cur:
                        pidx = i
                        break
        if cur is not None:
            info["current_item"] = cur.to_dict()
        info["current_playlist_index"] = pidx
        return info

    # ---- worker ------------------------------------------------------------

    def _worker(
        self,
        session: PlaybackSession,
        playlist: Playlist,
    ) -> None:
        """Background thread: play `session.order` until done or interrupted.

        Items are scheduled by object identity (DD-5): when the worker
        reaches the end of `order` it extends it with any items appended to
        the playlist since, otherwise it deregisters and exits — atomically,
        under `self._lock`, so an append lands either before the check
        (played once) or after the session is gone (needs `playlist_play`).

        Each command goes to the speaker's current group coordinator, so the
        playlist follows the speaker even if grouping changes mid-playback. A
        speaker that cannot be reached holds the music as recovering
        (`_recover`). Every command is sent under the control lock, and only
        while this session is still the registered one and its activity is
        live and not held. A paused playlist never starts a song.
        """
        log.info(
            "playlist worker started: %s on %s (%d items)",
            session.playlist_name,
            session.speaker_name,
            len(session.order),
        )
        try:
            while not self._over(session):
                if session.current_index < 0:
                    session.current_index = 0
                # One locked block per iteration. It must not call any helper
                # that takes self._lock (non-reentrant): only touch
                # playlist.items, the session, and self._sessions directly.
                finished = False
                with self._lock:
                    while True:
                        order = session.order
                        if session.current_index >= len(order):
                            new = [
                                it for it in playlist.items
                                if id(it) not in session.scheduled_ids
                            ]
                            if not new:
                                cur = self._sessions.get(session.speaker_uid)
                                if cur is session:
                                    self._sessions.pop(session.speaker_uid, None)
                                finished = True
                                break
                            order.extend(new)
                            session.scheduled_ids.update(id(it) for it in new)
                        item = order[session.current_index]
                        if not any(x is item for x in playlist.items):
                            session.current_index += 1  # removed/cleared: skip
                            continue
                        if item is not session.current_item:
                            session.current_item = item
                            session.seen = session.window = session.resume = None
                        break
                if not finished:
                    self._saving()
                if finished:
                    log.info(
                        "playlist %r finished on %s",
                        session.playlist_name,
                        session.speaker_name,
                    )
                    break

                waited = self._wait_while_paused(session)
                if self._over(session):
                    break
                activity = session.activity
                speaker = session.home or session.speaker
                coord, followed = None, False
                if activity and activity.recovering:
                    # A skip asked for meanwhile is applied in there.
                    outcome, coord = self._recover(session, playlist, item)
                    if outcome == "end":
                        break
                    if outcome == "next":
                        session.current_index += 1
                    elif outcome == "previous":
                        session.current_index = self._previous_index(session, playlist)
                        session.seen = None
                    if outcome != "follow":
                        continue
                    speaker = session.home or session.speaker  # found meanwhile
                    followed = True
                elif waited:
                    # `next` asks for the song about to start anyway; the
                    # playlist may have changed, so choose the item again.
                    if session.back_event.is_set():
                        session.back_event.clear()
                        session.current_index = self._previous_index(session, playlist)
                    session.skip_event.clear()
                    session.good = self._clock()
                    continue
                elif not self._playable(item):
                    log.warning(
                        "playlist %r: %r is unavailable — skipping",
                        session.playlist_name,
                        item.title,
                    )
                    session.current_index += 1
                    continue
                else:
                    # So that a crash just after finds a song the record knows.
                    self.wait_saved(SEND_SAVE_SECONDS)
                    try:
                        coord = self._start_item(session, speaker, item)
                    except Exception as e:
                        if unreachable(e):
                            self._lost(session)
                            continue
                        log.warning(
                            "playlist %r: failed to play %s — skipping (%s)",
                            session.playlist_name,
                            item.url,
                            e,
                        )
                        session.current_index += 1
                        continue
                    if coord is None:
                        if self._over(session):
                            break
                        continue  # paused just now: wait again

                advance = self._watch_item(
                    session, playlist, speaker, coord, item, followed=followed
                )
                if advance is None:
                    break
                session.current_index += advance
        except Exception:
            log.exception("playlist worker crashed")
        finally:
            log.info(
                "playlist worker exited: %s on %s",
                session.playlist_name,
                session.speaker_name,
            )
            with self._lock:
                # Only clear if this session is still the registered one
                # — a fresh play() may have replaced us already.
                cur = self._sessions.get(session.speaker_uid)
                if cur is session:
                    self._sessions.pop(session.speaker_uid, None)
            self._end_activity(session)

    @staticmethod
    def _over(session: PlaybackSession) -> bool:
        return session.stop_event.is_set() or bool(
            session.activity and session.activity.ended
        )

    def _wait_while_paused(self, session: PlaybackSession) -> bool:
        """Hold the next song while the activity is paused or held, unless
        only recovery holds it. Returns whether it had to wait."""
        waited = False
        activity = session.activity
        last = self._clock()
        while not self._over(session):
            if not activity or activity.only_recovering:
                break
            if activity.state not in (PAUSED, HELD):
                break
            waited = True
            self._iteration_event.set()
            time.sleep(POLL_INTERVAL)
            now = self._clock()
            if activity.recovering:  # held time is no part of the outage
                session.good += now - last
            last = now
        return waited

    def _start_item(
        self, session: PlaybackSession, speaker: SoCo, item: PlaylistItem
    ) -> Optional[SoCo]:
        """Play `item` if the session still may. Returns the coordinator that
        took the command, for the polls, or `None` if nothing was sent.

        A false SoCoSlaveException right after group formation must not skip a
        playable track: `command_following` retries once, and follows a
        speaker that really moved."""
        title = item.title or f"{session.playlist_name} #{session.current_index + 1}"
        with self._control:
            if not self._is_current(session):
                return None
            speaker = session.home or speaker  # moved since it was resolved
            session.resume_event.clear()
            session.paused_seen = False
            coord = command_following(
                speaker, lambda c: c.play_uri(item.url, title=title)
            )
            session.started = item
            session.played = None  # nothing read of this send yet
            session.good = self._clock()
            session.alive_at = self.wall()
            activity = session.activity
            if activity:
                activity.unsent_resume = False
            self._saving()
            resume = session.resume
            if resume and resume[0] is item:
                seek_quietly(coord, resume[1])
            session.resume = None
            return coord

    # ---- recovery ----------------------------------------------------------

    def _lost(self, session: PlaybackSession) -> None:
        """The speaker cannot be reached: hold the playlist's music."""
        session.window = None
        if session.activity:
            self.recover(session.activity)

    def recover(self, activity: Activity) -> None:
        """Hold `activity` as recovering. A playlist's worker takes it from
        there; anything else gets a short-lived thread."""
        if not self._activities.recover(activity):
            return
        log.warning("holding %s music until its speaker answers", activity.kind)
        if activity.kind == "worker":
            return
        if activity.since is None:
            activity.since = self._clock()
        threading.Thread(
            target=self._recover_other, args=(activity,), name="recover", daemon=True
        ).start()

    def _look(self, speaker: SoCo) -> tuple:
        """(transport state, status, track URI, transport URI), from raw reads."""
        transport = speaker.get_current_transport_info()
        return (
            transport.get("current_transport_state"),
            transport.get("current_transport_status"),
            speaker.get_current_track_info().get("uri") or "",
            current_uri(speaker),
        )

    def _is_speech(self, uri: str) -> bool:
        """A speech file on our own audio host (songs are under `/m/`)."""
        return (
            bool(self._host_ip)
            and is_mcp_hosted(uri, self._host_ip, self._audio_port)
            and urlparse(uri).path.count("/") == 1
        )

    def _recover(
        self, session: PlaybackSession, playlist: Playlist, item: PlaylistItem
    ) -> tuple[str, Optional[SoCo]]:
        """Wait for the speaker of recovering music, then act on what it is
        doing. Returns `(outcome, coordinator)`: "end"; "next" or "previous"
        to move in the play order; "again" to choose and wait anew; or
        "follow" the song on the coordinator."""
        activity = session.activity
        failures = 0
        transitioning = answered = None
        while not self._over(session):
            self._iteration_event.set()
            if not activity.only_recovering:
                return "again", None
            with self._lock:
                gone = not any(x is item for x in playlist.items)
            if gone:
                if not session.restored:
                    return "again", None
                log.warning("%r is no longer in its playlist: not resumed", item.title)
                self._activities.end(activity)
                break
            # The outage ends when the speaker first answers.
            if _outage_over(activity, session.good, answered or self._clock()):
                log.warning(
                    "playlist %r: %s was out of reach too long — ending",
                    session.playlist_name,
                    session.speaker_name,
                )
                self._activities.end(activity)
                break
            speaker = session.home or session.speaker
            try:
                if isinstance(speaker, Placeholder):
                    speaker = self._find(session)
                state, _, uri, _ = self._look(speaker)
                answered = answered or self._clock()
                if state == "TRANSITIONING":
                    transitioning = transitioning or self._clock() + TRANSITION_SECONDS
                    if self._clock() < transitioning:
                        self._retry_wait(activity.done, POLL_INTERVAL)
                        continue
                # A voice item is a speech file too: ours, not an announcement.
                songs = (item.url, session.started and session.started.url)
                if session.started is None and session.before:
                    songs += (session.before[0],)  # the old one, not an announcement
                if state == "PLAYING" and uri not in songs and self._is_speech(uri):
                    self._retry_wait(activity.done, POLL_INTERVAL)
                    continue
                if _outage_over(activity, session.good, answered):
                    continue
                # Only when it may be sent: a folder mounted late must not cut
                # off a song the speaker still plays.
                if (uri != item.url or state == "STOPPED") and not self._playable(item):
                    return "next", None
                # The record must name what may be sent.
                self.wait_saved(SEND_SAVE_SECONDS)
                owed = self._owed_speakers(activity)
                with self._control:
                    if activity.only_recovering:
                        return self._act(session, item, speaker, owed)
            except Exception as e:
                if not unreachable(e):
                    log.warning("playlist recovery failed: %s", e)
                answered = transitioning = None
                wait = RETRY_SECONDS[min(failures, len(RETRY_SECONDS) - 1)]
                failures += 1
                self._retry_wait(activity.done, wait)
        return "end", None

    def _find(self, session: PlaybackSession) -> SoCo:
        """The speaker of a restored session, taking the place of its
        placeholder. Raises as an unreachable speaker does."""
        now = self._clock()
        if (
            now - session.good > RECOVERY_SECONDS
            and session.looked is not None
            and now - session.looked < LOOKUP_SECONDS
        ):
            raise requests.ConnectionError("not looked up again yet")
        session.looked = now
        found = self._find_speaker(session.speaker_uid)
        if found is None:
            raise requests.ConnectionError(f"{session.speaker_name!r} was not found")
        name = found.player_name  # may poll: before the locks
        names = self._names_of(found)
        with self._control:
            activity = session.activity
            if not activity.ended:
                with self._lock:
                    session.speaker, session.speaker_name = found, name
                    session.names.update({**names, session.speaker_uid: name})
                self._activities.move(activity, activity.owner, activity.members, found)
        return found

    def _act(
        self, session: PlaybackSession, item: PlaylistItem, speaker: SoCo, owed: dict
    ) -> tuple[str, Optional[SoCo]]:
        """The DD-4 table: read once more and act. The caller holds the control
        lock, and only recovery holds the activity. Raises if the speaker
        cannot be reached, leaving the music held."""
        activity = session.activity
        state, _, uri, on = self._look(speaker)
        previous = session.started if session.started is not item else None
        on_item = unquote(uri) == unquote(item.url)
        audible = state in _AUDIBLE
        # Still on the song before, or the first one never arrived.
        unsent = not on_item and (
            (previous is not None and unquote(uri) == unquote(previous.url))
            # Restored, it could be someone's paused content by now.
            or (
                session.started is None
                and (
                    # Just where it was at the start: nobody took over.
                    (unquote(uri), unquote(on)) == session.before
                    or (state == "STOPPED" if session.restored else state != "PLAYING")
                )
            )
        )
        speech = not on_item and self._is_speech(uri)
        if on.startswith("x-rincon:") or not (on_item or unsent or speech):
            log.warning(
                "playlist %r: %s is on something else (%s, %s, %s) — ending",
                session.playlist_name,
                session.speaker_name,
                state,
                uri,
                on,
            )
            self._activities.end(activity)
            return "end", None
        self._restore_owed(speaker, owed)
        if activity.unsent_pause and audible and not speech:
            if self._send_unsent_pause(speaker, activity):
                state, audible = "PAUSED_PLAYBACK", False
        elif audible and activity.paused_underneath and on_item:
            self._activities.resume_held(activity)  # someone else resumed it
            session.resume = None
        activity.unsent_pause = False

        coord = speaker
        if unsent:
            session.skip_event.clear()  # `next` asks for the song being sent
            coord = self._send_recovered(session, speaker, item)
            if coord is None:
                return "again", None  # paused: it is sent on resume
        else:
            if on_item:
                session.started = item
            back = session.back_event.is_set()
            if back or session.skip_event.is_set():
                session.back_event.clear()
                session.skip_event.clear()
                self._activities.recovered(activity)
                self._worker_stop(session, speaker)
                return ("previous" if back else "next"), None
            resumed = False
            if activity.unsent_resume and state == "PAUSED_PLAYBACK" and on_item:
                try:
                    coord = command_following(speaker, lambda c: c.play())
                    resumed = True
                except Exception as e:
                    if unreachable(e):
                        raise
                    log.warning("could not resume, sending the song again: %s", e)
            if resumed:
                session.resume = None
                self._activities.recovered(activity)
            elif audible and on_item:
                self._seek_if_behind(session, item, speaker)
                self._activities.recovered(activity)
            elif activity.paused_underneath or (
                state == "PAUSED_PLAYBACK" and not activity.unsent_resume
            ):
                if not activity.paused_underneath:  # paused from outside
                    self._activities.pause({activity.owner}, self._activities.next_seq())
                if state != "PAUSED_PLAYBACK" or speech:
                    self._note_resume(session, item)
                    activity.displaced = speech
                    session.paused_seen = False
                self._activities.recovered(activity)
            else:
                left = _remaining(session.seen)
                if (left is not None and left <= STOPPED_EARLY_SECONDS) or (
                    state == "STOPPED" and on_item and self._ran_out(session)
                ):
                    self._activities.recovered(activity)
                    return "next", None
                self._note_resume(session, item)
                coord = self._send_recovered(session, speaker, item)
                if coord is None:
                    return "again", None
        if not activity.paused_underneath:
            activity.displaced = False
        activity.unsent_resume = False
        session.restored = False
        session.good = self._clock()
        session.alive_at = self.wall()
        session.window = session.good + RUN_DRY_SECONDS
        self._saving()
        return "follow", coord

    def _ran_out(self, session: PlaybackSession) -> bool:
        """Whether the song, stopped now, reached its end by itself in a short
        gap since it was last read playing. A stop by someone in that gap near
        the end looks the same, and counts as the end."""
        activity = session.activity
        left = _remaining(session.seen)
        if session.played is None or left is None:
            return False
        when, interruptions = session.played
        elapsed = self._clock() - when
        return (
            elapsed <= ENDED_GAP_SECONDS
            and left - elapsed <= STOPPED_EARLY_SECONDS
            and (not activity or activity.interruptions == interruptions)
        )

    @staticmethod
    def _note_resume(session: PlaybackSession, item: PlaylistItem) -> None:
        position = _position(session.seen)
        if position:
            session.resume = (item, position)

    def _seek_if_behind(
        self, session: PlaybackSession, item: PlaylistItem, speaker: SoCo
    ) -> None:
        """The song arrived but the seek after it did not. Never seek back."""
        resume = session.resume
        if resume and resume[0] is item:
            now = clock_seconds(speaker.get_current_track_info().get("position"))
            if (now or 0) < (clock_seconds(resume[1]) or 0):
                seek_quietly(speaker, resume[1])
        session.resume = None

    def _send_recovered(
        self, session: PlaybackSession, speaker: SoCo, item: PlaylistItem
    ) -> Optional[SoCo]:
        """Release the recovery hold and send `item`, in one hold of the
        control lock. A send that does not get through puts the hold back."""
        activity = session.activity
        self._activities.recovered(activity)
        try:
            return self._start_item(session, speaker, item)
        except Exception as e:
            if not unreachable(e):  # refused: skipped, as a failed start is
                log.warning("playlist recovery: %s refused (%s)", item.url, e)
                session.current_index += 1
                return None
            self.recover(activity)
            raise

    def _recover_other(self, activity: Activity) -> None:
        """Recovery of a queue, stream or clip: the check a playlist gets, then
        the one command still to send, if any."""
        failures = 0
        last = self._clock()
        while not activity.ended:
            now = self._clock()
            if not activity.only_recovering:  # speech or grouping goes first
                if activity.since is not None:  # None: `resume` restarted it
                    activity.since += now - last
                last = now
                self._retry_wait(activity.done, POLL_INTERVAL)
                continue
            last = now
            if activity.since is None:
                activity.since = now
            since = activity.since or now  # `resume` may clear it at any time
            step = None
            try:
                if _outage_over(activity, since, now):
                    log.warning("speaker out of reach too long: ending %s", activity.kind)
                    self._activities.end(activity)
                    return
                speaker = activity.speaker
                state, _, uri, _ = self._look(speaker)
                if state == "PLAYING" and self._is_speech(uri):
                    self._retry_wait(activity.done, POLL_INTERVAL)
                    continue
                owed = self._owed_speakers(activity)
                with self._control:
                    if not activity.only_recovering:
                        continue
                    state, _, uri, on = self._look(speaker)
                    # The clip's queue return arrived, its answer lost.
                    returned = bool(
                        activity.kind == "clip"
                        # Only that step: the queue stays noted while a clip lives.
                        and getattr(activity.step, "returns", False)
                        and activity.data.get("queue")
                        and state in _AUDIBLE
                        and on == f"x-rincon-queue:{speaker.uid}#0"
                    )
                    if on.startswith("x-rincon:") or not (
                        returned or self._is_ours(activity, on, uri)
                    ):
                        log.warning(
                            "%s music taken over (%s, %s, %s): not recovered",
                            activity.kind,
                            state,
                            uri,
                            on,
                        )
                        self._activities.end(activity)
                        return
                    self._restore_owed(speaker, owed)
                    if activity.unsent_pause and state in _AUDIBLE:
                        self._send_unsent_pause(speaker, activity)
                    activity.unsent_pause = False
                    step, activity.step = activity.step, None
                    if step and activity.paused_underneath:
                        # A pause after a `resume` leaves the speaker's own
                        # paused place; other steps were to load the music.
                        if not getattr(step, "resume", False):
                            activity.displaced = True  # `resume` loads it
                        step = None
                    elif step and (
                        returned
                        or state in _AUDIBLE and self._has_arrived(activity, on, uri)
                    ):  # sent, and only the answer was lost
                        activity.displaced = False
                        self._activities.touch(activity)
                        # A `resume` that sent nothing has nothing to follow up:
                        # whoever started it chose the place and play mode.
                        sent = not getattr(step, "resume", False) or step.reloaded
                        if activity.kind == "stream" or not sent:
                            step = None
                        else:
                            step = partial(self._catch_up, activity, speaker, returned)
                            step.returns = returned
                    self._activities.recovered(activity)
                    if step and activity.kind != "stream":
                        step()
                        self._activities.touch(activity)
                if step and activity.kind == "stream":
                    step()  # seconds long: it takes the lock per command
                if not activity.recovering:
                    activity.since = None
                return
            except Exception as e:
                if not unreachable(e):
                    log.warning("could not recover %s: %s", activity.kind, e)
                    if step:
                        self._activities.end(activity)
                        return
                elif step:
                    if not self._activities.recover(activity):
                        return
                    activity.step = step
                wait = RETRY_SECONDS[min(failures, len(RETRY_SECONDS) - 1)]
                failures += 1
                self._retry_wait(activity.done, wait)

    def _catch_up(self, activity: Activity, speaker: SoCo, returned: bool) -> None:
        """What follows the play command of a queue or clip that arrived: the
        queue's play mode, and the seek, never back."""
        data = activity.data
        position = activity.resume_at
        if activity.kind == "queue" or returned:
            queue = data["queue"] if returned else data.get("position_in_queue")
            if not queue:
                return
            index, speaker.play_mode, position = queue
            track = speaker.get_current_track_info()
            if int(track.get("playlist_position") or 0) != index + 1:
                position = None  # it has moved on to another song
        else:
            track = speaker.get_current_track_info()
        now = clock_seconds(track.get("position")) or 0
        if position and now < (clock_seconds(position) or 0):
            seek_quietly(speaker, position)
        if returned:
            self._activities.end(activity)

    def _has_arrived(self, activity: Activity, on: str, uri: str) -> bool:
        """Whether the speaker is already on what recovery would send."""
        if activity.kind == "queue":
            return on == f"x-rincon-queue:{activity.speaker.uid}#0"
        data = activity.data
        if activity.kind == "clip":
            return unquote(uri) == unquote(data["url"])
        url = data["url"]
        if on not in (url, f"x-rincon-mp3radio://{url}", data["sent"]):
            return False
        data["sent"] = on
        return True

    def _owed_speakers(self, activity: Activity) -> dict:
        """UID -> speaker for the volumes noted on `activity`'s group. May
        discover, so call it without the control lock."""
        found = {}
        for uid in set(activity.members):
            entry = self.volumes.get(uid)
            if entry is None:
                continue
            try:
                target = entry["speaker"] or self._find_speaker(uid)
            except Exception as e:
                log.warning("cannot look up %r for its volume: %s", entry["name"], e)
                continue
            if target is not None:
                found[uid] = target
        return found

    def _restore_owed(self, speaker: SoCo, owed: dict) -> None:
        """Put back the volumes speech left on the group of recovering music."""
        for uid, target in owed.items():
            self.restore_volume(uid, speaker if uid == speaker.uid else target)

    def restore_volume(self, uid: str, speaker: SoCo) -> None:
        """Back to the volume from before speech, unless someone has changed it
        since. One that cannot be reached stays noted."""
        entry = self.volumes.get(uid)
        if entry is None:
            return
        owed = {uid: (speaker, entry["original"], entry["announced"])}
        restore_volumes(owed)
        if not owed:
            self.volumes.drop(uid)

    def restore_noted_volumes(self) -> Optional[threading.Thread]:
        """One thread for the volumes noted by a service that is gone, for
        speakers no recovering playlist covers."""
        if not any(self._loaded_volume(uid) for uid in self.volumes.uids()):
            return None
        thread = threading.Thread(
            target=self._restore_noted, name="volume-restore", daemon=True
        )
        thread.start()
        return thread

    def _loaded_volume(self, uid: str) -> Optional[dict]:
        entry = self.volumes.get(uid)
        return entry if entry and entry.get("loaded") else None

    def _restore_noted(self) -> None:
        started, failures, never = self._clock(), 0, threading.Event()
        looked: dict[str, float] = {}
        while self._clock() - started < PAUSED_RECOVERY_SECONDS:
            waiting = False
            for uid in self.volumes.uids():
                entry = self._loaded_volume(uid)
                if entry is None:
                    continue
                waiting = True
                music = self._activities.on(uid)
                if music and music.recovering:
                    continue  # its recovery does it
                try:
                    speaker, now = entry["speaker"], self._clock()
                    if speaker is None:
                        late = now - started > RECOVERY_SECONDS
                        if late and now - looked.get(uid, now) < LOOKUP_SECONDS:
                            continue
                        looked[uid] = now
                        speaker = entry["speaker"] = self._find_speaker(uid)
                    if speaker is None:
                        continue
                    with self._control:
                        # A `say` since then has noted it again: it is its own.
                        if self._loaded_volume(uid) is not entry:
                            continue
                        state, _, uri, _ = self._look(speaker)
                        if state in _AUDIBLE and self._is_speech(uri):
                            continue  # wait for the speech to end
                        self.restore_volume(uid, speaker)
                except Exception as e:
                    log.warning("cannot restore %r's volume yet: %s", entry["name"], e)
            if not waiting:
                return
            self._retry_wait(never, RETRY_SECONDS[min(failures, len(RETRY_SECONDS) - 1)])
            failures += 1
        for uid in self.volumes.uids():
            if self._loaded_volume(uid):
                self.volumes.drop(uid)

    def _send_unsent_pause(self, speaker: SoCo, activity: Activity) -> bool:
        """A refused pause is undone, as when `pause` is called."""
        try:
            command_following(speaker, lambda c: c.pause())
        except Exception as e:
            if unreachable(e):
                raise
            log.warning("the speaker refused to pause: %s", e)
            self._activities.resume_held(activity)
            return False
        return True

    def _is_ours(self, activity: Activity, on: str, uri: str) -> bool:
        if self._is_speech(uri):
            return True
        if activity.kind == "queue":
            return on == f"x-rincon-queue:{activity.speaker.uid}#0"
        if activity.kind == "stream":
            return activity.data["sent"] is None or on == activity.data["sent"]
        if activity.kind == "clip":
            return unquote(uri) == unquote(activity.data["url"])
        return True

    def _watch_item(
        self,
        session: PlaybackSession,
        playlist: Playlist,
        speaker: SoCo,
        coord: SoCo,
        item: PlaylistItem,
        *,
        followed: bool = False,
    ) -> Optional[int]:
        """Wait out one song. Returns how far to move in the play order, or
        `None` to end the session (stopped, replaced, or stopped outside).
        0 means choose again: recovery took over. `followed` is a song that
        recovery found or played on, so its position is already known."""
        stopped_reads = 0
        seen = session.seen if followed else None  # (position, duration)
        activity = session.activity
        moves = session.moves
        interruptions = activity.interruptions if activity else 0
        while not self._over(session):
            self._iteration_event.set()
            if activity and activity.recovering:
                return 0  # a skip stays signaled for recovery to apply
            # A gap is not measured across a hold or displaced music.
            if activity and (activity.state == HELD or activity.displaced):
                session.good = self._clock()
            if session.skip_event.is_set():
                session.skip_event.clear()
                session.window = session.seen = None
                self._worker_stop(session, speaker)
                return 1
            if session.back_event.is_set():
                session.back_event.clear()
                session.window = session.seen = None
                self._worker_stop(session, speaker)
                return self._previous_index(session, playlist) - session.current_index
            if session.resume_event.is_set():
                session.resume_event.clear()
                left = _remaining(seen)
                if left is not None and left <= STOPPED_EARLY_SECONDS:
                    return 1
                try:
                    coord = self._start_item(session, speaker, item) or coord
                except Exception as e:
                    if not unreachable(e):
                        raise
                    if activity:  # `resume` has returned: still to do
                        activity.unsent_resume = True
                        self._saving()
                    self._lost(session)
                    return 0
                stopped_reads, seen = 0, None
                continue

            version = activity.version if activity else None
            if session.moves != moves:  # a grouping call moved the music
                moves, speaker, coord = session.moves, session.home, session.home
                stopped_reads = 0
            if activity and activity.interruptions != interruptions:
                # Speech came between: what was seen before, and the STOPPED
                # it leaves behind, say nothing about this song.
                interruptions = activity.interruptions
                stopped_reads, seen, session.paused_seen = 0, None, False
            try:
                # The track first: a song ending between the two reads would
                # otherwise give PLAYING with a position already reset to 0.
                track = coord.get_current_track_info()
                transport = coord.get_current_transport_info()
                state = transport.get("current_transport_state")
                uri = track.get("uri") or ""
                stale = False
                if state == "PLAYING" and uri and uri != item.url:
                    # The track may be older than the state: read it once more
                    # before calling it a takeover.
                    track = coord.get_current_track_info()
                    uri = track.get("uri") or ""
                    stale = uri == item.url
            except Exception as e:
                log.warning("playlist worker poll failed: %s", e)
                if (
                    activity
                    and activity.state != HELD
                    and (unreachable(e) or self._clock() - session.good > GAP_SECONDS)
                ):
                    self._lost(session)
                    return 0
                time.sleep(POLL_INTERVAL)
                continue
            if stale:
                # This second track is newer than the state: a song ending just
                # then would give a position of 0. Poll again, in order.
                time.sleep(POLL_INTERVAL)
                continue
            # Something changed while we read (our own stop, pause or speech):
            # what was read says nothing about now.
            # Nor while paused music is off the speaker: it is still on the
            # speech until `resume` loads the song again.
            if activity and (
                activity.version != version
                or activity.state == HELD
                or activity.displaced
            ):
                time.sleep(POLL_INTERVAL)
                continue
            now = self._clock()  # once: it may jump between two reads
            if activity and now - session.good > GAP_SECONDS:
                self._lost(session)  # suspended, or slow to answer
                return 0
            session.good = now
            paused = bool(activity) and activity.state == PAUSED

            # External takeover: a different URI is playing → someone else
            # (the Sonos app, another controller) has taken over. Bow out.
            if state == "PLAYING" and uri and uri != item.url:
                log.info(
                    "playlist %r preempted on %s by %s — stopping",
                    session.playlist_name,
                    session.speaker_name,
                    uri,
                )
                return None

            heard = state in ("PLAYING", "PAUSED_PLAYBACK")
            if uri == item.url and (heard or paused):
                if heard:
                    seen = session.seen = (
                        clock_seconds(track.get("position")),
                        clock_seconds(track.get("duration")),
                    )
                session.alive_at = self.wall()
                if state == "PLAYING" and not paused:
                    session.played = (now, interruptions)
                if now - session.saved >= POSITION_SAVE_SECONDS:
                    session.saved = now
                    self._saving()

            if paused or state == "PAUSED_PLAYBACK":
                session.played = None  # time passing says nothing now
            if state == "PLAYING":
                stopped_reads = 0
                session.resume = None  # a noted position is behind it now
                if paused:
                    # Resumed from outside the service? `pause` marks the
                    # activity before its command, so read again once it can
                    # no longer be in the middle of that.
                    try:
                        with self._control:
                            now = coord.get_current_transport_info()
                            if now.get("current_transport_state") == "PLAYING":
                                self._activities.unpause(activity, version)
                    except Exception as e:
                        if not unreachable(e):
                            raise
                        self._lost(session)
                        return 0
            elif state == "PAUSED_PLAYBACK":
                stopped_reads = 0
                session.paused_seen = True
            elif state == "STOPPED":
                left = _remaining(seen)
                early = left is not None and left > STOPPED_EARLY_SECONDS
                # Paused, never seen paused, song unfinished: `resume` will
                # replay it. Do not take this for the end of the song.
                if paused and not session.paused_seen and (left is None or early):
                    time.sleep(POLL_INTERVAL)
                    continue
                stopped_reads += 1
                if stopped_reads >= STOPPED_CONFIRMATIONS:
                    status = transport.get("current_transport_status")
                    healthy = status in (None, "OK")
                    window, session.window = session.window, None
                    ended = uri == item.url and self._ran_out(session)
                    if (
                        window
                        and not ended
                        and self._clock() < window
                        and healthy
                        and not paused
                        and (left is None or early)
                    ):  # the buffer ran out after the gap: play on, once
                        position = _position(seen)
                        session.resume = position and (item, position)
                        try:
                            coord = self._start_item(session, speaker, item) or coord
                        except Exception as e:
                            if not unreachable(e):
                                raise
                            self._lost(session)
                            return 0
                        stopped_reads = 0
                        continue
                    if early and healthy and not ended:
                        log.info(
                            "playlist %r stopped on %s with %ss left — ending",
                            session.playlist_name,
                            session.speaker_name,
                            left,
                        )
                        return None
                    return 1  # natural end, or a file the speaker refused
            else:
                stopped_reads = 0

            time.sleep(POLL_INTERVAL)
        return None

    def _previous_index(self, session: PlaybackSession, playlist: Playlist) -> int:
        """The nearest earlier item still in the playlist and playable; none
        (or index 0) → replay the current item. (DD-10)"""
        with self._lock:
            earlier = [
                (j, session.order[j])
                for j in range(session.current_index - 1, -1, -1)
                if any(x is session.order[j] for x in playlist.items)
            ]
        # Checked outside the lock: it reads files and may synthesize.
        return next((j for j, item in earlier if self._playable(item)), session.current_index)

    def _is_current(self, session: PlaybackSession) -> bool:
        """Whether `session` may send a command now: registered, not stopped,
        and its activity neither ended, held nor paused. Only a True answer
        read under the control lock can be acted on."""
        with self._lock:
            registered = self._sessions.get(session.speaker_uid)
        if registered is not session or session.stop_event.is_set():
            return False
        activity = session.activity
        return not activity or activity.state not in (HELD, PAUSED, ENDED)

    def _worker_stop(self, session: PlaybackSession, speaker: SoCo) -> None:
        """Stop the current track for a skip or back."""
        with self._control:
            if not self._is_current(session):
                return
            try:
                command_following(speaker, lambda c: c.stop())
            except Exception as e:
                log.warning("playlist worker stop failed: %s", e)
                if unreachable(e):
                    self._lost(session)

    # ---- internal ----------------------------------------------------------

    def _session_for(self, speaker: SoCo, coord: SoCo) -> Optional[PlaybackSession]:
        """Look up a worker session for `speaker`, falling back to the
        session keyed on its CURRENT coordinator's UID.

        Sessions are keyed by the originally-named speaker's UID (see the
        module docstring's "Session keying" invariant). With a target set
        (Flight 2), `playlist_play` forms the group and keys the session on
        `c0`'s UID, but a control-tool call may name any member of that
        group — not just `c0`. When there's no session for the named
        speaker itself, try the session keyed on its current coordinator
        (which is `c0` when the group formed by `playlist_play` is still
        intact).

        Every control tool looks its session up here, so the fallback logic
        lives in exactly one place.

        **Accepted limitation** (see CLAUDE.md caveats): this only
        recovers a session when the named speaker's *current* coordinator
        is `c0`. If `c0` is later made a follower of a different
        coordinator outside this MCP (the `group` tool, the Sonos app), a
        control-tool call naming a member of that new group still misses
        the session — the worker's own URI-mismatch takeover detection
        usually ends such a session within one poll regardless.
        """
        uid, coord_uid = speaker.uid, coord.uid
        with self._lock:
            found = [self._sessions.get(uid), self._sessions.get(coord_uid)]
        session = next((s for s in found if s is not None and not self._over(s)), None)
        if session is None:
            # An unreachable speaker answers "alone" for its coordinator.
            activity = self._activities.on(uid)
            if activity and activity.kind == "worker":
                session = activity.data
        return session

    def rehome(self, session: PlaybackSession, speaker: SoCo) -> None:
        """Re-key `session` on the coordinator its music moved to. The caller
        holds the control lock."""
        uid, name = speaker.uid, speaker.player_name  # may poll: before the lock
        names = self._names_of(speaker)
        with self._lock:
            if self._sessions.get(session.speaker_uid) is session:
                del self._sessions[session.speaker_uid]
                self._sessions[uid] = session
            session.speaker_uid, session.speaker_name = uid, name
            session.home = speaker
            session.moves += 1
            session.names.update({**names, uid: name})
        self._saving()

    def _validate_name(self, name: str) -> str:
        n = (name or "").strip()
        if not n:
            raise PlaylistError("playlist name is empty")
        return n

    def _get_playlist(self, name: str) -> Playlist:
        with self._lock:
            pl = self._playlists.get(name)
        if pl is None:
            raise PlaylistError(f"No playlist named {name!r}")
        return pl

    def _signal_stop(self, sess: PlaybackSession) -> None:
        sess.stop_event.set()

    def _end_activity(self, sess: PlaybackSession) -> None:
        """Never call holding `self._lock` (one leaf lock at a time)."""
        if sess.activity:
            self._activities.end(sess.activity)
