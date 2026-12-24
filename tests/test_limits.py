"""Limits on saved playlists, and what may be deleted from the speech folder."""

from __future__ import annotations

import os
import threading
import time
import urllib.request
from pathlib import Path

import pytest

from mcp_sonos import _speech, _store
from mcp_sonos import controller as controller_mod
from mcp_sonos import playlists as playlists_mod
from mcp_sonos import tts
from mcp_sonos.audio_host import _pick_port
from mcp_sonos.controller import SonosController
from mcp_sonos.playlists import PlaylistError

WEB = "http://ext.example/1.mp3"
MB = 1 << 20


@pytest.fixture
def spoken(monkeypatch):
    """Piper replaced: "tts_<text>.wav", 0.4 MB, recorded when written."""
    calls: list[str] = []

    def synthesize(text, cache_dir, name=None, **kw):
        out = Path(cache_dir) / (name or f"tts_{text}.wav")
        if not _speech.use(out):
            calls.append(text)
            out.write_bytes(b"x" * (2 * MB // 5))
        return out

    monkeypatch.setattr(controller_mod, "synthesize", synthesize)
    return calls


@pytest.fixture
def start(monkeypatch, tmp_path, spoken):
    monkeypatch.setattr(controller_mod.AudioHost, "start", lambda self: None)
    monkeypatch.setenv("SPEECH_CACHE_MB", "1")
    monkeypatch.setenv("MCP_STATE_DIR", str(tmp_path / "state"))
    made: list[SonosController] = []

    def _start(port=8765):
        made.append(SonosController(cache_dir=tmp_path, audio_port=port))
        return made[-1]

    yield _start
    for one in made:
        one.store.close()


def wav(ctl, name, age=7200, size=2 * MB // 5):
    path = ctl.cache_dir / name
    path.write_bytes(b"x" * size)
    os.utime(path, (time.time() - age,) * 2)
    return path


def names(ctl):
    return sorted(p.name for p in ctl.cache_dir.iterdir())


def items(ctl, name="p"):
    return [it.text or it.url for it in ctl.playlists.get(name).items]


# ---- the speech folder -------------------------------------------------------


def test_the_least_recently_used_unprotected_speech_goes(start):
    ctl = start()
    ctl.playlists.create("p")
    ctl.playlists.add("p", text="saved")
    wav(ctl, "tts_saved.wav", age=90000)
    wav(ctl, "tts_old.wav", age=80000)
    wav(ctl, "tts_hit.wav", age=85000)
    wav(ctl, "tts_older.wav", age=70000)
    wav(ctl, "mine.wav", age=99000, size=3 * MB)  # not ours
    wav(ctl, "tts_x.wav.part", age=99000)

    ctl._synthesize("hit")  # a cache hit counts as use
    assert names(ctl) == ["mine.wav", "tts_hit.wav", "tts_saved.wav", "tts_x.wav.part"]

    wav(ctl, "tts_recent.wav", age=60)
    wav(ctl, "tts_more.wav", age=30)
    ctl.prune_speech()  # still over, but the rest is saved or recent
    assert {"tts_hit.wav", "tts_recent.wav", "tts_more.wav", "tts_saved.wav"} <= set(names(ctl))


def test_startup_cleans_up_only_when_everything_loaded(start, tmp_path):
    first = start()
    first.playlists.create("p")
    first.playlists.add("p", text="saved")
    assert first.store.wait() is None
    for name in ("tts_saved.wav", "tts_a.wav", "tts_b.wav", "tts_c.wav"):
        wav(first, name)
    wav(first, "tts_half.wav.part")

    again = start()
    assert "tts_half.wav.part" in names(again)  # building one deletes nothing
    again.clean_speech_at_startup()
    assert len(names(again)) == 2 and "tts_saved.wav" in names(again)

    (tmp_path / "state" / "playlists.json").write_text("{broken")
    for name in ("tts_a.wav", "tts_b.wav", "tts_c.wav", "tts_half.wav.part"):
        wav(again, name)
    broken = start()
    broken.clean_speech_at_startup()
    assert len(names(broken)) == 4  # only the .part file went


def test_serving_and_adding_a_speech_url_count_as_use(start, tmp_path, monkeypatch):
    ctl = start(_pick_port())
    path = wav(ctl, "tts_a.wav")
    ctl.playlists.create("p")
    ctl.playlists.add("p", url=ctl.audio.url_for("tts_a.wav"))
    assert time.time() - path.stat().st_mtime < 60

    monkeypatch.undo()  # the real `AudioHost.start`
    os.utime(path, (0, 0))
    ctl.audio.start()
    try:
        urllib.request.urlopen(ctl.audio.url_for("tts_a.wav"), timeout=5).read()
    finally:
        ctl.audio.stop()
    assert time.time() - path.stat().st_mtime < 60


def test_the_worker_uses_a_speech_track_before_playing_it(start):
    ctl = start()
    path = wav(ctl, "tts_a.wav")
    ctl.playlists.create("p")
    ctl.playlists.add("p", url=ctl.audio.url_for("tts_a.wav"))
    os.utime(path, (0, 0))
    assert ctl.playlists._playable(ctl.playlists.get("p").items[0])
    assert time.time() - path.stat().st_mtime < 60


def test_nothing_is_deleted_between_being_found_and_refreshed(tmp_path, monkeypatch):
    path = tmp_path / "tts_a.wav"
    path.write_bytes(b"x")
    os.utime(path, (0, 0))
    found, release = threading.Event(), threading.Event()
    real = os.utime

    def utime(target, *a):
        found.set()
        assert release.wait(5)
        real(target, *a)

    monkeypatch.setattr(_speech.os, "utime", utime)
    user = threading.Thread(target=_speech.use, args=(path,))
    user.start()
    assert found.wait(5)
    pruner = threading.Thread(target=_speech.prune, args=(tmp_path, 0, set))
    pruner.start()
    pruner.join(0.05)
    assert pruner.is_alive() and path.exists()  # waiting for the lock
    release.set()
    user.join(5)
    pruner.join(5)
    assert path.exists()  # and then it was recent


def test_synthesis_does_not_hold_the_lock(tmp_path, monkeypatch):
    held = []

    class Voice:
        def synthesize_wav(self, text, wav, syn_config=None):
            held.append(_speech.lock.locked())
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(8000)
            wav.writeframes(b"\0\0")

    monkeypatch.setattr(tts._VoiceCache, "get", classmethod(lambda cls, name: Voice()))
    path = tts.synthesize("hi", tmp_path)
    os.utime(path, (0, 0))
    assert tts.synthesize("hi", tmp_path) == path and path.stat().st_mtime > 0
    assert held == [False]


@pytest.mark.parametrize("value", ["lots", "0", "-5", "1.5"])
def test_a_bad_limit_falls_back(monkeypatch, start, value, caplog):
    monkeypatch.setenv("SPEECH_CACHE_MB", value)
    assert start().speech_limit_mb == 500
    assert "SPEECH_CACHE_MB" in caplog.text


# ---- speech in saved playlists -----------------------------------------------


def test_speech_over_the_limit_is_refused_after_one_new_file(start, spoken):
    ctl = start()
    pm = ctl.playlists
    pm.create("p")
    pm.create("q")
    pm.add_many("p", [{"text": "a"}, {"text": "b"}, {"text": "a"}])  # "a" counts once
    pm.add("q", text="a")

    with pytest.raises(PlaylistError, match=r"items\[0\].*SPEECH_CACHE_MB"):
        pm.add_many("q", [{"text": "c"}, {"text": "d"}, {"text": "e"}])
    assert spoken == ["a", "b", "c"] and items(ctl, "q") == ["a"]
    with pytest.raises(PlaylistError, match="SPEECH_CACHE_MB"):
        pm.add("q", url=ctl.audio.url_for("tts_c.wav"))  # a track naming speech
    pm.add_many("q", [{"url": WEB}, {"text": "b"}])  # nothing new to count
    ctl._synthesize("said")  # as `say` does


def test_at_the_limit_nothing_is_synthesized(start, spoken):
    ctl = start()
    pm = ctl.playlists
    pm.create("p")
    wav(ctl, "tts_big.wav", size=MB)
    pm.add("p", url=ctl.audio.url_for("tts_big.wav"))
    with pytest.raises(PlaylistError, match="SPEECH_CACHE_MB"):
        pm.add("p", text="a")
    assert spoken == []
    pm.replace("p", [{"text": "a"}])  # credit for what it replaces
    assert items(ctl) == ["a"]


def test_over_a_lowered_limit_only_more_speech_is_refused(start, monkeypatch):
    monkeypatch.setenv("SPEECH_CACHE_MB", "5")
    first = start()
    first.playlists.create("p")
    first.playlists.add_many("p", [{"text": t} for t in "abc"])
    assert first.store.wait() is None
    monkeypatch.setenv("SPEECH_CACHE_MB", "1")

    ctl = start()
    ctl.playlists.add("p", url=WEB)
    ctl.playlists.add("p", url=ctl.audio.url_for("tts_b.wav"))  # counted already
    with pytest.raises(PlaylistError, match="SPEECH_CACHE_MB"):
        ctl.playlists.add("p", text="new")


# ---- counts ------------------------------------------------------------------


@pytest.fixture
def small(monkeypatch):
    monkeypatch.setattr(playlists_mod, "MAX_PLAYLISTS", 2)
    monkeypatch.setattr(playlists_mod, "MAX_PLAYLIST_ITEMS", 3)
    monkeypatch.setattr(playlists_mod, "MAX_TOTAL_ITEMS", 4)


def test_counts_are_limited_for_every_way_of_adding(start, small, spoken):
    ctl = start()
    pm = ctl.playlists
    pm.create("p")
    pm.create("q")
    for make in (lambda: pm.create("r"), lambda: pm.replace("r", [{"url": WEB}])):
        with pytest.raises(PlaylistError, match="already 2 playlists"):
            make()

    pm.add_many("p", [{"url": WEB}] * 3)
    for add in (
        lambda: pm.add("p", url=WEB),
        lambda: pm.add("p", text="a"),
        lambda: pm.add_many("p", [{"text": "a"}]),
        lambda: pm.replace("p", [{"text": "a"}] * 4),
    ):
        with pytest.raises(PlaylistError, match="limit is 3"):
            add()
    with pytest.raises(PlaylistError, match="limit is 4"):
        pm.add_many("q", [{"text": "a"}, {"text": "b"}])
    assert spoken == [] and len(items(ctl)) == 3
    pm.replace("p", [{"url": WEB}] * 3)  # no more than before
    pm.add("q", url=WEB)


def test_two_adds_cannot_both_take_the_last_place(start, small, monkeypatch):
    ctl = start()
    pm = ctl.playlists
    pm.create("p")
    pm.add_many("p", [{"url": WEB}] * 2)
    both = threading.Barrier(2, timeout=5)
    real = pm._build_within_limits

    def build(*a, **kw):
        built = real(*a, **kw)
        both.wait()  # both passed the check before synthesis
        return built

    monkeypatch.setattr(pm, "_build_within_limits", build)
    refused = []

    def add():
        try:
            pm.add("p", url=WEB)
        except PlaylistError as e:
            refused.append(str(e))

    threads = [threading.Thread(target=add) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert len(refused) == 1 and len(items(ctl)) == 3


def test_a_file_over_the_limits_loads_in_full(start, monkeypatch):
    first = start()
    for name in "abc":
        first.playlists.create(name)
        first.playlists.add_many(name, [{"url": WEB}] * 4)
    assert first.store.wait() is None
    monkeypatch.setattr(playlists_mod, "MAX_PLAYLISTS", 1)
    monkeypatch.setattr(playlists_mod, "MAX_PLAYLIST_ITEMS", 1)

    pm = start().playlists
    assert [p["count"] for p in pm.list_all()] == [4, 4, 4]
    pm.remove("a", 0)


# ---- the state folder --------------------------------------------------------


def test_old_copies_and_temporary_files_are_removed(tmp_path):
    keep = ["other.tmp", "playlists.json", "playlists.json.bad-mine"]
    for name in keep + ["playlists.json.ab.tmp", "secret.cd.tmp"]:
        (tmp_path / name).write_text("x")
    for base in ("playlists.json", "secret"):
        for stamp in range(1, 8):
            path = tmp_path / f"{base}.bad-{stamp}-ff"
            path.write_text("x")
            os.utime(path, (1000 - stamp,) * 2)  # the name orders them, not this
    store = _store.Store(tmp_path)
    left = sorted(p.name for p in tmp_path.iterdir())
    copies = [f"{b}.bad-{n}-ff" for b in ("playlists.json", "secret") for n in range(3, 8)]
    assert left == sorted(keep + copies)

    store.set_aside("playlists.json")  # and after each new copy
    assert len(list(tmp_path.glob("playlists.json.bad-[0-9]*"))) == 5
    assert not (tmp_path / "playlists.json.bad-3-ff").exists()
