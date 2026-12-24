"""`SonosController.play_file` on the registered-file path."""

from __future__ import annotations

import urllib.request

import pytest

from mcp_sonos import controller as controller_mod
from mcp_sonos.controller import SonosController
from tests import _media as m


@pytest.fixture
def make(monkeypatch, tmp_path):
    """A controller over real folders and a real audio host; what it would play is recorded."""
    monkeypatch.delenv("AUDIO_PORT", raising=False)
    built: list[SonosController] = []

    def _make(*folders, serve=False):
        if not serve:  # registering needs no running server
            monkeypatch.setattr(controller_mod.AudioHost, "start", lambda self: None)
        if folders:
            monkeypatch.setenv("AUDIO_MEDIA_ROOT", ":".join(str(f) for f in folders))
        controller = SonosController(cache_dir=tmp_path / "cache")
        built.append(controller)
        controller.played = []

        def play_url(seq, speakers, url, title, *, detach, duration):
            controller.played.append((url, title))
            return {"url": url}

        controller._play_url = play_url
        return controller

    yield _make
    for controller in built:
        controller.audio.stop()
        controller.library.close()


def _put(folder, name, **tags):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(m.mp3(4, **tags))
    return path


def _fetch(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=5) as response:
        return response.read()


def test_same_named_files_serve_their_own_bytes(make, tmp_path):
    a = _put(tmp_path / "one", "song.mp3", title="First")
    b = _put(tmp_path / "two", "song.mp3", title="Second")
    controller = make(a.parent, b.parent, serve=True)
    first = controller.play_file(["Kitchen"], "one/song.mp3")
    second = controller.play_file(["Kitchen"], str(b))
    assert first["staged_file"] == str(a.resolve()) and second["staged_file"] == str(b.resolve())
    assert first["url"] != second["url"]
    assert [title for _url, title in controller.played] == ["First", "Second"]
    assert _fetch(first["url"]) == a.read_bytes()
    assert _fetch(second["url"]) == b.read_bytes()
    assert list((tmp_path / "cache").rglob("*.mp3")) == []  # nothing copied


def test_title_argument_and_filename_fallback(make, tmp_path):
    song = _put(tmp_path / "music", "02 - Untagged.mp3")
    controller = make(song.parent)
    controller.play_file(["Kitchen"], "music/02 - Untagged.mp3")
    controller.play_file(["Kitchen"], str(song), title="mine")
    assert [t for _u, t in controller.played] == ["Untagged", "mine"]


def test_refusals(make, tmp_path):
    music = tmp_path / "music"
    _put(music, "a.mp3")
    secret = _put(tmp_path, "secret.mp3")
    (music / "link.mp3").symlink_to(secret)
    (music / "a.txt").write_text("x")
    controller = make(music)
    for path, error, text in [
        ("music/../secret.mp3", ValueError, "outside"),
        ("music/link.mp3", ValueError, "outside"),
        (str(secret), ValueError, "outside"),
        (str(music / "a.txt"), ValueError, "unsupported extension"),
        ("music/none.mp3", FileNotFoundError, "no such song"),
        (str(music / "none.mp3"), FileNotFoundError, "no such song"),
    ]:
        with pytest.raises(error, match=text):
            controller.play_file(["Kitchen"], path)
    assert controller.played == []


def test_no_folder_configured_or_present(make, tmp_path):
    with pytest.raises(ValueError, match="play_file is disabled"):
        make().play_file(["Kitchen"], "a.mp3")
    with pytest.raises(ValueError, match="does not exist"):
        make(tmp_path / "missing").play_file(["Kitchen"], "a.mp3")
