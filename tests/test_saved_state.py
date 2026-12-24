"""Playlists saved in `MCP_STATE_DIR` and loaded again."""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import stat
import threading
from pathlib import Path

import pytest
from fastmcp import Client, FastMCP

from mcp_sonos import _store, server
from mcp_sonos import controller as controller_mod
from mcp_sonos import playlists as playlists_mod
from mcp_sonos._startup import StartupError
from mcp_sonos._store import Store
from mcp_sonos.audio_host import _pick_port
from mcp_sonos.controller import SonosController
from mcp_sonos.playlists import PlaylistError
from tests import _media as m
from tests.test_playlist_voice_items import GatedFake, finish, wait_gone

WEB = "http://ext.example/1.mp3"


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(playlists_mod, "POLL_INTERVAL", 0.005)


@pytest.fixture
def spoken(monkeypatch):
    """Piper replaced: each synthesis writes its file and is recorded."""
    calls: list[str] = []

    def synthesize(text, cache_dir, name=None, **kw):
        out = Path(cache_dir) / (name or f"tts_{len(text)}.wav")
        if not out.exists():
            calls.append(text)
            out.write_bytes(b"RIFF" + text.encode())
        return out

    monkeypatch.setattr(controller_mod, "synthesize", synthesize)
    return calls


@pytest.fixture
def music(tmp_path, monkeypatch):
    folder = tmp_path / "Music"
    folder.mkdir()
    for track in (1, 2):
        (folder / f"{track}.mp3").write_bytes(
            m.mp3(4, title=f"t{track}", album="Set", artist="Band", track=track)
        )
    monkeypatch.setenv("AUDIO_MEDIA_ROOT", str(folder))
    return folder


@pytest.fixture
def state(tmp_path, monkeypatch):
    folder = tmp_path / "state"
    monkeypatch.setenv("MCP_STATE_DIR", str(folder))
    return folder


@pytest.fixture
def start(monkeypatch, tmp_path, music, state, spoken):
    """A controller on the same folders each time; the port stays closed."""
    monkeypatch.setattr(controller_mod.AudioHost, "start", lambda self: None)
    made: list[SonosController] = []

    def _start(**kw):
        kw.setdefault("audio_port", 8765)
        made.append(SonosController(cache_dir=tmp_path / "cache", **kw))
        return made[-1]

    yield _start
    for one in made:
        one.store.close()
        one.library.close()


def saved(ctl, name="p"):
    """The response for a playlist, once it is written."""
    return ctl.playlists.respond(ctl.playlists.get(name))


def fill(ctl):
    pm = ctl.playlists
    pm.create("p")
    pm.add_many("p", [{"url": WEB, "title": "web"}, {"text": "hello"}, {"file": "Music/2.mp3"}])
    (album,) = ctl.library.albums()["albums"]
    pm.add("p", album=album["album_id"])
    return pm


def test_every_kind_comes_back_in_order_with_its_ids_at_the_new_address(start, state):
    first = start()
    pm = fill(first)
    song_url = pm.get("p").items[2].url
    speech_url = pm.get("p").items[1].url
    pm.add("p", url=song_url, title="again")  # our own URL: saved as the song
    pm.add("p", url=speech_url)  # and a speech file as a track
    pm.create("empty")
    before = saved(first)

    assert "saved" not in before
    assert before["items"][-2]["file"] == "Music/2.mp3"
    assert before["items"][-1]["kind"] == "track"
    on_disk = (state / "playlists.json").read_text()
    assert "127.0.0.1" not in on_disk and WEB in on_disk
    assert stat.S_IMODE(state.stat().st_mode) == 0o700

    after = saved(start())
    assert after == before

    moved = start(audio_port=8767)
    items = saved(moved)["items"]
    assert [i["id"] for i in items] == [i["id"] for i in before["items"]]
    assert items[0]["url"] == WEB
    assert [i["url"] for i in items[1:]] == [
        i["url"].replace(":8765/", ":8767/") for i in before["items"][1:]
    ]
    assert moved.playlists.list_all() == [{"name": "empty", "count": 0}, {"name": "p", "count": len(items)}]


def test_remove_clear_and_delete_are_saved(start):
    first = start()
    pm = first.playlists
    for name in ("a", "b", "c"):
        pm.create(name)
        pm.add_many(name, [{"url": WEB}, {"url": WEB, "title": "two"}])
    pm.remove("a", 0)
    pm.clear("b")
    pm.delete("c")
    assert first.store.wait() is None

    again = start().playlists
    assert again.list_all() == [{"name": "a", "count": 1}, {"name": "b", "count": 0}]
    assert again.get("a").items[0].title == "two"


def test_song_urls_follow_the_secret(start, state, caplog):
    caplog.set_level(logging.DEBUG)

    def url():
        ctl = start()
        return ctl.audio.register(ctl.library.song("Music/1.mp3").file)

    first = url()
    secret = (state / "secret").read_bytes()
    assert len(secret) == 32 and stat.S_IMODE((state / "secret").stat().st_mode) == 0o600
    assert url() == first

    (state / "secret").write_bytes(b"short")
    assert url() != first
    assert len((state / "secret").read_bytes()) == 32
    assert [p.read_bytes() for p in state.glob("secret.bad-*")] == [b"short"]
    assert secret.hex() not in caplog.text and repr(secret) not in caplog.text


def test_a_secret_that_cannot_be_moved_aside_gives_a_per_process_one(tmp_path, caplog):
    (tmp_path / "secret").write_bytes(b"short")
    tmp_path.chmod(0o500)
    try:
        store = Store(tmp_path)
        assert len({store.secret(), store.secret()}) == 2
    finally:
        tmp_path.chmod(0o700)
    assert (tmp_path / "secret").read_bytes() == b"short"
    assert "cannot save the URL secret" in caplog.text


def test_songs_answer_from_the_first_moment(start, monkeypatch):
    first = start()
    first.playlists.create("p")
    first.playlists.add("p", file="Music/1.mp3")
    url = first.playlists.get("p").items[0].url
    assert first.store.wait() is None
    monkeypatch.undo()  # the real `AudioHost.start`
    monkeypatch.setenv("AUDIO_MEDIA_ROOT", str(first.library.roots[0].path))
    monkeypatch.setenv("MCP_STATE_DIR", str(first.store.folder))

    port = _pick_port()
    seen = []
    real = controller_mod.MusicLibrary.path_of

    def path_of(self, path):
        with socket.socket() as s:
            seen.append(s.connect_ex(("127.0.0.1", port)) != 0)
        return real(self, path)

    monkeypatch.setattr(controller_mod.MusicLibrary, "path_of", path_of)
    ctl = SonosController(cache_dir=first.cache_dir.parent, audio_port=port)
    try:
        assert seen == [True]  # closed while loading
        with socket.create_connection(("127.0.0.1", port), 2) as s:
            path = url.split(":8765", 1)[1]
            s.sendall(f"HEAD {path} HTTP/1.0\r\n\r\n".encode())
            assert s.recv(100).split()[1] == b"200"
    finally:
        ctl.audio.stop()
        ctl.store.close()


def test_a_missing_song_stays_and_returns(start, music):
    first = start()
    first.playlists.create("p")
    first.playlists.add_many("p", [{"file": "Music/1.mp3"}, {"file": "Music/2.mp3"}])
    before = saved(first)
    data = (music / "1.mp3").read_bytes()
    (music / "1.mp3").unlink()
    (music / "2.mp3").unlink()
    (music / "2.mp3").symlink_to(music.parent / "outside.mp3")  # leaves its folder

    ctl = start()
    items = saved(ctl)["items"]
    assert [i.get("available") for i in items] == [False, False]
    assert items[0]["url"] == before["items"][0]["url"]
    assert "/m/missing-" in items[1]["url"] and ctl.audio._lookup(items[1]["url"][21:]) is None

    (music / "1.mp3").write_bytes(data)
    (music / "2.mp3").unlink()
    (music / "2.mp3").write_bytes(data)
    assert saved(ctl) == before  # both back, at their real URLs


def test_a_renamed_folder_does_not_stop_the_load(start, music, monkeypatch):
    first = start()
    first.playlists.create("p")
    first.playlists.add("p", file="Music/1.mp3")
    assert first.store.wait() is None
    monkeypatch.setenv("AUDIO_MEDIA_ROOT", str(music.rename(music.parent / "Other")))

    (item,) = saved(start())["items"]
    assert item["file"] == "Music/1.mp3" and item["available"] is False
    assert "/m/missing-" in item["url"]


@pytest.mark.parametrize("method", ["add", "add_many", "replace"])
def test_an_unknown_url_of_ours_is_refused(start, method):
    pm = start().playlists
    pm.create("p")
    for url in ("http://127.0.0.1:8765/m/nothing.mp3", "http://127.0.0.1:8765/none.wav"):
        with pytest.raises(PlaylistError, match="names no song or speech"):
            if method == "add":
                pm.add("p", url=url)
            else:
                getattr(pm, method)("p", [{"url": url}])
    assert pm.get("p").items == []


def test_an_existing_name_says_what_to_do(start):
    pm = start().playlists
    pm.create("p")
    with pytest.raises(PlaylistError) as e:
        pm.create("p")
    for tool in ("playlist_get", "playlist_add", "playlist_clear", "playlist_delete"):
        assert tool in str(e.value)


# ---- speech ------------------------------------------------------------------


def test_missing_speech_is_made_again_under_its_name(start, spoken):
    first = start()
    first.playlists.create("p")
    first.playlists.add("p", text="hello")
    assert first.store.wait() is None
    (wav,) = first.cache_dir.glob("*.wav")
    renamed = wav.rename(wav.with_name("tts_old_voice.wav"))  # as another voice named it
    path = first.store.folder / "playlists.json"
    path.write_text(path.read_text().replace(wav.name, renamed.name))
    renamed.unlink()

    ctl = start()
    ctl.playlists.restore_speech().join(5)
    assert renamed.exists() and spoken == ["hello", "hello"]
    assert ctl.playlists.get("p").items[0].url.endswith("/tts_old_voice.wav")


def test_a_speech_track_cannot_be_made_again(start):
    ctl = start()
    pm = ctl.playlists
    pm.create("p")
    pm.add("p", text="hello")
    pm.add("p", url=pm.get("p").items[0].url)
    for wav in ctl.cache_dir.glob("*.wav"):
        wav.unlink()
    assert [i.get("available") for i in saved(ctl)["items"]] == [None, False]


def speaker_for(ctl):
    speaker = GatedFake(player_name="Kitchen", uid="RINCON_T1")
    ctl.playlists._resolve_coordinator = lambda name: (speaker, speaker)
    return speaker


def test_the_worker_passes_over_what_is_missing_both_ways(start, music, monkeypatch):
    ctl = start()
    pm = ctl.playlists
    pm.create("p")
    pm.add_many("p", [{"url": WEB}, {"file": "Music/1.mp3"}, {"text": "bad"}, {"file": "Music/2.mp3"}])
    urls = [it.url for it in pm.get("p").items]
    (music / "1.mp3").unlink()
    for wav in ctl.cache_dir.glob("*.wav"):
        wav.unlink()

    locked = []

    def fail(*a, **kw):
        locked.append(ctl._control._lock._is_owned() or pm._lock.locked())
        raise RuntimeError("no voice")

    monkeypatch.setattr(controller_mod, "synthesize", fail)
    speaker = speaker_for(ctl)
    try:
        assert pm.play("Kitchen", "p", speaker=speaker)["engine"] == "worker"
        assert speaker.wait_plays(1)
        speaker.release()
        assert speaker.wait_plays(2)
        pm.previous_track("Kitchen")
        assert speaker.wait_plays(3)
        assert speaker.uris() == [urls[0], urls[3], urls[0]]
        assert locked and not any(locked)
    finally:
        finish(pm, speaker)


def test_a_playlist_with_nothing_available_ends(start, music):
    ctl = start()
    pm = ctl.playlists
    pm.create("p")
    pm.add_many("p", [{"file": "Music/1.mp3"}, {"file": "Music/2.mp3"}])
    (music / "1.mp3").unlink()
    (music / "2.mp3").unlink()
    speaker = speaker_for(ctl)

    assert pm.play("Kitchen", "p", speaker=speaker)["engine"] == "worker"
    assert wait_gone(pm, speaker) and speaker.uris() == []


# ---- bad files and folders ---------------------------------------------------


@pytest.mark.parametrize(
    "content",
    [b"{broken", b'{"version": 2, "playlists": []}', b"[]", b'{"version": 1}', None],
    ids=["corrupt", "newer", "not-an-object", "no-playlists", "unreadable"],
)
def test_a_bad_file_is_set_aside(start, state, content):
    state.mkdir()
    path = state / "playlists.json"
    path.write_bytes(content or b"x")
    if content is None:
        path.chmod(0)
    ctl = start()
    assert ctl.playlists.list_all() == []
    (aside,) = state.glob("playlists.json.bad-*")
    aside.chmod(0o600)
    assert aside.read_bytes() == (content or b"x")
    ctl.playlists.create("new")
    assert "saved" not in ctl.playlists.respond({})
    assert json.loads(path.read_text())["playlists"][0]["name"] == "new"


def test_one_bad_entry_does_not_lose_the_others(start, state):
    state.mkdir()
    good = {"id": "a", "kind": "track", "url": WEB, "title": "ok"}
    original = json.dumps({"version": 1, "playlists": [
        {"name": "p", "items": [good, {"id": "b"}, "junk", {**good, "speech": "../secret"}]},
        {"items": []},
        {"name": "q", "items": [good]},
    ]})
    (state / "playlists.json").write_text(original)

    pm = start().playlists
    assert pm.list_all() == [{"name": "p", "count": 1}, {"name": "q", "count": 1}]
    pm.create("new")
    assert "saved" not in pm.respond({})
    (aside,) = state.glob("playlists.json.bad-*")
    assert aside.read_text() == original


@pytest.mark.parametrize("content", ["{broken", '{"version": 1, "playlists": [5]}'])
def test_what_cannot_be_preserved_is_never_overwritten(start, state, monkeypatch, content):
    state.mkdir()
    (state / "playlists.json").write_text(content)

    def refuse(*a):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "rename", refuse)
    monkeypatch.setattr(_store.shutil, "copyfile", refuse)
    pm = start().playlists
    result = pm.respond(pm.create("new"))
    assert result["saved"] is False and "nothing is written" in result["save_error"]
    assert (state / "playlists.json").read_text() == content


def test_without_a_state_folder_nothing_is_written(start, monkeypatch, tmp_path, caplog):
    monkeypatch.delenv("MCP_STATE_DIR")
    ctl = start()
    assert "saved" not in ctl.playlists.respond(ctl.playlists.create("p"))
    assert sum("MCP_STATE_DIR is not set" in r.message for r in caplog.records) == 1
    assert not (tmp_path / "state").exists()
    assert start().audio._secret != ctl.audio._secret


def test_a_folder_that_cannot_be_used_is_reported(start, state, caplog):
    state.write_text("not a folder")
    pm = start().playlists
    result = pm.respond(pm.create("p"))
    assert result["saved"] is False and str(state) not in result["save_error"]
    assert pm.list_all() == [{"name": "p", "count": 0}]
    assert "cannot use the state folder" in caplog.text


@pytest.mark.parametrize("where", ["same", "above"])
def test_the_speech_folder_may_not_hold_the_state(monkeypatch, tmp_path, state, where):
    monkeypatch.setenv("SPEECH_DIR", str(state if where == "same" else tmp_path))
    with pytest.raises(StartupError, match="SPEECH_DIR"):
        SonosController()
    assert not state.exists()
    monkeypatch.setattr(server, "load_token", lambda: "t" * 32)
    with pytest.raises(SystemExit, match="SPEECH_DIR"):
        server.main()


def test_speech_dir_setting(monkeypatch, tmp_path):
    monkeypatch.setattr(controller_mod.AudioHost, "start", lambda self: None)
    monkeypatch.setenv("SPEECH_DIR", str(tmp_path / "speech"))
    assert SonosController().cache_dir == tmp_path / "speech"
    assert SonosController(cache_dir=tmp_path).cache_dir == tmp_path / "mcp-sonos-audio"


# ---- the writer --------------------------------------------------------------


class Gate:
    """`_replace` that waits, and can fail."""

    def __init__(self, monkeypatch):
        self.entered, self.open = threading.Event(), threading.Event()
        self.fail = False
        real = _store._replace

        def replace(path, data):
            if path.name == "playlists.json":
                self.entered.set()
                assert self.open.wait(5)
                if self.fail:
                    raise OSError(28, "No space left on device")
            real(path, data)

        monkeypatch.setattr(_store, "_replace", replace)


def in_thread(call):
    done, out = threading.Event(), []
    threading.Thread(target=lambda: (out.append(call()), done.set()), daemon=True).start()
    return done, out


def test_a_call_waits_for_the_write_that_covers_it(start, state, monkeypatch):
    ctl = start()
    pm = ctl.playlists
    gate = Gate(monkeypatch)
    pm.create("a")
    first, _ = in_thread(lambda: pm.respond({}))
    assert gate.entered.wait(5)
    pm.create("b")  # arrives during the write; the locks are all free
    second, out = in_thread(lambda: pm.respond({}))
    with ctl._control:
        assert pm.list_all()
        assert not second.wait(0.05) and not first.is_set()
        gate.open.set()
        assert first.wait(5) and second.wait(5)  # no lock is needed to finish
    assert out == [{}]
    names = [p["name"] for p in json.loads((state / "playlists.json").read_text())["playlists"]]
    assert names == ["a", "b"]
    assert not list(state.glob("*.tmp"))


def test_a_failed_write_keeps_the_change_and_says_so(start, monkeypatch):
    pm = start().playlists
    gate = Gate(monkeypatch)
    gate.fail = True
    gate.open.set()
    result = pm.respond(pm.create("p"))
    assert result["saved"] is False and "No space left" in result["save_error"]
    assert result["name"] == "p" and pm.list_all() == [{"name": "p", "count": 0}]
    gate.fail = False
    assert "saved" not in pm.respond(pm.add("p", url=WEB))


def test_a_stuck_write_is_not_waited_for_forever(start, monkeypatch):
    monkeypatch.setattr(_store, "WAIT_SECONDS", 0.05)
    pm = start().playlists
    gate = Gate(monkeypatch)
    result = pm.respond(pm.create("p"))
    assert result["saved"] is False and "did not finish" in result["save_error"]
    gate.open.set()


def test_every_changing_tool_reports_a_failed_write(start, monkeypatch):
    ctl = start()
    mcp = FastMCP("t")
    server.register_tools(mcp, ctl)
    monkeypatch.setattr(
        controller_mod, "extract_audio_urls", lambda *a, **kw: [{"url": WEB, "title": "w"}]
    )
    gate = Gate(monkeypatch)
    gate.fail = True
    gate.open.set()

    def call(tool, **args):
        async def go():
            async with Client(mcp) as client:
                return (await client.call_tool(tool, args)).structured_content

        return asyncio.run(go())

    calls = [
        ("playlist_create", {"name": "p"}),
        ("playlist_add", {"name": "p", "url": WEB}),
        ("playlist_add_many", {"name": "p", "items": [{"url": WEB}]}),
        ("playlist_remove", {"name": "p", "index": 0}),
        ("playlist_clear", {"name": "p"}),
        ("playlist_from_page", {"name": "p", "page_url": "http://ext.example/"}),
        ("playlist_delete", {"name": "p"}),
    ]
    for tool, args in calls:
        assert call(tool, **args)["saved"] is False, tool
