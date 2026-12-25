"""The voice catalog, `list_voices`, the default voice, and the two engines
behind `tts.synthesize`. No model: the engines are fakes."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import statistics
import threading
import wave
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from fastmcp import Client, FastMCP

from mcp_sonos import _voices, server, tts
from mcp_sonos.controller import SonosController

# SHA-256 of the speaker ids joined by "\n" in index order, computed from
# `speaker_id_map` of the pinned en_US-libritts_r-medium.onnx.json
# (sorted(map, key=map.get)), not from libritts_speakers.json.
SPEAKER_ORDER_SHA256 = "7d6006db8f717888997ae898fd34bb4e13948faa05ff482e2e24d11e26e14ef9"
DESCRIPTIONS = json.loads(
    (Path(_voices.__file__).parent / "libritts_descriptions.json").read_text(encoding="utf-8")
)
WAIT = 5


def of(engine_prefix):
    return [v for v in _voices.CATALOG.values() if v.id.startswith(engine_prefix)]


def ids(result):
    return [v["id"] for v in result["voices"]]


# --- the catalog -------------------------------------------------------------


def test_catalog_counts():
    kokoro, libritts = of("kokoro:"), of("libritts:")
    assert len(kokoro) == 28 and len(libritts) == 904
    assert sum(v.gender == "female" for v in kokoro) == 15
    assert sum(v.language == "en-GB" for v in kokoro) == 8
    assert sum(v.gender == "female" for v in libritts) == 430
    assert sum(v.gender == "male" for v in libritts) == 474
    assert all(v.grade in _voices.GRADES for v in kokoro)


def test_libritts_speakers_are_in_the_models_index_order():
    libritts = of("libritts:")
    assert [v.speaker for v in libritts] == list(range(904))
    order = "\n".join(v.name for v in libritts)
    assert hashlib.sha256(order.encode()).hexdigest() == SPEAKER_ORDER_SHA256


def test_unknown_ids_are_refused_with_close_matches(monkeypatch):
    def forbid(*a, **kw):
        raise AssertionError("checking an id read a file")

    monkeypatch.setattr("builtins.open", forbid)
    monkeypatch.setattr("pathlib.Path.read_text", forbid)
    assert _voices.check("KOKORO:AF_Heart", None) == "kokoro:af_heart"
    with pytest.raises(_voices.UnknownVoice, match="kokoro:af_heart.*list_voices"):
        _voices.check("kokoro:af_hart", None)
    with pytest.raises(_voices.UnknownVoice, match="list_voices"):
        _voices.check("nonsense", None)
    # `piper:` only when it is the current default.
    lessac = "piper:en_US-lessac-medium"
    assert _voices.check(lessac.upper(), lessac) == lessac
    with pytest.raises(_voices.UnknownVoice):
        _voices.check(lessac, "libritts:3922")


@pytest.mark.parametrize(
    "value, expected",
    [
        ("", "libritts:3922"),
        ("  ", "libritts:3922"),
        ("en_US-lessac-medium", "piper:en_US-lessac-medium"),
        ("piper:es_ES-mls_10246-low", "piper:es_ES-mls_10246-low"),
        ("kokoro:bm_george", "kokoro:bm_george"),
        ("Libritts:8699", "libritts:8699"),
        ("en_US-libritts_r-medium", "libritts:3922"),
        ("piper:en_US-libritts_r-medium", "libritts:3922"),
    ],
)
def test_piper_voice_in_each_form(monkeypatch, value, expected):
    monkeypatch.setenv("PIPER_VOICE", value)
    assert _voices.default_voice() == expected


@pytest.mark.parametrize(
    "value",
    ["kokoro:nobody", "libritts:1", "lessac", "en_US-../../x-medium", "piper:en_US-a/b-low"],
)
def test_a_bad_piper_voice(monkeypatch, value):
    monkeypatch.setenv("PIPER_VOICE", value)
    with pytest.raises(_voices.UnknownVoice, match="PIPER_VOICE"):
        _voices.default_voice()
    result = _voices.search()
    assert result["default"] == value and "PIPER_VOICE" in result["default_error"]
    assert result["total"] == 932
    assert not any("default" in v for v in result["voices"])


# --- descriptions ------------------------------------------------------------


def test_descriptions_data():
    totals = Counter(w for parts in DESCRIPTIONS.values() for part in parts for w in part)
    assert len(DESCRIPTIONS) == 897 and len(totals) == 44
    assert (totals["adult-like"], totals["intellectual"], totals["calm"]) == (759, 687, 650)
    assert totals["nasal"] == 1
    sizes = [len(three) + len(two) for three, two in DESCRIPTIONS.values()]
    assert (min(sizes), statistics.median(sizes), max(sizes)) == (6, 12, 19)
    assert statistics.median(len(three) for three, _ in DESCRIPTIONS.values()) == 3
    for parts in DESCRIPTIONS.values():
        for part in parts:
            assert part == sorted(part, key=lambda w: (totals[w], w))
        assert len(set(parts[0] + parts[1])) == len(parts[0] + parts[1])
    # Read off the three source files by hand.
    expected = {
        "3922": ("elegant feminine calm adult-like",
                 "relaxed weak raspy modest sexy reassuring intellectual"),
        "8699": ("feminine calm intellectual adult-like",
                 "hard sharp sweet raspy elegant reassuring lively tensed"),
        "4535": ("unique refreshing clear masculine adult-like",
                 "bright sincere kind fluent lively tensed friendly intellectual"),
    }
    for speaker, (three, two) in expected.items():
        assert DESCRIPTIONS[speaker] == [three.split(), two.split()]


def test_descriptions_in_the_catalog(monkeypatch):
    without = {v.name for v in of("libritts:") if v.description is None}
    assert without == {"6032", "2074", "8097", "3546", "1734", "157", "4071"}
    assert not any(v.description for v in of("kokoro:"))
    assert _voices.CATALOG["libritts:3922"].description == (
        "elegant, feminine, calm, adult-like, relaxed, weak, raspy, modest, sexy, "
        "reassuring, intellectual"
    )
    monkeypatch.setenv("PIPER_VOICE", "en_US-lessac-medium")
    result = _voices.search(limit=2000)
    assert "description" not in result["voices"][0]
    assert all("agreed" not in v for v in result["voices"])


def test_search_by_sound_puts_the_most_agreed_first():
    def agreed(voice_id):
        three = DESCRIPTIONS[voice_id.removeprefix("libritts:")][0]
        return ("calm" in three) + ("raspy" in three)

    def index(voice_id):
        return _voices.CATALOG[voice_id].speaker

    result = _voices.search(query="CALM raspy", limit=200)
    got = ids(result)
    assert result["total"] == 101
    assert got[0] == "libritts:3922"  # the default, though only one word is agreed
    assert [agreed(i) for i in got[1:]] == [2] * 4 + [1] * (49 - (agreed(got[0]) == 1)) + [0] * 48
    assert got[1:] == sorted(got[1:], key=lambda i: (-agreed(i), index(i)))

    for query in ("calm, raspy", "calm,raspy"):
        assert ids(_voices.search(query=query, limit=200)) == got

    favorite = [i for i in got if agreed(i) == 0][-1]
    assert ids(_voices.search([favorite], query="calm raspy"))[:2] == [favorite, "libritts:3922"]
    only = _voices.search([favorite, "libritts:8699"], query="raspy", favorites_only=True)
    assert ids(only) == [favorite, "libritts:8699"]

    men = _voices.search(query="calm raspy", gender="male", engine="piper", limit=200)
    assert 0 < men["total"] < 101 and {v["gender"] for v in men["voices"]} == {"male"}
    assert _voices.search(query="calm", engine="kokoro")["total"] == 0


# --- list_voices -------------------------------------------------------------


def test_order_favorites_default_kokoro_by_grade_then_libritts():
    result = _voices.search(["libritts:8699", "kokoro:bm_george"], limit=200)
    got = ids(result)
    assert got[:3] == ["libritts:8699", "kokoro:bm_george", "libritts:3922"]
    assert got[3:8] == [
        "kokoro:af_heart",
        "kokoro:af_bella",
        "kokoro:af_nicole",  # B-
        "kokoro:bf_emma",
        "kokoro:af_aoede",  # C+, by name
    ]
    assert got[30:32] == ["libritts:4535", "libritts:6701"]
    assert len(got) == len(set(got)) and result["total"] == 932
    assert [v.get("favorite", False) for v in result["voices"][:3]] == [True, True, False]
    assert result["voices"][2]["default"] is True
    assert result["default"] == "libritts:3922"
    assert "default_error" not in result and "unknown_favorites" not in result
    grades = [_voices.GRADES.index(v["grade"]) for v in result["voices"] if "grade" in v]
    assert grades[1:] == sorted(grades[1:])  # the first is the favorite


def test_grades_rank_plus_before_plain():
    assert _voices.GRADES.index("B+") < _voices.GRADES.index("B") < _voices.GRADES.index("B-")


def test_search_filters_and_paging():
    assert _voices.search(query="male", limit=200)["total"] == _voices.search(gender="male")["total"]
    assert _voices.search(query="female")["total"] == 15 + 430
    assert ids(_voices.search(query="KOKORO émma")) == ["kokoro:bf_emma"]
    assert _voices.search(query="en-gb")["total"] == 8
    assert _voices.search(language="en-GB")["total"] == 8
    assert _voices.search(engine="kokoro")["total"] == 28
    assert _voices.search(engine="piper")["total"] == 904
    assert _voices.search(gender="female", language="en-GB")["total"] == 4

    everything = ids(_voices.search(limit=2000))
    assert len(_voices.search()["voices"]) == 30
    assert ids(_voices.search(limit=10, offset=25)) == everything[25:35]
    past = _voices.search(offset=5000)
    assert past["voices"] == [] and past["total"] == 932

    favorites = ["kokoro:am_puck", "libritts:8699"]
    assert ids(_voices.search(favorites, favorites_only=True)) == favorites
    assert _voices.search(favorites_only=True)["total"] == 0


def test_a_piper_default_outside_the_catalog_is_listed_by_name(monkeypatch):
    monkeypatch.setenv("PIPER_VOICE", "en_US-lessac-medium")
    result = _voices.search()
    assert result["voices"][0] == {
        "id": "piper:en_US-lessac-medium",
        "engine": "piper",
        "name": "en_US-lessac-medium",
        "default": True,
    }
    assert result["total"] == 933
    assert _voices.search(engine="piper")["total"] == 905
    assert _voices.search(gender="female")["total"] == 445
    assert _voices.search(language="en-US")["total"] == 932 - 8


def test_favorites_skip_unknown_entries_and_repeats(caplog):
    favorites, unknown = _voices.parse_favorites(
        " kokoro:af_heart, nope ,KOKORO:AF_HEART,,libritts:8699,nope,piper:en_US-amy-medium"
    )
    assert favorites == ["kokoro:af_heart", "libritts:8699"]
    assert unknown == ["nope", "piper:en_US-amy-medium"]
    assert "nope" in caplog.text
    assert _voices.search(favorites, unknown)["unknown_favorites"] == unknown


def test_list_voices_names_every_descriptor(tmp_path):
    mcp = FastMCP("t")
    server.register_tools(mcp, SonosController(cache_dir=tmp_path))

    async def go():
        async with Client(mcp) as client:
            return await client.list_tools()

    text = next(t.description for t in asyncio.run(go()) if t.name == "list_voices")
    listed = re.search(r"The words are:([^.]*)\.", text).group(1)
    named = [w.strip() for w in listed.split(",")]
    assert sorted(named) == sorted(
        {w for parts in DESCRIPTIONS.values() for part in parts for w in part}
    )


def test_list_voices_through_the_tool(monkeypatch, tmp_path):
    monkeypatch.setenv("FAVORITE_VOICES", "kokoro:bm_george,typo")
    controller = SonosController(cache_dir=tmp_path)
    mcp = FastMCP("t")
    server.register_tools(mcp, controller)

    async def go():
        async with Client(mcp) as client:
            return await client.call_tool("list_voices", {"gender": "male", "limit": 2})

    result = asyncio.run(go()).data
    assert [v["id"] for v in result["voices"]] == ["kokoro:bm_george", "kokoro:am_fenrir"]
    assert result["voices"][0]["favorite"] is True
    assert result["total"] == 13 + 474 and result["unknown_favorites"] == ["typo"]


# --- synthesis ---------------------------------------------------------------


class PiperFake:
    def __init__(self):
        self.calls = []

    def synthesize_wav(self, text, wav, syn_config=None):
        self.calls.append((text, syn_config.speaker_id))
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(22050)
        wav.writeframes(b"\0\0" * 10)


class KokoroFake:
    def __init__(self):
        self.calls = []

    def create(self, text, voice, speed=1.0, lang="en-us"):
        self.calls.append((text, voice, lang))
        return np.full(100, 2.0, dtype=np.float32), 24000  # out of range: clipped


@pytest.fixture
def piper(monkeypatch):
    fake = PiperFake()
    loaded = []
    monkeypatch.setattr(
        tts._VoiceCache, "get", classmethod(lambda cls, model: loaded.append(model) or fake)
    )
    fake.loaded = loaded
    return fake


def fake_kokoro(monkeypatch, fake):
    monkeypatch.setattr(tts, "_ensure_file", lambda name, url: tts._models_dir() / name)
    monkeypatch.setattr(tts, "_load_kokoro", lambda model, voices: fake)
    return fake


@pytest.fixture
def kokoro(monkeypatch):
    return fake_kokoro(monkeypatch, KokoroFake())


def test_a_libritts_voice_reaches_piper_as_its_model_index(piper, tmp_path):
    # Indexes from the pinned .onnx.json: 3922 is 0, 8699 is 1, 2085 is 903.
    for voice in (None, "libritts:8699", "libritts:2085"):
        tts.synthesize("hi", tmp_path, voice=voice)
    assert [speaker for _, speaker in piper.calls] == [0, 1, 903]
    assert piper.loaded == ["en_US-libritts_r-medium"] * 3


def test_a_piper_name_has_no_speaker_number(piper, tmp_path, monkeypatch):
    monkeypatch.setenv("PIPER_VOICE", "en_US-lessac-medium")
    tts.synthesize("hi", tmp_path)
    assert piper.loaded == ["en_US-lessac-medium"] and piper.calls == [("hi", None)]


def test_cache_key_is_the_resolved_id_and_sound_version(piper, tmp_path, monkeypatch):
    first = tts.synthesize("hi", tmp_path)
    assert first.name == tts._cache_key("hi", "libritts:3922", 1.0)
    monkeypatch.setenv("PIPER_VOICE", "en_US-libritts_r-medium")
    assert tts.synthesize("hi", tmp_path) == first
    assert tts.synthesize("hi", tmp_path, voice="LIBRITTS:3922") == first
    assert tts.synthesize("hi", tmp_path, voice="libritts:8699") != first
    assert len(piper.calls) == 2
    monkeypatch.setattr(tts, "SOUND_VERSION", tts.SOUND_VERSION + 1)
    assert tts.synthesize("hi", tmp_path) != first


def test_a_saved_file_needs_no_voice(tmp_path, monkeypatch):
    (tmp_path / "tts_saved.wav").write_bytes(b"audio")
    monkeypatch.setenv("PIPER_VOICE", "kokoro:nobody")
    for voice in (None, "kokoro:gone"):
        path = tts.synthesize("hi", tmp_path, voice=voice, name="tts_saved.wav")
        assert path == tmp_path / "tts_saved.wav"
    with pytest.raises(_voices.UnknownVoice, match="PIPER_VOICE"):
        tts.synthesize("new", tmp_path)
    with pytest.raises(_voices.UnknownVoice, match="list_voices"):
        tts.synthesize("new", tmp_path, voice="kokoro:gone", name="tts_missing.wav")


def test_kokoro_output_pauses_and_british_english(kokoro, tmp_path):
    long = "word " * 80 + "end."  # one sentence over 300 characters
    text = f"{'a' * 150}. {'b' * 147}. {'c' * 20}! {long}"
    path = tts.synthesize(text, tmp_path, voice="kokoro:bf_emma")
    groups = [t for t, _, _ in kokoro.calls]
    assert groups == [f"{'a' * 150}. {'b' * 147}.", f"{'c' * 20}!", long]
    assert {(voice, lang) for _, voice, lang in kokoro.calls} == {("bf_emma", "en-gb")}
    with wave.open(str(path)) as wav:
        assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (1, 2, 24000)
        samples = np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2")
    pause = round(0.25 * 24000)
    assert len(samples) == 3 * 100 + 2 * pause
    assert set(samples[:100]) == {32767} and set(samples[100 : 100 + pause]) == {0}

    kokoro.calls.clear()
    tts.synthesize("Hi.", tmp_path, voice="kokoro:am_puck")
    assert kokoro.calls == [("Hi.", "am_puck", "en-us")]


@pytest.mark.parametrize(
    "text, groups",
    [
        ("... \n Hello. \n — \n Bye.", ["... Hello. — Bye."]),
        ("x" * 299 + ". ...", ["x" * 299 + ". ..."]),
        ("..." + "\n" + "y" * 400, ["... " + "y" * 400]),
        ('He said "Go." Then left.', ['He said "Go." Then left.']),
        ("...", ["..."]),
        ("z" * 200 + '." ' + "w" * 200, ["z" * 200 + '."', "w" * 200]),
    ],
)
def test_sentence_groups(text, groups):
    assert tts._sentence_groups(text) == groups


def test_two_threads_use_kokoro_one_at_a_time(monkeypatch, tmp_path):
    running, most, loads = [], [], []
    inside = threading.Event()
    release = threading.Event()

    class Slow(KokoroFake):
        def create(self, text, voice, speed=1.0, lang="en-us"):
            running.append(1)
            most.append(len(running))
            inside.set()
            assert release.wait(WAIT)
            running.pop()
            return super().create(text, voice, speed, lang)

    fake = fake_kokoro(monkeypatch, Slow())
    monkeypatch.setattr(tts, "_load_kokoro", lambda m, v: loads.append(1) or fake)
    done = []

    def speak(text):
        done.append(tts.synthesize(text, tmp_path, voice="kokoro:af_sky"))

    threads = [threading.Thread(target=speak, args=(t,)) for t in ("one", "two", "one")]
    for thread in threads:
        thread.start()
    assert inside.wait(WAIT)
    release.set()
    for thread in threads:
        thread.join(WAIT)
    assert len(done) == 3 and max(most) == 1 and loads == [1]
    # The file is looked for again under the lock: "one" was made once.
    assert sorted(t for t, _, _ in fake.calls) == ["one", "two"]


def test_a_download_does_not_hold_up_a_loaded_model(monkeypatch, tmp_path):
    fake = PiperFake()
    tts._VoiceCache._voices["en_US-libritts_r-medium"] = fake
    started, release = threading.Event(), threading.Event()

    def urlopen(url, timeout=None):
        started.set()
        assert release.wait(WAIT)
        raise TimeoutError("timed out")

    monkeypatch.setattr(tts, "urlopen", urlopen)
    failures = []

    def download(voice):
        try:
            tts.synthesize("hi", tmp_path, voice=voice)
        except tts.DownloadError as e:
            failures.append(e)

    threads = [
        threading.Thread(target=download, args=(v,))
        for v in ("piper:en_US-amy-medium", "kokoro:af_sky")
    ]
    for thread in threads:
        thread.start()
    assert started.wait(WAIT)
    try:
        assert tts.synthesize("hi", tmp_path).is_file() and not release.is_set()
        assert not tts._kokoro_lock.locked()  # downloading is not under it
    finally:
        release.set()
        for thread in threads:
            thread.join(WAIT)
    assert len(failures) == 2
