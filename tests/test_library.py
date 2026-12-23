"""MusicLibrary: folder settings, scanning, grouping, search, and lookups."""

from __future__ import annotations

import os
import threading
import time

import pytest

from mcp_sonos import library as lib
from mcp_sonos._tags import read_tags
from mcp_sonos.library import (
    LibraryError, LibraryScanning, MusicLibrary, Root, SongNotFound, UnknownAlbum, parse_roots,
)
from tests import _media as m


def _put(root, relative, **tags):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(m.mp3(4, **tags) if path.suffix.lower() == ".mp3" else m.wav(seconds=0.1))
    return path


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Reader:
    """`read_tags` that counts calls and can be held."""

    def __init__(self):
        self.calls: list[str] = []
        self.gate = threading.Event()
        self.gate.set()
        self.hold: str | None = None  # hold only names containing this

    def __call__(self, path):
        self.calls.append(path.name)
        if self.hold is None or self.hold in path.name:
            assert self.gate.wait(10)
        return read_tags(path)


@pytest.fixture
def made():
    libraries: list[MusicLibrary] = []
    readers: list[Reader] = []

    def _make(*folders, reader=None, **kwargs):
        reader = reader or Reader()
        library = MusicLibrary([Root(f.name, f.resolve()) for f in folders], reader=reader, **kwargs)
        libraries.append(library)
        if isinstance(reader, Reader):
            readers.append(reader)
        return library

    yield _make
    for reader in readers:
        reader.gate.set()
    for library in libraries:
        library.close()


@pytest.fixture
def music(tmp_path):
    folder = tmp_path / "Music"
    folder.mkdir()
    return folder


def _paths(result):
    return [s["path"] for s in result["songs"]]


# ---- settings ----------------------------------------------------------------


def test_parse_roots_under_compose():
    value = os.pathsep.join(["/media", "/media2", "/media3", "/media4", "/media5", "/media6"])
    roots = parse_roots({
        "AUDIO_MEDIA_ROOT": value,
        "MEDIA_DIR": "./media",
        "MEDIA_DIR_2": "D:\\My Stuff\\Music\\",
        "MEDIA_DIR_3": "/srv/a & b, c/Music",
        "MEDIA_DIR_4": "D:\\",
        "MEDIA_DIR_5": "  ",
    })
    assert [r.name for r in roots] == ["media", "Music", "Music (2)", "D", "media5", "media6"]
    assert [r.hide_when_empty for r in roots] == [False, False, False, False, True, True]


def test_unused_mounts_take_no_names():
    value = os.pathsep.join(["/media", "/media2", "/media3"])
    roots = parse_roots({"AUDIO_MEDIA_ROOT": value, "MEDIA_DIR": "/x/Music", "MEDIA_DIR_3": "/x/media2"})
    assert [r.name for r in roots] == ["Music", "media2 (2)", "media2"]


def test_unknown_folder_error_omits_unused_mounts(made, music, tmp_path):
    (tmp_path / "unused").mkdir()
    library = MusicLibrary([Root("Music", music.resolve()), Root("unused", tmp_path / "unused", True)])
    for _ in range(2):  # before any scan, and after one
        with pytest.raises(SongNotFound) as error:
            library.song("Nope/a.mp3")
        assert "'Music'" in str(error.value) and "unused" not in str(error.value)
        library.folders()
    library.close()


def test_parse_roots_from_source_ignores_media_dir(tmp_path):
    a, b = tmp_path / "one" / "Music", tmp_path / "two" / "Music"
    value = os.pathsep.join(["", str(a), "", str(b)])
    roots = parse_roots({"AUDIO_MEDIA_ROOT": value, "MEDIA_DIR_2": "/x/Other"})
    assert [(r.name, r.hide_when_empty) for r in roots] == [("Music", False), ("Music (2)", False)]


def test_parse_roots_matches_variables_by_position():
    value = os.pathsep.join(["", "/media2"])
    roots = parse_roots({"AUDIO_MEDIA_ROOT": value, "MEDIA_DIR_2": "/x/Jazz"})
    assert [r.name for r in roots] == ["Jazz"]


@pytest.mark.parametrize("value", [None, "", "  ", os.pathsep])
def test_parse_roots_unset_or_empty(value):
    env = {} if value is None else {"AUDIO_MEDIA_ROOT": value}
    assert parse_roots(env) == []


def test_empty_missing_and_unused_folders(made, tmp_path, music, monkeypatch):
    _put(music, "a.mp3")
    for name in ("empty", "unused", "locked"):
        (tmp_path / name).mkdir()
    library = MusicLibrary([
        Root("Music", music.resolve()),
        Root("empty", tmp_path / "empty"),
        Root("unused", tmp_path / "unused", hide_when_empty=True),
        Root("gone", tmp_path / "gone"),
        Root("locked", tmp_path / "locked"),
    ])
    real = os.scandir

    def scandir(path):
        if str(path).endswith("locked"):
            raise PermissionError(13, "Permission denied")
        return real(path)

    monkeypatch.setattr(lib.os, "scandir", scandir)
    folders = {f["name"]: f for f in library.folders()["folders"]}
    library.close()
    assert list(folders) == ["Music", "empty", "gone", "locked"]
    assert folders["Music"] == {"name": "Music", "songs": 1}
    assert "mistyped" in folders["empty"]["hint"] and "error" not in folders["empty"]
    assert "does not exist" in folders["gone"]["hint"]
    assert "cannot be read" in folders["locked"]["error"]


def test_no_folders(made):
    library = made()
    assert library.folders()["folders"] == [] and library.songs()["total"] == 0
    with pytest.raises(LibraryError, match="AUDIO_MEDIA_ROOT"):
        library.song("a/b.mp3")


def test_constructing_does_not_scan(made, music):
    _put(music, "a.mp3")
    reader = Reader()
    before = threading.active_count()
    made(music, reader=reader)
    assert threading.active_count() == before and reader.calls == []


# ---- scanning ----------------------------------------------------------------


def test_only_the_five_extensions_in_any_case(made, music):
    for name in ["a.MP3", "b.Wav", "c.flac", "d.M4a", "e.ogg"]:
        _put(music, name)
    (music / "cover.jpg").write_bytes(b"x")
    (music / "notes.txt").write_bytes(b"x")
    os.mkfifo(music / "pipe.mp3")
    assert made(music).songs()["total"] == 5


def test_links_are_not_followed_out_of_a_folder(made, music, tmp_path):
    outside = tmp_path / "outside"
    _put(outside, "secret.mp3")
    _put(music, "in.mp3")
    (music / "dir").symlink_to(outside, target_is_directory=True)
    (music / "file.mp3").symlink_to(outside / "secret.mp3")
    (music / "alias.mp3").symlink_to(music / "in.mp3")
    assert sorted(_paths(made(music).songs())) == ["Music/alias.mp3", "Music/in.mp3"]


def test_names_that_are_not_text_are_skipped(made, music):
    _put(music, "ok.mp3")
    with open(os.path.join(os.fsencode(music), b"bad\xff.mp3"), "wb") as handle:
        handle.write(m.mp3(4))
    assert _paths(made(music).songs()) == ["Music/ok.mp3"]


def test_rescan_after_add_change_delete_reads_only_what_changed(made, music):
    reader, clock = Reader(), Clock()
    a = _put(music, "a.mp3", title="one")
    b = _put(music, "b.mp3", title="two")
    library = made(music, reader=reader, clock=clock)
    assert library.songs()["total"] == 2
    reader.calls.clear()
    _put(music, "a.mp3", title="changed title")
    b.unlink()
    _put(music, "c.mp3", title="three")
    # Within 60 s of the last scan, the index is used as it is.
    clock.now += 59
    assert [s["title"] for s in library.songs()["songs"]] == ["one", "two"]
    assert reader.calls == []
    clock.now += 2
    assert [s["title"] for s in library.songs()["songs"]] == ["changed title", "three"]
    assert sorted(reader.calls) == ["a.mp3", "c.mp3"]
    assert a.exists()


def test_refresh_rescans_at_once(made, music):
    library = made(music)
    assert library.folders()["folders"][0]["songs"] == 0
    _put(music, "a.mp3")
    assert library.folders()["folders"][0]["songs"] == 0
    assert library.folders(refresh=True)["folders"][0]["songs"] == 1


def test_first_scan_still_running(made, music):
    _put(music, "fast.mp3")
    _put(music, "slow.mp3")
    reader = Reader()
    reader.hold = "slow"
    reader.gate.clear()
    library = made(music, reader=reader, wait_seconds=0.3)
    library.start()
    result = library.songs()
    assert result["scanning"] is True and "incomplete" in result["note"]
    assert _paths(result) == ["Music/fast.mp3"]
    assert "hint" not in library.folders()["folders"][0]
    # A song is read directly without waiting; an album is refused.
    album_id = library.song("Music/fast.mp3").album_id
    with pytest.raises(LibraryScanning, match="still scanning"):
        library.album(album_id)
    reader.gate.set()
    assert library.album(album_id).songs
    done = library.songs()
    assert done["scanning"] is False and "note" not in done and done["total"] == 2


def test_waits_for_a_scan_then_answers_from_the_last_index(made, music):
    _put(music, "a.mp3")
    reader, clock = Reader(), Clock()
    library = made(music, reader=reader, clock=clock, wait_seconds=0.3)
    assert library.songs()["total"] == 1
    _put(music, "b.mp3")
    reader.gate.clear()
    clock.now += 61
    started = time.monotonic()
    result = library.songs()
    assert 0.25 < time.monotonic() - started < 2
    assert (result["total"], result["scanning"]) == (1, True)
    results = []
    threads = [threading.Thread(target=lambda: results.append(library.songs()["total"])) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert results == [1] * 8
    reader.gate.set()
    assert library.songs()["total"] == 2
    assert lib.WAIT_SECONDS == 10.0 and lib.STALE_SECONDS == 60.0


def test_concurrent_queries_during_scans(made, music):
    for i in range(60):
        _put(music, f"{i:02}.mp3", album="A", album_artist="B")
    clock = Clock()
    library = made(music, clock=clock)
    assert library.songs()["total"] == 60
    errors, totals = [], set()

    def query():
        try:
            for _ in range(15):
                clock.now += 61
                totals.add(library.songs()["total"])
                totals.add(library.albums()["albums"][0]["songs"])
        except Exception as e:  # pragma: no cover
            errors.append(e)

    threads = [threading.Thread(target=query) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert errors == [] and totals == {60}


def test_unreadable_files_are_reported_and_retried(made, music):
    _put(music, "a.mp3")
    (music / "broken.mp3").write_bytes(b"junk")
    library = made(music)
    result = library.folders()
    assert result["unreadable_total"] == 1 and result["unreadable"][0]["path"] == "Music/broken.mp3"
    assert library.folders(limit=1, offset=1)["unreadable"] == []
    assert library.songs()["total"] == 2  # still listed and playable


def test_one_failing_file_never_ends_a_scan(made, music):
    _put(music, "a.mp3")
    _put(music, "boom.mp3")

    def reader(path):
        if path.name == "boom.mp3":
            raise OSError("boom")
        return read_tags(path)

    result = made(music, reader=reader).folders()
    assert result["folders"][0]["songs"] == 1 and result["unreadable"][0]["path"] == "Music/boom.mp3"


# ---- grouping ----------------------------------------------------------------


def test_discs_in_subfolders_join_and_sort(made, music):
    for disc in (1, 2):
        for track in (10, 2):
            _put(music, f"Set/CD{disc}/{track}.mp3", album="Set", album_artist="Band", disc=disc, track=track)
    library = made(music)
    (album,) = library.albums()["albums"]
    assert (album["album"], album["artist"], album["songs"]) == ("Set", "Band", 4)
    assert [(s["disc"], s["track"]) for s in library.songs(album_id=album["album_id"])["songs"]] == [
        (1, 2), (1, 10), (2, 2), (2, 10)]


def test_untagged_disc_folders_stay_apart(made, music):
    for directory in ("CD10", "CD2", "CD1"):
        for name in ("2 second.mp3", "1 first.mp3"):
            _put(music, f"Set/{directory}/{name}", album="Set", album_artist="Band")
    library = made(music)
    (album,) = library.albums()["albums"]
    assert _paths(library.songs(album_id=album["album_id"])) == [
        f"Music/Set/CD{d}/{n}" for d in (1, 2, 10) for n in ("1 first.mp3", "2 second.mp3")]


def test_compilations_untagged_folders_and_fallbacks(made, music):
    _put(music, "Hits/01 - x.mp3", album="Hits", artist="One")
    _put(music, "Hits/02 - y.mp3", album="Hits", artist="Two")
    _put(music, "Other/x.mp3", album="Hits", artist="One")  # another directory
    _put(music, "Loose Songs/03. Third Song.mp3")
    _put(music, "Loose Songs/1-04 Fourth.mp3")
    _put(music, "root.mp3")
    library = made(music)
    albums = {(a["album"], a["artist"], a["songs"]) for a in library.albums()["albums"]}
    assert albums == {
        ("Hits", "Various Artists", 2), ("Hits", "One", 1),
        ("Loose Songs", "Various Artists", 2), ("Music", "Various Artists", 1),
    }
    loose = library.songs(query="loose")["songs"]
    assert [(s["title"], s["track"]) for s in loose] == [("Third Song", 3), ("Fourth", 4)]


def test_album_ids_survive_rescans_and_restarts(made, music):
    _put(music, "A/a.mp3", album="A", album_artist="B")
    first = made(music)
    ids = [a["album_id"] for a in first.albums()["albums"]]
    first.folders(refresh=True)
    assert [a["album_id"] for a in first.albums()["albums"]] == ids
    assert [a["album_id"] for a in made(music).albums()["albums"]] == ids


# ---- search and paging ---------------------------------------------------------


def test_search_ignores_case_and_accents_and_pages(made, music):
    _put(music, "A/1.mp3", title="Café Night", album="Première", album_artist="Zoë", genre="Jazz", track=1)
    _put(music, "A/2.mp3", title="Day", album="Première", album_artist="Zoë", genre="Jazz", track=2)
    _put(music, "B/1.mp3", title="Cafe", album="Other", artist="Someone", genre="Rock")
    library = made(music)
    assert library.songs(query="CAFE premiere")["total"] == 1
    assert library.songs(query="cafe")["total"] == 2
    assert library.songs(query="cafe zoe jazz")["total"] == 1
    assert library.songs(artist="zoe")["total"] == 2
    assert library.songs(genre="rock")["total"] == 1
    assert library.albums(query="night")["total"] == 1
    assert library.albums(artist="someone")["albums"][0]["album"] == "Other"
    assert library.albums(genre="JAZZ")["albums"][0]["duration"] > 0
    assert library.songs(album_id="nope")["total"] == 0
    page = library.songs(limit=1, offset=1)
    assert (page["total"], page["limit"], page["offset"], len(page["songs"])) == (3, 1, 1, 1)
    assert set(page["songs"][0]) == {"path", "title", "artist", "album", "disc", "track", "duration"}
    for bad in ({"limit": 0}, {"limit": 201}, {"offset": -1}):
        with pytest.raises(LibraryError):
            library.songs(**bad)


# ---- lookups -----------------------------------------------------------------


def test_unknown_album_id_triggers_one_rescan(made, music):
    _put(music, "A/a.mp3", album="A", album_artist="B")
    library = made(music)
    library.folders()
    _put(music, "N/n.mp3", album="New", album_artist="B")
    new_id = library.song("Music/N/n.mp3").album_id
    assert library.album(new_id).title == "New"
    scans = library._completed
    with pytest.raises(UnknownAlbum):
        library.album("000000000000")
    assert library._completed == scans + 1


def test_album_with_a_vanished_song_fails_by_name(made, music):
    _put(music, "A/a.mp3", album="A", album_artist="B")
    b = _put(music, "A/b.mp3", album="A", album_artist="B")
    library = made(music)
    album_id = library.albums()["albums"][0]["album_id"]
    b.unlink()
    with pytest.raises(SongNotFound, match="Music/A/b.mp3"):
        library.album(album_id)


def test_song_reads_an_unindexed_or_changed_file(made, music):
    library = made(music)
    library.folders()
    _put(music, "new.mp3", title="fresh")
    assert library.song("Music/new.mp3").title == "fresh"
    _put(music, "new.mp3", title="fresher still")
    assert library.song(str(music / "new.mp3")).title == "fresher still"


def test_locate_refuses_escapes(made, music, tmp_path):
    other = tmp_path / "Other"
    _put(other, "o.mp3")
    _put(tmp_path, "secret.mp3")
    _put(music, "a.mp3")
    (music / "link.mp3").symlink_to(tmp_path / "secret.mp3")
    (music / "note.txt").write_text("x")
    library = made(music, other)
    for path in ["Music/../secret.mp3", "Music/link.mp3", "Music/../Other/o.mp3",
                 str(tmp_path / "secret.mp3"), str(music / ".." / "secret.mp3"), str(music / "link.mp3")]:
        with pytest.raises(LibraryError, match="outside"):
            library.locate(path)
    for path in ["Music/none.mp3", "Nope/a.mp3", "Music", "Music/", "a.mp3", str(music), "Music/\0.mp3"]:
        with pytest.raises(FileNotFoundError):
            library.locate(path)
    with pytest.raises(LibraryError, match="unsupported extension"):
        library.locate("Music/note.txt")
    assert library.song("Music/./a.mp3").path == "Music/a.mp3"
    assert library.song(str(other / "o.mp3")).path == "Other/o.mp3"
