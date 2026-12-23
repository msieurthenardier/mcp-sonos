"""In-memory named playlists with continuous background playback.

Each playlist is a named list of `PlaylistItem`s. Calling `play()` spawns
a worker thread keyed by the originally-named *speaker's UID* (not the
group coordinator's UID). The worker re-resolves the group coordinator on
every iteration so the playlist follows the speaker through grouping
changes. Keying by coordinator UID breaks the moment someone groups the
speaker — see CLAUDE.md for the design history. External playback events
(e.g., a `say()` call, a `play_url()`, a manual stop) cleanly terminate
the session.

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

from ._retry import with_stale_coord_retry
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

    # Signaling. Worker checks each on every poll cycle.
    stop_event: threading.Event = field(default_factory=threading.Event)
    skip_event: threading.Event = field(default_factory=threading.Event)
    back_event: threading.Event = field(default_factory=threading.Event)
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
        invalidate_speakers_cache: Callable[[], None] = lambda: None,
        synthesize_voice: Optional[Callable[[str], str]] = None,
        library: Optional[MusicLibrary] = None,
        register_file: Optional[Callable[[Path], str]] = None,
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

        `invalidate_speakers_cache` is called before re-resolving the
        coordinator on a SoCoSlaveException retry, ensuring the cache TTL is
        bypassed and a fresh discovery is forced.  Defaults to a no-op so
        existing direct constructions and tests don't break.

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
        self._invalidate_speakers_cache = invalidate_speakers_cache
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
            for sess in list(self._sessions.values()):
                if sess.playlist_name == name:
                    self._signal_stop(sess)
            del self._playlists[name]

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
        normalized, wheres = [], []
        for i, raw in enumerate(items):
            if not isinstance(raw, dict):
                raise PlaylistError(f"items[{i}] must be an object")
            wheres.append(f"items[{i}]: ")
            normalized.append(self._normalize_item(raw, where=wheres[i]))
        return self._append(pl, normalized, wheres)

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

    def play(
        self,
        speaker_name: str,
        playlist_name: str,
        shuffle: bool = False,
        start_index: int = 0,
    ) -> dict:
        playlist_name = self._validate_name(playlist_name)
        pl = self._get_playlist(playlist_name)
        if not pl.items:
            raise PlaylistError(f"Playlist {playlist_name!r} is empty")

        speaker, _ = self._resolve_coordinator(speaker_name)
        if not 0 <= start_index < len(pl.items):
            raise PlaylistError(
                f"start_index {start_index} out of range (0..{len(pl.items) - 1})"
            )

        # Route: classify URLs only when we have a known host/port.
        # - any MCP-hosted URL → worker engine (audio server must stay reachable)
        # - all-external       → native Sonos queue (survives MCP restarts)
        # - no host/port       → worker engine (safe conservative fallback;
        #                        can't classify without coordinates)
        urls = [item.url for item in pl.items]
        if not self._host_ip or not self._audio_port:
            # Classification not possible — use worker engine.
            return self._play_via_worker(speaker, pl, playlist_name, shuffle, start_index)

        if any_mcp_hosted(urls, self._host_ip, self._audio_port):
            log.debug(
                "playlist %r: MCP-hosted URL detected — using worker engine",
                playlist_name,
            )
            return self._play_via_worker(speaker, pl, playlist_name, shuffle, start_index)

        return self._play_via_queue(speaker, pl, playlist_name, shuffle, start_index)

    def _play_via_worker(
        self,
        speaker: SoCo,
        pl: "Playlist",
        playlist_name: str,
        shuffle: bool,
        start_index: int,
    ) -> dict:
        """Worker-thread engine path (MCP-hosted / voice / fallback)."""
        with self._lock:
            # Stop any pre-existing session on this speaker.
            prev = self._sessions.get(speaker.uid)
            if prev:
                self._signal_stop(prev)

            # Build the whole session — play order included — under the same
            # lock that registers it, so the worker can never see a
            # half-initialized session (DD-5).
            items = list(pl.items)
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
                speaker_uid=speaker.uid,
                speaker_name=speaker.player_name,
                current_index=cur_index,
                shuffle=shuffle,
                order=order,
                scheduled_ids={id(it) for it in order},
                current_item=start_item,
            )
            self._sessions[speaker.uid] = session
            first_item = start_item
            total_items = len(pl.items)

        if prev and prev.thread:
            prev.thread.join(timeout=2.0)

        t = threading.Thread(
            target=self._worker,
            args=(session, pl, speaker),
            name=f"playlist-{playlist_name}@{speaker.player_name}",
            daemon=True,
        )
        session.thread = t
        t.start()

        return {
            "started": True,
            "playlist": playlist_name,
            "speaker": speaker.player_name,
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
        playlist_name: str,
        shuffle: bool,
        start_index: int,
    ) -> dict:
        """Native Sonos queue engine path for all-external playlists.

        DD-D: evict any live worker session as ONE unit — signal_stop +
        coord.stop() + join to completion — BEFORE touching the queue.
        """
        _, coord = self._resolve_coordinator(speaker.player_name)

        with self._lock:
            prev = self._sessions.get(speaker.uid)

        # DD-D: eviction must complete before any queue operation.
        if prev:
            self._signal_stop(prev)
            try:
                coord.stop()
            except Exception:
                pass
            if prev.thread:
                prev.thread.join(timeout=2.0)

        # Build DIDL items per the Leg 1 recipe + DD-E.
        items = []
        for i, item in enumerate(pl.items):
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

        # clear_queue is @only_on_master on real SoCo — wrap it with the
        # same stale-coordinator retry used below for play_from_queue (leg
        # 4). add_multiple_to_queue is NOT @only_on_master (verified in
        # soco/core.py), so it needs no such wrap.
        with_stale_coord_retry(
            coord=coord,
            action=lambda c: c.clear_queue(),
            invalidate=self._invalidate_speakers_cache,
            resolve=lambda: self._resolve_coordinator(speaker.player_name)[1],
        )
        coord.add_multiple_to_queue(items)

        # DD-B: SHUFFLE_NOREPEAT intentional — one pass, like worker path.
        # SoCo's "SHUFFLE" mode implies repeat=True (loops forever); we want
        # a single pass through the shuffled order, so SHUFFLE_NOREPEAT is
        # the correct constant here.
        coord.play_mode = "SHUFFLE_NOREPEAT" if shuffle else "NORMAL"

        with_stale_coord_retry(
            coord=coord,
            action=lambda c: c.play_from_queue(start_index),
            invalidate=self._invalidate_speakers_cache,
            resolve=lambda: self._resolve_coordinator(speaker.player_name)[1],
        )

        first_item = pl.items[start_index]
        return {
            "started": True,
            "playlist": playlist_name,
            "speaker": speaker.player_name,
            "total_items": len(pl.items),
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
        speaker, coord = self._resolve_coordinator(speaker_name)
        sess = self._session_for(speaker, coord)
        if sess is None:
            # No worker session — drive the live coordinator directly.
            # NOTE: SoCoSlaveException is swallowed here with no stale-coord
            # retry (unlike say(), which retries once after invalidating the
            # cache). Best-effort: if the coordinator view is stale during
            # group churn, the advance may be silently lost.
            try:
                coord.next()
                track = coord.get_current_track_info()
            except Exception:
                track = {}
            return self._live_track_dict(track, speaker.player_name)
        sess.skip_event.set()
        return {"engine": "worker", "signaled": "next", **sess.to_dict()}

    def previous_track(self, speaker_name: str) -> dict:
        speaker, coord = self._resolve_coordinator(speaker_name)
        sess = self._session_for(speaker, coord)
        if sess is None:
            # No worker session — drive the live coordinator directly.
            # NOTE: SoCoSlaveException is swallowed here with no stale-coord
            # retry (unlike say(), which retries once after invalidating the
            # cache). Best-effort: if the coordinator view is stale during
            # group churn, the advance may be silently lost.
            try:
                coord.previous()
                track = coord.get_current_track_info()
            except Exception:
                track = {}
            return self._live_track_dict(track, speaker.player_name)
        sess.back_event.set()
        return {"engine": "worker", "signaled": "previous", **sess.to_dict()}

    def stop(self, speaker_name: str) -> dict:
        speaker, coord = self._resolve_coordinator(speaker_name)
        sess = self._session_for(speaker, coord)
        if not sess:
            # No worker session — stop the live coordinator; do NOT clear the queue.
            try:
                coord.stop()
            except Exception:
                pass
            return {
                "stopped": True,
                "engine": "native_queue",
                "speaker": speaker.player_name,
            }
        self._signal_stop(sess)
        try:
            coord.stop()
        except Exception:
            pass
        return {"engine": "worker", "stopped": True, **sess.to_dict()}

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
        speaker: SoCo,
    ) -> None:
        """Background thread: play `session.order` until done or interrupted.

        Items are scheduled by object identity (DD-5): when the worker
        reaches the end of `order` it extends it with any items appended to
        the playlist since, otherwise it deregisters and exits — atomically,
        under `self._lock`, so an append lands either before the check
        (played once) or after the session is gone (needs `playlist_play`).

        Resolves the speaker's current group coordinator on every track so
        the playlist follows the speaker even if grouping changes
        mid-playback.
        """
        log.info(
            "playlist worker started: %s on %s (%d items)",
            session.playlist_name,
            session.speaker_name,
            len(session.order),
        )
        try:
            while not session.stop_event.is_set():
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

                title = item.title or f"{session.playlist_name} #{session.current_index + 1}"

                # Re-resolve coord each iteration in case grouping changed.
                try:
                    _, coord = self._resolve_coordinator(session.speaker_name)
                except Exception as e:
                    log.warning(
                        "playlist %r: cannot resolve %s — stopping (%s)",
                        session.playlist_name,
                        session.speaker_name,
                        e,
                    )
                    break

                try:
                    # Leg 4: one stale-coordinator retry before giving up on
                    # this track. A false SoCoSlaveException right after
                    # group formation (the same per-speaker view-lag class
                    # documented in CLAUDE.md) would otherwise silently skip
                    # a perfectly playable track. `coord` is reassigned to
                    # whichever coordinator actually succeeded, so the
                    # poll/stop calls below the wait loop target the right
                    # speaker if a re-resolve happened.
                    coord = with_stale_coord_retry(
                        coord=coord,
                        action=lambda c: c.play_uri(item.url, title=title),
                        invalidate=self._invalidate_speakers_cache,
                        resolve=lambda: self._resolve_coordinator(session.speaker_name)[1],
                    )
                except Exception as e:
                    log.warning(
                        "playlist %r: failed to play %s — skipping (%s)",
                        session.playlist_name,
                        item.url,
                        e,
                    )
                    session.current_index += 1
                    continue

                # Wait for natural end, skip, back, stop, or takeover.
                stopped_reads = 0
                advance = True
                while not session.stop_event.is_set():
                    self._iteration_event.set()
                    if session.skip_event.is_set():
                        session.skip_event.clear()
                        try:
                            coord.stop()
                        except Exception:
                            pass
                        break
                    if session.back_event.is_set():
                        session.back_event.clear()
                        try:
                            coord.stop()
                        except Exception:
                            pass
                        # After the outer +1 we land on the nearest earlier
                        # item still in the playlist; none (or index 0) →
                        # replay the current item. (DD-10)
                        target = session.current_index  # replay by default
                        with self._lock:
                            for j in range(session.current_index - 1, -1, -1):
                                cand = session.order[j]
                                if any(x is cand for x in playlist.items):
                                    target = j
                                    break
                        session.current_index = target - 1
                        break

                    try:
                        ti = coord.get_current_transport_info()
                        state = ti.get("current_transport_state")
                        tr = coord.get_current_track_info()
                        current_uri = tr.get("uri") or ""
                    except Exception as e:
                        log.warning("playlist worker poll failed: %s", e)
                        time.sleep(POLL_INTERVAL)
                        continue

                    # External takeover: a different URI is playing →
                    # someone else (say(), play_url()) has hijacked. Bow out.
                    if state == "PLAYING" and current_uri and current_uri != item.url:
                        log.info(
                            "playlist %r preempted on %s by %s — stopping",
                            session.playlist_name,
                            session.speaker_name,
                            current_uri,
                        )
                        advance = False
                        session.stop_event.set()
                        break

                    if state == "STOPPED":
                        stopped_reads += 1
                        if stopped_reads >= STOPPED_CONFIRMATIONS:
                            break  # natural end
                    else:
                        stopped_reads = 0

                    time.sleep(POLL_INTERVAL)

                if advance:
                    session.current_index += 1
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

        Used by all four session-lookup call sites (`next_track`,
        `previous_track`, `stop`, `status`) so the fallback logic lives in
        exactly one place.

        **Accepted limitation** (see CLAUDE.md caveats): this only
        recovers a session when the named speaker's *current* coordinator
        is `c0`. If `c0` is later made a follower of a different
        coordinator outside this MCP (the `group` tool, the Sonos app), a
        control-tool call naming a member of that new group still misses
        the session — the worker's own URI-mismatch takeover detection
        usually ends such a session within one poll regardless.
        """
        with self._lock:
            sess = self._sessions.get(speaker.uid)
            if sess is None and coord.uid != speaker.uid:
                sess = self._sessions.get(coord.uid)
            return sess

    def has_active_session(self, speaker_uid: str) -> bool:
        """Return True if a worker-engine session exists for `speaker_uid`.

        Keyed on the named speaker's UID (same key used by _sessions), so
        callers should pass the UID of the speaker the agent originally named,
        not the coordinator's UID.

        Check-then-act race: tool calls can run concurrently (each on its own
        worker thread), so the session state can change between this check and
        the caller's subsequent action.  Nothing guards that window yet.
        """
        with self._lock:
            sess = self._sessions.get(speaker_uid)
            if sess is None:
                return False
            return sess.thread is not None and sess.thread.is_alive()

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
