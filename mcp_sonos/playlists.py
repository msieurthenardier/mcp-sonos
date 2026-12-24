"""In-memory named playlists with continuous background playback.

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

Per-process state. Nothing persists across server restarts. That's
deliberate — playlists are scratch space for the agent, not a library.
"""

from __future__ import annotations

import logging
import os
import random
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import quote, urlparse

from soco import SoCo
from soco.data_structures import DidlMusicTrack, DidlResource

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
    group_member_uids_of,
    play_at,
    play_queue_at,
    seek_quietly,
)
from .library import LibraryError, MusicLibrary, Song
from ._urls import any_mcp_hosted, validate_http_url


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


class PlaybackError(RuntimeError):
    """`stop` or `pause` did not take effect."""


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

    @property
    def kind(self) -> str:
        return "voice" if self.text is not None else "track"

    def to_dict(self) -> dict:
        d = {"kind": self.kind, "url": self.url, "title": self.title}
        if self.text is not None:
            d["text"] = self.text
        # Left out when empty, so other items' responses are unchanged.
        for key in ("artist", "album", "duration", "file"):
            value = getattr(self, key)
            if value not in (None, ""):
                d[key] = value
        return d


@dataclass
class Playlist:
    name: str
    items: list[PlaylistItem] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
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


class PlaylistManager:
    """Owns named playlists and at-most-one playback session per coordinator."""

    def __init__(
        self,
        resolve_coordinator: Callable[[str], tuple[SoCo, SoCo]],
        *,
        host_ip: str = "",
        audio_port: int = 0,
        control_lock: Optional[ControlLock] = None,
        synthesize_voice: Optional[Callable[[str], str]] = None,
        library: Optional[MusicLibrary] = None,
        register_file: Optional[Callable[[Path], str]] = None,
        activities: Optional[ActivityRegistry] = None,
        sleep: Callable[[float], None] = time.sleep,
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

        `synthesize_voice(text) -> hosted_url` synthesizes a voice item's
        text to an MCP-hosted audio URL at add time. `None` (bare test
        construction) makes adding a voice item a `PlaylistError`. It is
        always called outside `self._lock`.

        `library` resolves `file` and `album` items and `register_file(path)
        -> hosted_url` serves their songs; without both, adding one is a
        `PlaylistError`. Also only used outside `self._lock`: resolving may
        wait on a scan.
        """
        self._library = library
        self._register_file = register_file
        self._synthesize_voice = synthesize_voice
        self._resolve_coordinator = resolve_coordinator
        self._host_ip = host_ip
        self._audio_port = audio_port
        self._control = control_lock or ControlLock()
        self._activities = activities or ActivityRegistry()
        self._sleep = sleep
        self._playlists: dict[str, Playlist] = {}
        self._sessions: dict[str, PlaybackSession] = {}  # speaker_uid -> session
        self._lock = threading.Lock()
        # Test-observability hook — production code never waits on this.
        self._iteration_event = threading.Event()

    # ---- playlist CRUD -----------------------------------------------------

    def create(self, name: str) -> Playlist:
        name = self._validate_name(name)
        with self._lock:
            if name in self._playlists:
                raise PlaylistError(f"Playlist {name!r} already exists")
            pl = Playlist(name=name)
            self._playlists[name] = pl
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
        for sess in stopped:
            self._end_activity(sess)

    def clear(self, name: str) -> Playlist:
        name = self._validate_name(name)
        pl = self._get_playlist(name)
        with self._lock:
            pl.items.clear()
            return pl

    def _normalize_item(
        self, raw: dict, *, where: str = ""
    ) -> "PlaylistItem | tuple[str, str, Optional[str]]":
        """Validate the shape of one add request. Returns a ready URL
        `PlaylistItem`, or a pending `(source, value, title)` for a voice,
        file, or album item. `where` is an error-message prefix (`items[i]: `).
        """
        for label in (*_SOURCES, "title"):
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
        if source == "url":
            url = value.strip()
            try:
                validate_http_url(url)
            except ValueError as e:
                raise PlaylistError(f"{where}{e}")
            return PlaylistItem(url=url, title=title)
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
            return ("text", text, title)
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

    def _build_items(self, resolved: list, wheres: list[str]) -> list["PlaylistItem"]:
        """Turn validated entries into items (outside the lock), in order:
        all speech is synthesized first, then songs are registered, so a
        synthesis failure registers nothing. An album yields several items,
        and every call yields new objects (the worker compares identity)."""
        voices: dict[int, PlaylistItem] = {}
        for i, n in enumerate(resolved):
            if isinstance(n, PlaylistItem) or n[0] != "text":
                continue
            _, text, title = n
            try:
                url = self._synthesize_voice(text)
            except Exception as e:
                raise PlaylistError(f"{wheres[i]}voice synthesis failed: {e}") from e
            voices[i] = PlaylistItem(url=url, title=title or f"DJ: {text[:40]}", text=text)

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
        built = self._build_items(self._resolve_songs(normalized, wheres), wheres)
        with self._lock:
            pl.items.extend(built)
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
    ) -> Playlist:
        """Append a track (`url` or `file`), an `album`'s songs, or a voice
        item (`text`) — exactly one."""
        pl = self._get_playlist(self._validate_name(name))
        raw = {"url": url, "text": text, "title": title, "file": file, "album": album}
        return self._append(pl, [self._normalize_item(raw)], [""])

    def add_many(self, name: str, items: list[dict]) -> Playlist:
        """Bulk-add. Each dict has exactly one of `url` / `text` / `file` /
        `album`; `title` is optional (not with `album`). Every item is checked
        before anything is synthesized or registered; the playlist is
        unchanged if anything fails."""
        pl = self._get_playlist(self._validate_name(name))
        return self._append(pl, *self._normalize_items(items))

    def replace(self, name: str, items: list[dict]) -> Playlist:
        """Set a playlist's whole contents in one step, creating it if absent.

        Takes `add_many`'s items. Everything is built first, so a failure
        leaves the old contents (or no playlist), and two callers cannot
        interleave. A running worker sees the new items."""
        name = self._validate_name(name)
        normalized, wheres = self._normalize_items(items)
        built = self._build_items(self._resolve_songs(normalized, wheres), wheres)
        with self._lock:
            pl = self._playlists.setdefault(name, Playlist(name=name))
            pl.items[:] = built  # in place: a worker holds this object
            return pl

    def _normalize_items(self, items: list[dict]) -> tuple[list, list[str]]:
        normalized, wheres = [], []
        for i, raw in enumerate(items):
            if not isinstance(raw, dict):
                raise PlaylistError(f"items[{i}] must be an object")
            wheres.append(f"items[{i}]: ")
            normalized.append(self._normalize_item(raw, where=wheres[i]))
        return normalized, wheres

    def remove(self, name: str, index: int) -> Playlist:
        pl = self._get_playlist(self._validate_name(name))
        with self._lock:
            if not 0 <= index < len(pl.items):
                raise PlaylistError(
                    f"index {index} out of range (playlist has {len(pl.items)} items)"
                )
            pl.items.pop(index)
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
            )
            activity.data = session
            self._sessions[uid] = session
            first_item = start_item
            total_items = len(items)

        t = threading.Thread(
            target=self._worker,
            args=(session, pl),
            name=f"playlist-{playlist_name}@{speaker_name}",
            daemon=True,
        )
        session.thread = t
        t.start()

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

    def next_track(self, speaker_name: str) -> dict:
        return self._skip_by_name(speaker_name, "next")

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
        paused = self._claim_halt(uids, kind, seq)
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
            except Exception:
                for activity in paused:  # it did not pause after all
                    self._activities.unpause(activity)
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
                members = group_member_uids_of(activity.speaker)
            except Exception:
                continue  # unreachable: it must not stop the halt
            if uid not in members:
                self._activities.set_members(activity, members)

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
            if sess is None:
                if activity and activity.displaced and self.reload(activity):
                    coord = coordinator_of(speaker)
                else:
                    coord = command_following(speaker, lambda c: c.play())
                if activity:
                    self._activities.unpause(activity)
                return coord, None
            state = coord.get_current_transport_info().get("current_transport_state")
            was_paused = activity is not None and self._activities.unpause(activity)
            if activity:
                activity.displaced = False
            if state == "PAUSED_PLAYBACK":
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
            if activity:
                activity.resume_at = None  # another song is wanted
            if sess is None:
                if activity and activity.displaced:
                    self.reload(activity)
                coord = command_following(speaker, lambda c: getattr(c, signal)())
            else:
                (sess.skip_event if signal == "next" else sess.back_event).set()
            if activity:
                self._activities.unpause(activity)
        return coord, sess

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

    def status(self, speaker_name: str) -> dict:
        speaker, coord = self._resolve_coordinator(speaker_name)
        sess = self._session_for(speaker, coord)
        if not sess:
            # No worker session — read live coordinator state.
            try:
                transport = coord.get_current_transport_info()
                state = transport.get("current_transport_state", "STOPPED")
                track = coord.get_current_track_info()
            except Exception:
                return {"running": False, "engine": "native_queue", "speaker": speaker.player_name}
            # Early-return guard stays here, before the helper call, so the
            # helper never has to reason about stopped/empty states.
            if state in ("STOPPED", "") or not track.get("uri"):
                return {"running": False, "engine": "native_queue", "speaker": speaker.player_name}
            return {**self._live_track_dict(track, speaker.player_name), "state": state}
        info = {"engine": "worker", **sess.to_dict()}
        if sess.activity and sess.activity.state == PAUSED:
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

        Resolves the speaker's current group coordinator on every track so
        the playlist follows the speaker even if grouping changes
        mid-playback. Every command is sent under the control lock, and only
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
                        session.current_item = item
                        break
                if finished:
                    log.info(
                        "playlist %r finished on %s",
                        session.playlist_name,
                        session.speaker_name,
                    )
                    break

                # Re-resolve coord each iteration in case grouping changed.
                try:
                    speaker, _ = self._resolve_coordinator(session.speaker_name)
                except Exception as e:
                    log.warning(
                        "playlist %r: cannot resolve %s — stopping (%s)",
                        session.playlist_name,
                        session.speaker_name,
                        e,
                    )
                    break

                if self._wait_while_paused(session):
                    # `next` asks for the song about to start anyway; the
                    # playlist may have changed, so choose the item again.
                    if session.back_event.is_set():
                        session.back_event.clear()
                        session.current_index = self._previous_index(session, playlist)
                    session.skip_event.clear()
                    continue

                try:
                    coord = self._start_item(session, speaker, item)
                except Exception as e:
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

                advance = self._watch_item(session, playlist, speaker, coord, item)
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
        """Hold the next song while the activity is paused or held. Returns
        whether it had to wait."""
        waited = False
        while not self._over(session):
            if not session.activity or session.activity.state not in (PAUSED, HELD):
                break
            waited = True
            self._iteration_event.set()
            time.sleep(POLL_INTERVAL)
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
            activity = session.activity
            if activity and activity.resume_at:
                seek_quietly(coord, activity.resume_at)  # paused under speech
                activity.resume_at = None
            return coord

    def _watch_item(
        self,
        session: PlaybackSession,
        playlist: Playlist,
        speaker: SoCo,
        coord: SoCo,
        item: PlaylistItem,
    ) -> Optional[int]:
        """Wait out one song. Returns how far to move in the play order, or
        `None` to end the session (stopped, replaced, or stopped outside)."""
        stopped_reads = 0
        seen = None  # (position, duration) when last seen playing
        activity = session.activity
        moves = session.moves
        interruptions = activity.interruptions if activity else 0
        while not self._over(session):
            self._iteration_event.set()
            if session.skip_event.is_set():
                session.skip_event.clear()
                self._worker_stop(session, speaker)
                return 1
            if session.back_event.is_set():
                session.back_event.clear()
                self._worker_stop(session, speaker)
                return self._previous_index(session, playlist) - session.current_index
            if session.resume_event.is_set():
                session.resume_event.clear()
                left = _remaining(seen)
                if left is not None and left <= STOPPED_EARLY_SECONDS:
                    return 1
                coord = self._start_item(session, speaker, item) or coord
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
                transport = coord.get_current_transport_info()
                state = transport.get("current_transport_state")
                track = coord.get_current_track_info()
                uri = track.get("uri") or ""
            except Exception as e:
                log.warning("playlist worker poll failed: %s", e)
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

            if state == "PLAYING":
                stopped_reads = 0
                if uri == item.url:
                    seen = (
                        clock_seconds(track.get("position")),
                        clock_seconds(track.get("duration")),
                    )
                if paused:
                    # Resumed from outside the service? `pause` marks the
                    # activity before its command, so read again once it can
                    # no longer be in the middle of that.
                    with self._control:
                        now = coord.get_current_transport_info()
                        if now.get("current_transport_state") == "PLAYING":
                            self._activities.unpause(activity, version)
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
                    if early and status in (None, "OK"):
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
        """The nearest earlier item still in the playlist; none (or index 0) →
        replay the current item. (DD-10)"""
        with self._lock:
            for j in range(session.current_index - 1, -1, -1):
                cand = session.order[j]
                if any(x is cand for x in playlist.items):
                    return j
        return session.current_index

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
        return next((s for s in found if s is not None and not self._over(s)), None)

    def rehome(self, session: PlaybackSession, speaker: SoCo) -> None:
        """Re-key `session` on the coordinator its music moved to. The caller
        holds the control lock."""
        uid, name = speaker.uid, speaker.player_name  # may poll: before the lock
        with self._lock:
            if self._sessions.get(session.speaker_uid) is session:
                del self._sessions[session.speaker_uid]
                self._sessions[uid] = session
            session.speaker_uid, session.speaker_name = uid, name
            session.home = speaker
            session.moves += 1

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
