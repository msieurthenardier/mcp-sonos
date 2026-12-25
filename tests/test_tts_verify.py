"""Unit tests for `mcp_sonos.tts`: the pins and the model downloads.

No network and no model: `urlopen` is replaced by a fake.
"""

from __future__ import annotations

import hashlib
import http.client

import pytest

from mcp_sonos import tts
from mcp_sonos._reach import unreachable
from mcp_sonos.tts import DownloadError, _hash_voice_file, _verify_or_log

BODY = b"m" * 4096


class Response:
    """What `urlopen` returns: `body` in one read, then `error` or the end."""

    def __init__(self, body=BODY, length=None, error=None):
        self.body, self.error = body, error
        self.headers = {"Content-Length": str(len(body) if length is None else length)}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, _):
        body, self.body = self.body, b""
        if not body and self.error:
            raise self.error
        return body


@pytest.fixture
def pin(monkeypatch):
    def set_pin(name, content=BODY):
        monkeypatch.setitem(tts.PINNED_HASHES, name, hashlib.sha256(content).hexdigest())

    return set_pin


@pytest.fixture
def serve(monkeypatch):
    """Answer the next downloads with these responses (or errors), in order."""
    asked: list[str] = []

    def answer(*responses):
        queue = list(responses)

        def urlopen(url, timeout=None):
            asked.append(url)
            response = queue.pop(0)
            if isinstance(response, BaseException):
                raise response
            return response

        monkeypatch.setattr(tts, "urlopen", urlopen)
        return asked

    return answer


def files():
    return sorted(p.name for p in tts._models_dir().iterdir())


def test_hash_voice_file_known_content(tmp_path):
    p = tmp_path / "test.bin"
    p.write_bytes(b"hello world")
    assert _hash_voice_file(p) == hashlib.sha256(b"hello world").hexdigest()


def test_no_pin_warns_with_the_hash(tmp_path, caplog):
    p = tmp_path / "other.onnx"
    p.write_bytes(b"x")
    with caplog.at_level("WARNING"):
        _verify_or_log("other.onnx", p)
    assert "no pinned hash" in caplog.text and _hash_voice_file(p) in caplog.text


def test_every_model_of_the_catalog_is_pinned():
    model = "en_US-libritts_r-medium"
    for name in (f"{model}.onnx", f"{model}.onnx.json", tts.KOKORO_MODEL, tts.KOKORO_VOICES):
        assert len(tts.PINNED_HASHES[name]) == 64


def test_a_download_is_checked_and_named(pin, serve):
    pin("a.onnx")
    asked = serve(Response())
    path = tts._ensure_file("a.onnx", "http://x/a.onnx")
    assert path.read_bytes() == BODY and files() == ["a.onnx"]
    assert tts._ensure_file("a.onnx", "http://x/a.onnx") == path and len(asked) == 1


@pytest.mark.parametrize("name", ["a.onnx", "a.onnx.json", "v.bin"])
def test_a_downloaded_mismatch_is_quarantined_by_file_name(pin, serve, name):
    pin(name, b"something else")
    serve(Response(), Response(b"something else"))
    with pytest.raises(DownloadError, match="hash mismatch") as error:
        tts._ensure_file(name, f"http://x/{name}")
    assert not unreachable(error.value) and files() == [f"{name}.suspect"]
    assert tts._ensure_file(name, f"http://x/{name}").read_bytes() == b"something else"


@pytest.mark.parametrize("name", ["a.onnx", "a.onnx.json"])
def test_a_file_already_there_is_checked(pin, name):
    pin(name, b"something else")
    (tts._models_dir() / name).write_bytes(BODY)
    with pytest.raises(DownloadError, match="hash mismatch"):
        tts._ensure_file(name, f"http://x/{name}")
    assert files() == [f"{name}.suspect"]


@pytest.mark.parametrize(
    "failure",
    [
        ConnectionRefusedError("refused"),
        TimeoutError("timed out"),
        Response(length=len(BODY) * 2),  # closed early: no error from read()
        Response(length=len(BODY) * 2, error=TimeoutError("timed out")),
        Response(length=len(BODY) * 2, error=ConnectionResetError("reset")),
        Response(length=len(BODY) * 2, error=http.client.IncompleteRead(b"")),
    ],
    ids=["refused", "timeout", "short", "timeout-midway", "reset-midway", "incomplete"],
)
def test_a_failed_download_leaves_nothing_and_is_retried(serve, failure):
    serve(failure, Response())
    with pytest.raises(DownloadError) as error:
        tts._ensure_file("a.onnx", "http://x/a.onnx")
    assert not unreachable(error.value) and files() == []
    assert tts._ensure_file("a.onnx", "http://x/a.onnx").read_bytes() == BODY


def test_an_interrupted_download_leaves_no_part_file(serve):
    serve(Response(length=len(BODY) * 2, error=KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        tts._ensure_file("a.onnx", "http://x/a.onnx")
    assert files() == []
