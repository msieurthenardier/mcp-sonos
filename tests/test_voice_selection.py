"""Choosing a voice: per playlist, per spoken segment and per `say`, and what a
saved segment keeps. No model: synthesis is replaced, except where a download
is made to fail."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from fastmcp import Client, FastMCP

from mcp_sonos import _voices, server, tts
from mcp_sonos import controller as controller_mod
from mcp_sonos._reach import SpeakerUnreachable, unreachable
from mcp_sonos.controller import SonosController
from mcp_sonos.playlists import PlaylistError

LESSAC = "piper:en_US-lessac-medium"
WEB = "http://ext.example/1.mp3"


@pytest.fixture
def made(monkeypatch):
    """Synthesis replaced: (text, voice, name) of every file it made."""
    calls: list[tuple] = []

    def synthesize(text, cache_dir, *, voice=None, name=None, **kw):
        cache_dir.mkdir(parents=True, exist_ok=True)
        out = Path(cache_dir) / (name or f"tts_{abs(hash((text, voice))):x}.wav")
        if not out.exists():
            calls.append((text, voice, name))
            out.write_bytes(b"RIFF" + text.encode())
        return out

    monkeypatch.setattr(controller_mod, "synthesize", synthesize)
    return calls


@pytest.fixture
def start(tmp_path, monkeypatch):
    """Build a controller on the same state and speech folders each time."""
    monkeypatch.setenv("MCP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("SPEECH_DIR", str(tmp_path / "speech"))
    monkeypatch.setattr(controller_mod.AudioHost, "start", lambda self: None)
    return SonosController


def stored(tmp_path) -> dict:
    return json.loads((tmp_path / "state" / "playlists.json").read_text())


def voices_of(ctl, name="p"):
    return [it.voice for it in ctl.playlists.get(name).items]


def test_segment_beats_playlist_beats_default(made, start, monkeypatch):
    ctl = start()
    ctl.playlists.create("p", voice="KOKORO:bm_george")
    ctl.playlists.create("plain", voice="  ")
    ctl.playlists.add("p", text="one", voice="libritts:8699")
    ctl.playlists.add_many("p", [{"text": "two"}, {"text": "three", "voice": " "}])
    ctl.playlists.add("plain", text="four")
    monkeypatch.setenv("PIPER_VOICE", "en_US-lessac-medium")
    ctl.playlists.add("plain", text="five")

    assert voices_of(ctl) == ["libritts:8699", "kokoro:bm_george", "kokoro:bm_george"]
    # The default is resolved when the segment is added.
    assert voices_of(ctl, "plain") == ["libritts:3922", LESSAC]
    assert [v for _, v, _ in made] == voices_of(ctl) + voices_of(ctl, "plain")

    shown = ctl.playlists.describe(ctl.playlists.get("p"))
    assert shown["voice"] == "kokoro:bm_george"
    assert [i["voice"] for i in shown["items"]] == voices_of(ctl)
    assert "voice" not in ctl.playlists.describe(ctl.playlists.get("plain"))
    ctl.wait_saved()
    saved = {p["name"]: p for p in stored(ctl.cache_dir.parent)["playlists"]}
    assert saved["p"]["voice"] == "kokoro:bm_george" and "voice" not in saved["plain"]
    assert [i["voice"] for i in saved["plain"]["items"]] == ["libritts:3922", LESSAC]


def test_voice_goes_with_text_only_and_one_bad_voice_adds_nothing(made, start):
    ctl = start()
    ctl.playlists.create("p")
    with pytest.raises(PlaylistError, match="'voice' only goes with 'text'"):
        ctl.playlists.add("p", url=WEB, voice="kokoro:af_sky")
    with pytest.raises(PlaylistError, match=r"items\[1\]: 'voice' only goes"):
        ctl.playlists.add_many("p", [{"text": "a"}, {"url": WEB, "voice": "kokoro:af_sky"}])
    with pytest.raises(PlaylistError, match=r"items\[1\]: unknown voice.*list_voices"):
        ctl.playlists.add_many("p", [{"text": "a"}, {"text": "b", "voice": "kokoro:af_skye"}])
    with pytest.raises(PlaylistError, match=r"items\[0\]: voice must be a string"):
        ctl.playlists.add_many("p", [{"text": "a", "voice": 3}])
    with pytest.raises(PlaylistError, match="unknown voice"):
        ctl.playlists.create("q", voice="nobody")
    assert made == [] and voices_of(ctl) == [] and ctl.playlists.list_all()[0]["name"] == "p"
    assert len(ctl.playlists.list_all()) == 1


def test_a_bad_default_stops_only_what_needs_it(made, start, monkeypatch):
    monkeypatch.setenv("PIPER_VOICE", "kokoro:nobody")
    ctl = start()
    ctl.playlists.create("p")
    ctl.playlists.create("q", voice="kokoro:af_sky")
    ctl.playlists.add("p", url=WEB)
    ctl.playlists.add("p", text="a", voice="kokoro:af_sky")
    ctl.playlists.add("q", text="b")
    with pytest.raises(PlaylistError, match=r"items\[0\]: PIPER_VOICE"):
        ctl.playlists.add_many("p", [{"text": "c"}])
    assert voices_of(ctl) == [None, "kokoro:af_sky"] and voices_of(ctl, "q") == ["kokoro:af_sky"]


def test_clear_and_replace_keep_the_playlists_voice(made, start, monkeypatch):
    ctl = start()
    ctl.playlists.create("p", voice="kokoro:af_sky")
    ctl.playlists.add("p", text="a")
    assert ctl.playlists.clear("p").voice == "kokoro:af_sky"
    ctl.playlists.replace("p", [{"text": "b"}])
    assert ctl.playlists.get("p").voice == "kokoro:af_sky" and voices_of(ctl) == ["kokoro:af_sky"]
    assert ctl.playlists.replace("new", [{"text": "c"}]).voice is None

    monkeypatch.setattr(
        controller_mod,
        "extract_audio_urls",
        lambda *a, **kw: [{"url": WEB, "title": "one"}],
    )
    ctl.playlist_from_page("p", "http://ext.example/page")
    assert ctl.playlists.get("p").voice == "kokoro:af_sky"


def test_a_saved_piper_voice_outlives_a_change_of_default(made, start, monkeypatch):
    monkeypatch.setenv("PIPER_VOICE", "en_US-lessac-medium")
    ctl = start()
    ctl.playlists.create("p", voice=LESSAC)
    ctl.wait_saved()
    monkeypatch.setenv("PIPER_VOICE", "")
    ctl = start()
    ctl.playlists.add("p", text="a")
    assert voices_of(ctl) == [LESSAC]
    with pytest.raises(PlaylistError, match="unknown voice"):
        ctl.playlists.add("p", text="b", voice=LESSAC)  # chosen now: refused


def save(tmp_path, playlists):
    (tmp_path / "state").mkdir(exist_ok=True)
    (tmp_path / "state" / "playlists.json").write_text(
        json.dumps({"version": 1, "playlists": playlists})
    )


def segment(id, **fields):
    return {"id": id, "kind": "voice", "title": id, "text": id, "speech": f"tts_{id}.wav", **fields}


def test_loading_old_unknown_and_damaged_voices(made, start, tmp_path, caplog):
    save(
        tmp_path,
        [
            {"name": "old", "items": [segment("a")]},
            {"name": "gone", "voice": "kokoro:gone", "items": [segment("b", voice="libritts:1")]},
            {"name": "blank", "voice": "", "items": []},
            {"name": "damaged", "voice": 7, "items": [segment("c"), segment("d", voice=["x"])]},
        ],
    )
    ctl = start()
    assert voices_of(ctl, "old") == [None]
    assert "voice" not in ctl.playlists.get("old").items[0].to_dict()
    assert ctl.playlists.get("gone").voice == "kokoro:gone"
    assert voices_of(ctl, "gone") == ["libritts:1"]
    assert ctl.playlists.get("blank").voice is None
    assert ctl.playlists.get("damaged").voice is None
    assert [i.id for i in ctl.playlists.get("damaged").items] == ["c"]
    assert "voice was dropped" in caplog.text
    assert [p.name for p in (tmp_path / "state").glob("playlists.json.*")], "copied aside"

    # An unknown playlist voice refuses a segment that would inherit it.
    with pytest.raises(PlaylistError, match="playlist's saved voice.*'kokoro:gone'"):
        ctl.playlists.add("gone", text="new")
    with pytest.raises(PlaylistError, match="playlist's saved voice"):
        ctl.playlists.replace("gone", [{"text": "new"}])
    assert made == [] and len(ctl.playlists.get("gone").items) == 1
    ctl.playlists.add("gone", text="new", voice="kokoro:af_sky")
    ctl.wait_saved()
    assert stored(tmp_path)["playlists"][1]["voice"] == "kokoro:gone"  # kept


def test_a_missing_file_is_remade_in_its_own_voice(made, start, tmp_path):
    save(
        tmp_path,
        [{"name": "p", "voice": "kokoro:af_sky", "items": [
            segment("a", voice="kokoro:bm_george"), segment("b"), segment("c", voice="kokoro:gone"),
        ]}],
    )
    (tmp_path / "speech").mkdir()
    ctl = start()
    ctl.playlists.restore_speech().join(5)
    # The item's voice, not the playlist's; none saved: the default.
    assert made == [
        ("a", "kokoro:bm_george", "tts_a.wav"),
        ("b", None, "tts_b.wav"),
        ("c", "kokoro:gone", "tts_c.wav"),
    ]


def test_a_present_file_plays_whatever_its_voice(start, tmp_path, monkeypatch):
    """The real `tts.synthesize`: no model is there and none can be fetched."""
    save(tmp_path, [{"name": "p", "items": [
        segment("there", voice="kokoro:gone"), segment("lost", voice="kokoro:gone"),
    ]}])
    (tmp_path / "speech").mkdir()
    (tmp_path / "speech" / "tts_there.wav").write_bytes(b"audio")
    monkeypatch.setenv("PIPER_VOICE", "libritts:nobody")
    ctl = start()
    there, lost = ctl.playlists.get("p").items
    assert ctl.playlists._playable(there) is True
    assert ctl.playlists._playable(lost) is False


def test_the_item_in_playing_json_keeps_its_voice(made, start):
    from mcp_sonos.playlists import _loaded_item

    ctl = start()
    ctl.playlists.create("p")
    ctl.playlists.add("p", text="a", voice="kokoro:af_sky")
    item = ctl.playlists.get("p").items[0]
    assert item.saved()["voice"] == "kokoro:af_sky"  # what `sent` is written as
    assert _loaded_item(item.saved()).voice == "kokoro:af_sky"
    with pytest.raises(ValueError, match="voice"):
        _loaded_item({**item.saved(), "voice": 1})


def test_say_refuses_a_bad_voice_before_anything(made, start, monkeypatch):
    ctl = start()

    def forbid(*a, **kw):
        raise AssertionError("say went on with a bad voice")

    monkeypatch.setattr(ctl._line, "check_room", forbid)
    monkeypatch.setattr(ctl, "_speakers_fresh", forbid)
    monkeypatch.setattr(ctl, "_resolve_targets", forbid)
    # Every lock in `say` comes after the line is joined or speakers are read.
    for voice in ("kokoro:nobody", LESSAC):
        with pytest.raises(_voices.UnknownVoice, match="list_voices"):
            ctl.say(["Kitchen"], "hi", voice=voice)
    assert made == []


def test_a_failed_download_is_not_an_unreachable_speaker(start, monkeypatch):
    """Through the real `tts.synthesize`, with the download timing out."""

    def urlopen(url, timeout=None):
        raise TimeoutError("timed out")

    monkeypatch.setattr(tts, "urlopen", urlopen)
    ctl = start()
    with pytest.raises(tts.DownloadError) as error:
        ctl.say(["Kitchen"], "hi", voice="kokoro:af_sky")
    assert not isinstance(error.value, SpeakerUnreachable) and not unreachable(error.value)

    ctl.playlists.create("p")
    for add in (
        lambda: ctl.playlists.add("p", text="hi"),
        lambda: ctl.playlists.add_many("p", [{"text": "hi"}]),
    ):
        with pytest.raises(PlaylistError, match="voice synthesis failed") as error:
            add()
        assert not unreachable(error.value)


def test_voice_reaches_the_controller_from_each_tool(made, start, monkeypatch):
    ctl = start()
    said = []
    monkeypatch.setattr(
        ctl, "say", lambda speakers, text, **kw: said.append((text, kw["voice"])) or {}
    )
    mcp = FastMCP("t")
    server.register_tools(mcp, ctl)

    async def go():
        async with Client(mcp) as client:
            call = client.call_tool
            await call("playlist_create", {"name": "p", "voice": "kokoro:af_sky"})
            await call("playlist_add", {"name": "p", "text": "a", "voice": "kokoro:am_puck"})
            await call(
                "playlist_add_many",
                {"name": "p", "items": [{"text": "b", "voice": "libritts:8699"}, {"text": "c"}]},
            )
            await call("say", {"speakers": ["Kitchen"], "text": "hi", "voice": "kokoro:bf_emma"})
            return (await call("playlist_get", {"name": "p"})).data

    shown = asyncio.run(go())
    assert shown["voice"] == "kokoro:af_sky"
    assert [i["voice"] for i in shown["items"]] == [
        "kokoro:am_puck",
        "libritts:8699",
        "kokoro:af_sky",
    ]
    assert said == [("hi", "kokoro:bf_emma")]
