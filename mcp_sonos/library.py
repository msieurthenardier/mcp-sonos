"""The music folders: settings, containment, scanning, albums, and search.

`MusicLibrary` keeps an in-memory index of the folders in `AUDIO_MEDIA_ROOT`.
The folders are the source of truth. Each completed scan publishes a new
immutable `_Snapshot`, so a reader never sees a half-built one; only new or
changed files (by size and modified time) are read again.

Locking: `_cond` guards the scan counters, the published snapshot, and the
running scan's results. Nothing does file I/O while holding it.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, Sequence

from ._tags import TrackTags, clean_text, read_tags


log = logging.getLogger("mcp_sonos.library")

# The one list of playable types: `play_file`, playlist items, and the index.
AUDIO_EXTENSIONS = frozenset({".mp3", ".wav", ".flac", ".m4a", ".ogg"})

MAX_PAGE = 200
DEFAULT_PAGE = 50
STALE_SECONDS = 60.0
WAIT_SECONDS = 10.0
SCAN_THREADS = 8


class LibraryError(ValueError):
    """A library request that cannot be met."""

    album_id: str | None = None  # set when one album of a batch is the cause


class SongNotFound(LibraryError, FileNotFoundError):
    pass


class UnknownAlbum(LibraryError):
    pass


class LibraryScanning(LibraryError):
    """No complete index yet; try again shortly."""


@dataclass(frozen=True)
class Root:
    name: str  # display name and first part of a library path
    path: Path  # resolved
    hide_when_empty: bool = False  # an unused Compose mount


def _last_part(value: str) -> str:
    """Folder name of a host path, with either separator; `D:\\` -> `D`."""
    parts = [p for p in re.split(r"[/\\]+", value) if p not in ("", ".", "..")]
    if not parts:
        return ""
    last = parts[-1]
    if len(parts) == 1 and re.fullmatch(r"[A-Za-z]:", last):
        last = last[0]
    return clean_text(last) or ""


def parse_roots(env: Mapping[str, str]) -> list[Root]:
    """Roots from `AUDIO_MEDIA_ROOT` (an `os.pathsep` list).

    Entry N that is the Compose mount `/media` (N=1) or `/mediaN` takes its
    name from the host path in `MEDIA_DIR` / `MEDIA_DIR_N`.
    """
    entries: list[tuple[Path, str, bool]] = []  # path, wanted name, hide
    for i, raw in enumerate(env.get("AUDIO_MEDIA_ROOT", "").split(os.pathsep)):
        entry = raw.strip()
        if not entry:
            continue  # after enumerate: positions match the variables
        suffix = "" if i == 0 else str(i + 1)
        path = Path(entry).expanduser().resolve()
        name, hide = "", False
        if entry == f"/media{suffix}":
            variable = "MEDIA_DIR" if i == 0 else f"MEDIA_DIR_{i + 1}"
            host_path = env.get(variable, "").strip()
            name, hide = _last_part(host_path), not host_path
        entries.append((path, name or _last_part(str(path)) or "root", hide))

    # Configured folders are named first, so an unused mount never takes a name.
    names: dict[int, str] = {}
    used: set[str] = set()
    for i in sorted(range(len(entries)), key=lambda i: entries[i][2]):
        name = entries[i][1]
        unique, n = name, 2
        while unique in used:
            unique, n = f"{name} ({n})", n + 1
        used.add(unique)
        names[i] = unique
    return [Root(names[i], path, hide) for i, (path, _, hide) in enumerate(entries)]


# ---- records ----------------------------------------------------------------


@dataclass(frozen=True)
class Song:
    path: str  # "<folder name>/<relative path>"
    file: Path  # where the bytes are
    title: str
    artist: str | None
    album: str
    album_artist: str | None
    track: int | None
    disc: int | None
    year: int | None
    genre: str | None
    duration: float | None
    album_id: str

    def to_dict(self) -> dict:
        return {
            "path": self.path,
            "title": self.title,
            "artist": self.artist,
            "album": self.album,
            "disc": self.disc,
            "track": self.track,
            "duration": _rounded(self.duration),
        }


@dataclass(frozen=True)
class Album:
    album_id: str
    title: str
    artist: str
    year: int | None
    songs: tuple[Song, ...]  # in playing order
    duration: float | None

    def to_dict(self) -> dict:
        return {
            "album_id": self.album_id,
            "album": self.title,
            "artist": self.artist,
            "year": self.year,
            "songs": len(self.songs),
            "duration": _rounded(self.duration),
        }


def _rounded(seconds: float | None) -> float | None:
    return None if seconds is None else round(seconds, 1)


def _fold(text: str) -> str:
    """Case- and accent-insensitive form."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


def _natural(text: str) -> tuple:
    return tuple(
        (0, int(part), "") if part.isdecimal() else (1, 0, part)
        for part in re.split(r"(\d+)", text.casefold())
        if part
    )


_NUMBERED = re.compile(r"^(?:\d{1,2}-(?=\d))?(\d{1,3})(?:\s*[._)\-]+\s*|\s+)(\S.*)$")


def _make_song(root: Root, relative: str, file: Path, tags: TrackTags) -> Song:
    directory, _, filename = relative.rpartition("/")
    stem = clean_text(os.path.splitext(filename)[0]) or clean_text(filename) or "untitled"
    numbered = _NUMBERED.match(stem)
    title = tags.title or (numbered.group(2) if numbered else stem)
    track = tags.track or (int(numbered.group(1)) or None if numbered else None)
    directory_name = clean_text(directory.rpartition("/")[2]) or root.name
    if tags.album and tags.album_artist:
        key = ["artist", root.name, tags.album_artist, tags.album]
    elif tags.album:
        key = ["directory", root.name, directory, tags.album]
    else:
        key = ["untagged", root.name, directory]
    album_id = hashlib.sha1(json.dumps(key).encode()).hexdigest()[:12]
    return Song(
        path=f"{root.name}/{relative}",
        file=file,
        title=title,
        artist=tags.artist,
        album=tags.album or directory_name,
        album_artist=tags.album_artist,
        track=track,
        disc=tags.disc,
        year=tags.year,
        genre=tags.genre,
        duration=tags.duration,
        album_id=album_id,
    )


def _playing_order(song: Song) -> tuple:
    directory, _, filename = song.path.rpartition("/")
    track = (1, 0) if song.track is None else (0, song.track)
    return (song.disc or 1, _natural(directory), track, _natural(filename), song.path)


def _make_album(songs: list[Song]) -> Album:
    songs = sorted(songs, key=_playing_order)
    artist = next((s.album_artist for s in songs if s.album_artist), None)
    if artist is None:
        artists = {s.artist for s in songs}
        artist = (artists.pop() if len(artists) == 1 else None) or "Various Artists"
    durations = [s.duration for s in songs if s.duration is not None]
    return Album(
        album_id=songs[0].album_id,
        title=songs[0].album,
        artist=artist,
        year=next((s.year for s in songs if s.year), None),
        songs=tuple(songs),
        duration=sum(durations) if durations else None,
    )


# ---- snapshot ---------------------------------------------------------------


@dataclass(frozen=True)
class _Indexed:
    """One scanned file."""

    root: Root
    song: Song
    key: tuple[int, int]  # size, modified time in ns
    tags: TrackTags


class _Snapshot:
    """An immutable view of the index."""

    def __init__(
        self,
        roots: Sequence[Root],
        files: Mapping[str, _Indexed],
        folder_errors: Mapping[str, tuple[str, str]],
        unreadable: Sequence[tuple[str, str]] = (),
    ):
        # Keyed by library path: overlapping folders list a file under each.
        self.files = dict(files)
        indexed = list(self.files.values())
        grouped: dict[str, list[Song]] = {}
        for item in indexed:
            grouped.setdefault(item.song.album_id, []).append(item.song)
        albums = sorted(
            (_make_album(songs) for songs in grouped.values()),
            key=lambda a: (_fold(a.artist), _natural(_fold(a.title)), a.album_id),
        )
        self.albums = {a.album_id: a for a in albums}
        self.songs = [s for a in albums for s in a.songs]

        self.song_text: dict[str, tuple[str, str, str]] = {}  # all, artists, genre
        self.album_text: dict[str, tuple[str, str, str]] = {}
        for album in albums:
            everything, artists, genres = [album.title, album.artist], [album.artist], []
            for s in album.songs:
                own = [s.title, s.artist, s.album, s.album_artist, s.genre, str(s.year or "")]
                self.song_text[s.path] = (
                    _fold("\n".join(x for x in own + [album.artist] if x)),
                    _fold("\n".join(x for x in (s.artist, s.album_artist, album.artist) if x)),
                    _fold(s.genre or ""),
                )
                everything += [x for x in own if x]
                artists += [x for x in (s.artist, s.album_artist) if x]
                genres += [s.genre] if s.genre else []
            self.album_text[album.album_id] = (
                _fold("\n".join(everything)),
                _fold("\n".join(artists)),
                _fold("\n".join(genres)),
            )

        counts: dict[str, int] = {}
        for item in indexed:
            counts[item.root.name] = counts.get(item.root.name, 0) + 1
        self.folders: list[dict] = []
        for root in roots:
            entry: dict = {"name": root.name, "songs": counts.get(root.name, 0)}
            problem = folder_errors.get(root.name)
            if problem and problem[0] == "unreadable":
                entry["error"] = problem[1]
            elif not entry["songs"]:
                if root.hide_when_empty:
                    continue
                entry["hint"] = (
                    f"{problem[1] if problem else 'no songs found'}; "
                    "check the folder setting, it may be mistyped"
                )
            self.folders.append(entry)

        notes = [(i.song.path, i.tags.error) for i in indexed if i.tags.error]
        self.unreadable = sorted(set(notes) | set(unreadable))


class _Scan:
    """The running scan's results so far (guarded by the library's `_cond`)."""

    def __init__(self):
        self.files: dict[str, _Indexed] = {}
        self.folder_errors: dict[str, tuple[str, str]] = {}
        self.unreadable: list[tuple[str, str]] = []


def _valid_name(name: str) -> bool:
    try:
        name.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


# ---- library ----------------------------------------------------------------


class MusicLibrary:
    def __init__(
        self,
        roots: Sequence[Root],
        *,
        reader: Callable[[Path], TrackTags] = read_tags,
        clock: Callable[[], float] = time.monotonic,
        wait_seconds: float = WAIT_SECONDS,
        stale_seconds: float = STALE_SECONDS,
    ):
        """Parse nothing and scan nothing; `start()` begins the first scan."""
        self.roots = tuple(roots)
        self._read = reader
        self._clock = clock
        self._wait_seconds = wait_seconds
        self._stale_seconds = stale_seconds
        self._cond = threading.Condition()
        self._snapshot: _Snapshot | None = None  # last complete index
        self._scan: _Scan | None = None
        self._running = False
        self._again = False  # another scan was asked for while one ran
        self._started = 0
        self._completed = 0
        self._finished_at = 0.0
        self._closed = False

    # ---- paths --------------------------------------------------------------

    def contains(self, path: str | os.PathLike) -> bool:
        """Does `path`, with links resolved now, lie inside a music folder?"""
        try:
            real = Path(path).resolve()
        except (OSError, RuntimeError, ValueError):
            return False
        return any(real.is_relative_to(root.path) for root in self.roots)

    def locate(self, path: str) -> tuple[Root, str, Path]:
        """(root, relative path, real file) for a library path or absolute path.

        The only containment rule for `play_file` and playlist items.
        """
        if not self.roots:
            raise LibraryError("no music folder is configured; set AUDIO_MEDIA_ROOT")
        expanded = os.path.expanduser(path)
        try:
            if os.path.isabs(expanded):
                real = Path(expanded).resolve()
                root = next((r for r in self.roots if real.is_relative_to(r.path)), None)
                if root is None:
                    raise LibraryError(f"path {path} is outside the music folders (AUDIO_MEDIA_ROOT)")
                named = Path(os.path.normpath(expanded))
                if not named.is_relative_to(root.path):
                    named = real
                relative = named.relative_to(root.path).as_posix()
            else:
                name, _, rest = path.partition("/")
                root = next((r for r in self.roots if r.name == name), None)
                if root is None or not rest:
                    names = ", ".join(repr(n) for n in self._folder_names())
                    raise SongNotFound(
                        f"no such song: {path!r}; a library path starts with a folder name"
                        + (f" ({names})" if names else "")
                    )
                real = (root.path / rest).resolve()
                if not real.is_relative_to(root.path):
                    raise LibraryError(f"path {path!r} is outside its music folder")
                relative = os.path.normpath(rest).replace(os.sep, "/")
                if relative.startswith(".."):
                    relative = real.relative_to(root.path).as_posix()
            is_file = real.is_file()
        except LibraryError:
            raise
        except (OSError, RuntimeError, ValueError):
            raise SongNotFound(f"no such song: {path!r}") from None
        if not is_file:
            raise SongNotFound(f"no such song: {path!r}")
        if real.suffix.lower() not in AUDIO_EXTENSIONS:
            raise LibraryError(f"unsupported extension {real.suffix!r}; allowed: mp3/wav/flac/m4a/ogg")
        return root, relative, real

    def path_of(self, path: str) -> Path | None:
        """The file a library path names, whether or not it is there now.

        None if its folder is not configured or it leads outside that folder.
        Same containment rule as `locate`; needs neither the file nor the index.
        """
        name, _, rest = path.partition("/")
        root = next((r for r in self.roots if r.name == name), None)
        if root is None or not rest:
            return None
        try:
            real = (root.path / rest).resolve()
        except (OSError, RuntimeError, ValueError):
            return None
        if not real.is_relative_to(root.path) or real.suffix.lower() not in AUDIO_EXTENSIONS:
            return None
        return real

    def _folder_names(self) -> list[str]:
        """The folders a listing shows: unused, empty mounts are left out."""
        with self._cond:
            snapshot = self._snapshot
        if snapshot:
            return [f["name"] for f in snapshot.folders]
        return [r.name for r in self.roots if not r.hide_when_empty]

    def song(self, path: str) -> Song:
        """One song, read directly if the index is missing or behind. No waiting."""
        root, relative, real = self.locate(path)
        try:
            info = real.stat()
        except OSError:
            raise SongNotFound(f"no such song: {path!r}") from None
        with self._cond:
            snapshot = self._snapshot
        known = snapshot.files.get(f"{root.name}/{relative}") if snapshot else None
        if known and known.key == (info.st_size, info.st_mtime_ns):
            return known.song
        return _make_song(root, relative, real, self._read(real))

    # ---- scanning -----------------------------------------------------------

    def start(self) -> None:
        """Begin a scan in the background if none is running."""
        with self._cond:
            self._start_locked()

    def close(self) -> None:
        """Stop scanning (tests and shutdown)."""
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def _start_locked(self) -> None:
        if self._running or self._closed:
            return
        self._running = True
        self._started += 1
        self._scan = _Scan()
        threading.Thread(target=self._scan_loop, name="library-scan", daemon=True).start()

    def _scan_loop(self) -> None:
        while True:
            with self._cond:
                scan, previous = self._scan, self._snapshot
            snapshot = None
            try:
                self._run_scan(scan, previous)
                if not self._closed:
                    snapshot = _Snapshot(self.roots, scan.files, scan.folder_errors, scan.unreadable)
            except Exception:
                log.exception("library scan failed")
            with self._cond:
                if snapshot is not None:
                    self._snapshot = snapshot
                self._completed += 1
                self._finished_at = self._clock()
                again, self._again = self._again and not self._closed, False
                if again:
                    self._started += 1
                    self._scan = _Scan()
                else:
                    self._running = False
                    self._scan = None
                self._cond.notify_all()
            if not again:
                return

    def _walk(self, scan: _Scan):
        """Yield (root, relative path, DirEntry) for every candidate file."""
        for root in self.roots:
            pending = [(str(root.path), "")]
            while pending and not self._closed:
                directory, prefix = pending.pop()
                try:
                    with os.scandir(directory) as entries:
                        listing = sorted(entries, key=lambda e: e.name)
                except OSError as e:
                    reason = e.strerror or type(e).__name__
                    with self._cond:
                        if prefix:
                            scan.unreadable.append((f"{root.name}/{prefix[:-1]}", f"cannot be read: {reason}"))
                        elif isinstance(e, (FileNotFoundError, NotADirectoryError)):
                            scan.folder_errors[root.name] = ("missing", "the folder does not exist")
                        else:
                            scan.folder_errors[root.name] = ("unreadable", f"cannot be read: {reason}")
                    continue
                for entry in listing:
                    if not _valid_name(entry.name):
                        continue
                    relative = prefix + entry.name
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            pending.append((entry.path, relative + "/"))
                        elif os.path.splitext(entry.name)[1].lower() in AUDIO_EXTENSIONS:
                            yield root, relative, entry
                    except OSError:
                        continue

    def _scan_file(self, scan: _Scan, previous: _Snapshot | None, root: Root, relative: str, entry) -> None:
        path = f"{root.name}/{relative}"
        real = Path(entry.path)
        if entry.is_symlink():
            real = real.resolve()
            if not real.is_relative_to(root.path) or real.suffix.lower() not in AUDIO_EXTENSIONS:
                return  # links are not followed out of a folder
            if not real.is_file():
                return
        elif not entry.is_file(follow_symlinks=False):
            return  # pipes, sockets, devices
        info = entry.stat()
        key = (info.st_size, info.st_mtime_ns)
        known = previous.files.get(path) if previous else None
        if known and known.key == key and not known.tags.read_failed:
            item = known
        else:
            tags = self._read(real)
            item = _Indexed(root, _make_song(root, relative, real, tags), key, tags)
        with self._cond:
            scan.files[path] = item

    def _run_scan(self, scan: _Scan, previous: _Snapshot | None) -> None:
        walk = self._walk(scan)
        walk_lock = threading.Lock()
        walk_failures: list[Exception] = []

        def work() -> None:
            while not self._closed:
                with walk_lock:
                    try:
                        job = next(walk, None)
                    except Exception as e:
                        walk_failures.append(e)
                        return
                if job is None:
                    return
                try:
                    self._scan_file(scan, previous, *job)
                except Exception as e:  # one file never ends a scan
                    root, relative, _entry = job
                    with self._cond:
                        scan.unreadable.append((f"{root.name}/{relative}", f"cannot be read ({type(e).__name__})"))

        # Daemon threads, so a scan never delays process exit.
        threads = [
            threading.Thread(target=work, name=f"library-read-{i}", daemon=True)
            for i in range(SCAN_THREADS)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        if walk_failures:
            raise walk_failures[0]  # never publish a partial index as complete

    # ---- reading the index --------------------------------------------------

    def _request_scan(self, fresh: bool) -> int:
        """Start a scan if due; return the number of the scan to wait for.

        `fresh` demands a scan that begins after this call.
        """
        with self._cond:
            if fresh and self._running:
                self._again = True
                return self._started + 1
            due = (
                fresh
                or self._snapshot is None
                or self._clock() - self._finished_at > self._stale_seconds
            )
            if due:
                self._start_locked()
            return self._started

    def _await(self, number: int) -> None:
        with self._cond:
            self._cond.wait_for(lambda: self._completed >= number or self._closed, self._wait_seconds)

    def _current(self, fresh: bool = False) -> tuple[_Snapshot, dict]:
        """(snapshot to answer from, scan state) for a browsing call."""
        self._await(self._request_scan(fresh))
        with self._cond:
            snapshot, scanning = self._snapshot, self._running
            if snapshot is None:
                scan = self._scan
                files = dict(scan.files) if scan else {}
                errors = dict(scan.folder_errors) if scan else {}
                unreadable = list(scan.unreadable) if scan else []
        if snapshot is not None:
            return snapshot, {"scanning": scanning}
        partial = _Snapshot(self.roots, files, errors, unreadable)
        # An unfinished folder is not an empty or mistyped one.
        for folder in partial.folders:
            folder.pop("hint", None)
        return partial, {
            "scanning": True,
            "note": "the first scan is still running; results are incomplete",
        }

    @staticmethod
    def _page(items: list, limit: int, offset: int) -> list:
        if not 1 <= limit <= MAX_PAGE:
            raise LibraryError(f"limit must be between 1 and {MAX_PAGE}")
        if offset < 0:
            raise LibraryError("offset must be 0 or more")
        return items[offset : offset + limit]

    def folders(self, refresh: bool = False, *, limit: int = DEFAULT_PAGE, offset: int = 0) -> dict:
        """Folder status; `limit`/`offset`/`unreadable_total` page the unreadable files."""
        snapshot, state = self._current(fresh=refresh)
        page = self._page(snapshot.unreadable, limit, offset)
        return {
            "folders": [dict(f) for f in snapshot.folders],
            "unreadable": [{"path": p, "error": e} for p, e in page],
            "unreadable_total": len(snapshot.unreadable),
            "limit": limit,
            "offset": offset,
            **state,
        }

    @staticmethod
    def _matches(text: tuple[str, str, str], words: list[str], artist: str, genre: str) -> bool:
        everything, artists, genres = text
        return all(w in everything for w in words) and artist in artists and genre in genres

    def albums(
        self,
        query: str | None = None,
        artist: str | None = None,
        genre: str | None = None,
        *,
        limit: int = DEFAULT_PAGE,
        offset: int = 0,
    ) -> dict:
        snapshot, state = self._current()
        words, by_artist, by_genre = _fold(query or "").split(), _fold(artist or ""), _fold(genre or "")
        found = [
            a
            for a in snapshot.albums.values()
            if self._matches(snapshot.album_text[a.album_id], words, by_artist, by_genre)
        ]
        return {
            "albums": [a.to_dict() for a in self._page(found, limit, offset)],
            "total": len(found),
            "limit": limit,
            "offset": offset,
            **state,
        }

    def songs(
        self,
        query: str | None = None,
        album_id: str | None = None,
        artist: str | None = None,
        genre: str | None = None,
        *,
        limit: int = DEFAULT_PAGE,
        offset: int = 0,
    ) -> dict:
        """Songs in album order. An unknown `album_id` matches nothing."""
        snapshot, state = self._current()
        words, by_artist, by_genre = _fold(query or "").split(), _fold(artist or ""), _fold(genre or "")
        if album_id:
            album = snapshot.albums.get(album_id)
            candidates = list(album.songs) if album else []
        else:
            candidates = snapshot.songs
        found = [
            s for s in candidates if self._matches(snapshot.song_text[s.path], words, by_artist, by_genre)
        ]
        return {
            "songs": [s.to_dict() for s in self._page(found, limit, offset)],
            "total": len(found),
            "limit": limit,
            "offset": offset,
            **state,
        }

    def album(self, album_id: str) -> Album:
        """One album for adding: only from a complete scan, every song present."""
        return self.get_albums([album_id])[album_id]

    def get_albums(self, album_ids: Sequence[str]) -> dict[str, Album]:
        """Several albums by id, sharing one wait and at most one rescan.

        A `LibraryError` raised here carries the `album_id` it is about.
        """
        wanted = list(dict.fromkeys(album_ids))
        if not wanted:
            return {}
        self._await(self._request_scan(fresh=False))
        snapshot = self._complete_snapshot(wanted[0])
        missing = [i for i in wanted if i not in snapshot.albums]
        if missing:
            number = self._request_scan(fresh=True)
            self._await(number)
            with self._cond:
                done = self._completed >= number
            if not done:
                raise self._scanning(missing[0])
            snapshot = self._complete_snapshot(missing[0])
            for album_id in missing:
                if album_id not in snapshot.albums:
                    raise self._about(UnknownAlbum(f"unknown album_id {album_id!r}"), album_id)
        albums = {i: snapshot.albums[i] for i in wanted}
        for album_id, album in albums.items():
            for song in album.songs:
                if not (self.contains(song.file) and song.file.is_file()):
                    error = SongNotFound(f"song is no longer there: {song.path!r}")
                    raise self._about(error, album_id)
        return albums

    @staticmethod
    def _about(error: LibraryError, album_id: str) -> LibraryError:
        error.album_id = album_id
        return error

    def _scanning(self, album_id: str) -> LibraryError:
        error = LibraryScanning("the music library is still scanning; try again shortly")
        return self._about(error, album_id)

    def _complete_snapshot(self, album_id: str) -> _Snapshot:
        with self._cond:
            snapshot = self._snapshot
        if snapshot is None:
            raise self._scanning(album_id)
        return snapshot
