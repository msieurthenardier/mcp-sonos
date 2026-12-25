"""Library tools and `file` / `album` playlist items."""

from __future__ import annotations

import asyncio
import threading
import time

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from mcp_sonos import controller as controller_mod
from mcp_sonos import playlists as playlists_mod
from mcp_sonos._tags import read_tags
from mcp_sonos.controller import SonosController
from mcp_sonos.library import MusicLibrary, Root
from mcp_sonos.playlists import MAX_SONGS_PER_ADD, PlaylistError, PlaylistManager
from mcp_sonos.server import register_tools
from tests import _media as m
from tests.test_playlist_voice_items import HOST, PORT, VOICE_URL, GatedFake, finish, wait_gone


def _put(root, relative, **tags):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(m.mp3(4, **tags))
    return path


@pytest.fixture
def music(tmp_path):
    folder = tmp_path / "Music"
    for disc, track in [(2, 1), (1, 2), (1, 1)]:
        _put(folder, f"Set/CD{disc}/{track}.mp3", title=f"d{disc}t{track}", album="Set",
             album_artist="Band", artist="Band", disc=disc, track=track)
    _put(folder, "Other/x.mp3", title="Ex", album="Other", album_artist="Solo")
    return folder


class Made:
    """A manager over a real library, recording synthesis and registration."""

    def __init__(self, music, **library_kwargs):
        self.library = MusicLibrary([Root("Music", music.resolve())], **library_kwargs)
        self.spoken: list[str] = []
        self.registered: list = []
        self.speaker = GatedFake(player_name="Kitchen", uid="RINCON_T1")

        def synthesize(text, voice):
            self.spoken.append(text)
            return VOICE_URL

        def register(path):
            self.registered.append(path)
            return f"http://{HOST}:{PORT}/m/{path.parent.name}-{path.name}"

        self.mgr = PlaylistManager(
            resolve_coordinator=lambda name: (self.speaker, self.speaker),
            host_ip=HOST,
            audio_port=PORT,
            synthesize_voice=synthesize,
            library=self.library,
            register_file=register,
        )
        self.mgr.create("p")

    def album_id(self, title):
        return next(a["album_id"] for a in self.library.albums()["albums"] if a["album"] == title)

    def items(self):
        return self.mgr.get("p").to_dict()["items"]

    def assert_untouched(self):
        assert (self.items(), self.spoken, self.registered) == ([], [], [])


@pytest.fixture
def made(music):
    built: list[Made] = []

    def _make(**kwargs):
        built.append(Made(music, **kwargs))
        return built[-1]

    yield _make
    for one in built:
        one.library.close()


# ---- adding ------------------------------------------------------------------


def test_one_call_mixes_all_four_and_albums_play_in_order(made):
    t = made()
    t.mgr.add_many("p", [
        {"text": "hello"},
        {"album": t.album_id("Set")},
        {"url": "http://ext.example/1.mp3", "title": "web"},
        {"file": "Music/Other/x.mp3"},
    ])
    items = t.items()
    assert [i["title"] for i in items] == ["DJ: hello", "d1t1", "d1t2", "d2t1", "web", "Ex"]
    assert [i["kind"] for i in items] == ["voice"] + ["track"] * 5
    assert items[1] == {
        "id": items[1]["id"], "kind": "track", "url": f"http://{HOST}:{PORT}/m/CD1-1.mp3", "title": "d1t1",
        "artist": "Band", "album": "Set", "duration": 0.1, "file": "Music/Set/CD1/1.mp3",
    }
    assert set(items[4]) == {"id", "kind", "url", "title"}
    assert set(items[0]) == {"id", "kind", "url", "title", "text"}
    assert "artist" not in items[5]  # untagged: left out


def test_single_add_and_adding_an_album_twice(made, music):
    t = made()
    album = t.album_id("Set")
    t.mgr.add("p", album=album)
    t.mgr.add("p", album=album)
    t.mgr.add("p", file=str(music / "Other" / "x.mp3"), title="mine")
    stored = t.mgr.get("p").items
    assert len(stored) == 7 and len({id(i) for i in stored}) == 7
    assert stored[-1].title == "mine" and stored[-1].file == "Music/Other/x.mp3"


@pytest.mark.parametrize(
    "item,needle",
    [
        ({"album": "000000000000"}, "000000000000"),
        ({"file": "Music/none.mp3"}, "none.mp3"),
        ({"file": "Music/../../etc/passwd"}, "outside"),
        ({"file": "Music/Other/x.mp3", "album": "abc"}, "exactly one"),
        ({"url": "http://ext.example/1.mp3", "file": "Music/Other/x.mp3"}, "exactly one"),
        ({"album": "abc", "title": "t"}, "'title'"),
        ({"album": 5}, "album must be a string"),
        ({"file": ""}, "needs a non-empty"),
    ],
)
def test_invalid_item_changes_nothing_and_is_named(made, item, needle):
    t = made()
    good = [{"text": "one"}, {"file": "Music/Other/x.mp3"}, {"album": t.album_id("Set")}]
    with pytest.raises(PlaylistError) as error:
        t.mgr.add_many("p", [*good, item])
    assert str(error.value).startswith("items[3]: ") and needle in str(error.value)
    t.assert_untouched()


def test_vanished_album_song_is_named(made, music):
    t = made()
    good, bad = t.album_id("Other"), t.album_id("Set")
    (music / "Set" / "CD1" / "2.mp3").unlink()
    with pytest.raises(PlaylistError, match=r"items\[1\]: .*Music/Set/CD1/2.mp3"):
        t.mgr.add_many("p", [{"album": good}, {"album": bad}])
    t.assert_untouched()


def test_more_than_500_songs(made):
    t = made()
    album = t.album_id("Set")
    fits = MAX_SONGS_PER_ADD // 3
    with pytest.raises(PlaylistError, match=rf"items\[{fits + 1}\]: .*at most 500"):
        t.mgr.add_many("p", [{"text": "hi"}] + [{"album": album}] * (fits + 1))
    t.assert_untouched()
    t.mgr.add_many("p", [{"album": album}] * fits + [{"file": "Music/Other/x.mp3"}] * 2)
    assert len(t.items()) == 500


def test_scan_still_running(made):
    gate = threading.Event()

    def reader(path):
        assert gate.wait(10)
        return read_tags(path)

    t = made(reader=reader, wait_seconds=0.2)
    try:
        with pytest.raises(PlaylistError, match=r"items\[1\]: .*still scanning"):
            t.mgr.add_many("p", [{"text": "hi"}, {"album": "abc"}])
        t.assert_untouched()
    finally:
        gate.set()


def test_batch_shares_one_wait_and_one_rescan(made):
    t = made(wait_seconds=5)
    album = t.album_id("Set")
    before = t.library._completed
    with pytest.raises(PlaylistError, match=r"items\[1\]: .*unknown album_id 'a1'"):
        t.mgr.add_many("p", [{"album": album}, {"album": "a1"}, {"album": "a2"}, {"album": "a1"}])
    assert t.library._completed == before + 1
    calls = []
    real = t.library.get_albums
    t.library.get_albums = lambda ids: calls.append(ids) or real(ids)
    t.mgr.add_many("p", [{"album": album}, {"album": album}])
    assert len(calls) == 1


def test_slow_rescan_waits_only_once(made):
    gate = threading.Event()
    gate.set()

    def reader(path):
        assert gate.wait(10)
        return read_tags(path)

    t = made(reader=reader, wait_seconds=0.4)
    t.library.folders()
    gate.clear()
    _put(t.library.roots[0].path, "New/n.mp3")
    started = time.monotonic()
    with pytest.raises(PlaylistError, match="still scanning"):
        t.mgr.add_many("p", [{"album": "a1"}, {"album": "a2"}, {"album": "a3"}])
    assert time.monotonic() - started < 1.0
    gate.set()


def test_synthesis_failure_registers_nothing(made):
    t = made()

    def fail(text, voice):
        raise RuntimeError("no voice")

    t.mgr._synthesize_voice = fail
    with pytest.raises(PlaylistError, match=r"items\[1\]: voice synthesis failed"):
        t.mgr.add_many("p", [{"file": "Music/Other/x.mp3"}, {"text": "hi"}])
    assert t.items() == [] and t.registered == []


def test_resolving_happens_outside_the_manager_lock(made):
    t = made()
    real = t.library.get_albums

    def check(ids):
        assert not t.mgr._lock.locked()
        return real(ids)

    t.library.get_albums = check
    t.mgr.add("p", album=t.album_id("Set"))


def test_manager_without_a_library(made):
    mgr = PlaylistManager(resolve_coordinator=lambda name: None)
    mgr.create("p")
    with pytest.raises(PlaylistError, match="unavailable"):
        mgr.add("p", file="Music/x.mp3")


# ---- playback ----------------------------------------------------------------


def test_library_playlist_uses_the_worker_and_plays_appended_songs(made, monkeypatch):
    monkeypatch.setattr(playlists_mod, "POLL_INTERVAL", 0.005)
    t = made()
    t.mgr.add("p", file="Music/Set/CD1/1.mp3")
    try:
        result = t.mgr.play("Kitchen", "p")
        assert result["engine"] == "worker" and result["first_item"]["file"] == "Music/Set/CD1/1.mp3"
        assert t.speaker.wait_plays(1)
        t.mgr.add("p", album=t.album_id("Other"))
        t.speaker.release()
        assert t.speaker.wait_plays(2)
        t.speaker.release()
        assert wait_gone(t.mgr, t.speaker)
        assert t.speaker.uris() == [i["url"] for i in t.items()]
    finally:
        finish(t.mgr, t.speaker)


# ---- MCP tools ---------------------------------------------------------------


@pytest.fixture
def client_call(monkeypatch, tmp_path, music):
    """Call tools on an in-process MCP server over a real controller."""
    monkeypatch.setenv("AUDIO_MEDIA_ROOT", str(music))
    monkeypatch.setattr(controller_mod.AudioHost, "start", lambda self: None)
    controller = SonosController(cache_dir=tmp_path)
    mcp = FastMCP("t")
    register_tools(mcp, controller)

    def call(tool, args=None):
        async def go():
            async with Client(mcp) as client:
                return (await client.call_tool(tool, args or {})).data

        return asyncio.run(go())

    yield call
    controller.library.close()


def test_library_tools(client_call, music):
    (music / "bad.mp3").write_bytes(b"junk")
    folders = client_call("library_folders")
    assert folders["folders"] == [{"name": "Music", "songs": 5}]
    assert (folders["unreadable_total"], folders["limit"], folders["offset"]) == (1, 50, 0)
    assert "total" not in folders
    assert folders["unreadable"][0]["path"] == "Music/bad.mp3"

    albums = client_call("library_albums", {"artist": "band"})
    (album,) = albums["albums"]
    assert (album["album"], album["songs"], albums["total"]) == ("Set", 3, 1)

    songs = client_call("library_songs", {"album_id": album["album_id"], "limit": 2, "offset": 1})
    assert [s["title"] for s in songs["songs"]] == ["d1t2", "d2t1"]
    assert songs["total"] == 3
    assert client_call("library_songs", {"query": "ex solo"})["total"] == 1

    _put(music, "late.mp3")
    assert client_call("library_folders", {"refresh": True})["folders"][0]["songs"] == 6
    for tool in ("library_folders", "library_albums", "library_songs"):
        for bad in ({"limit": 0}, {"limit": 201}, {"offset": -1}):
            with pytest.raises(ToolError):
                client_call(tool, bad)


def test_playlist_tools_take_file_and_album(client_call):
    client_call("playlist_create", {"name": "p"})
    album = client_call("library_albums", {"query": "set"})["albums"][0]["album_id"]
    added = client_call("playlist_add", {"name": "p", "album": album})
    assert added["count"] == 3
    added = client_call("playlist_add", {"name": "p", "file": "Music/Other/x.mp3"})
    assert added["items"][-1]["url"].rsplit("/", 2)[1] == "m"
    added = client_call(
        "playlist_add_many",
        {"name": "p", "items": [{"album": album}, {"file": "Music/Other/x.mp3"}]},
    )
    assert added["count"] == 8
    with pytest.raises(ToolError, match=r"items\[1\]"):
        client_call("playlist_add_many", {"name": "p", "items": [{"album": album}, {"file": "no/x.mp3"}]})
    with pytest.raises(ToolError, match="exactly one"):
        client_call("playlist_add", {"name": "p", "album": album, "file": "Music/Other/x.mp3"})
    assert client_call("playlist_get", {"name": "p"})["count"] == 8
