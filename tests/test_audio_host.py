"""AudioHost over real sockets."""

from __future__ import annotations

import http.client
import socket
import time

import pytest

from mcp_sonos.audio_host import AudioHost
from mcp_sonos.library import MusicLibrary, Root


DATA = bytes(range(256)) * 16  # 4096 bytes


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    """One host for the module: tests share it, each with its own music folder."""
    base = tmp_path_factory.mktemp("audio-host")
    music, cache = base / "music", base / "cache"
    music.mkdir()
    cache.mkdir()
    (cache / "speech.wav").write_bytes(DATA)
    library = MusicLibrary([Root("music", music.resolve())])
    with pytest.MonkeyPatch.context() as patch:
        patch.delenv("AUDIO_PORT", raising=False)
        host = AudioHost(cache, "127.0.0.1", contains=library.contains, timeout=0.5)
    host.start()
    yield host, music
    host.stop()


@pytest.fixture
def setup(server, tmp_path):
    """(host, this test's own music folder, a folder outside every music folder)."""
    host, shared = server
    music = shared / tmp_path.name
    music.mkdir()
    return host, music, tmp_path


def _song(music, name="a.flac", data=DATA):
    path = music / name
    path.write_bytes(data)
    return path


def _request(url: str, method: str = "GET", headers: dict | None = None):
    hostport, _, path = url.removeprefix("http://").partition("/")
    conn = http.client.HTTPConnection(hostport, timeout=5)
    conn.request(method, "/" + path, headers=headers or {})
    response = conn.getresponse()
    body = response.read()
    conn.close()
    return response, body


def test_register_gives_one_opaque_url_per_file(setup):
    host, music, _ = setup
    song = _song(music, "a, b & c.FLAC")
    url = host.register(song)
    assert url == host.register(str(song))
    assert url.startswith(f"http://127.0.0.1:{host.port}/m/") and url.endswith(".flac")
    response, body = _request(url)
    assert (response.status, body) == (200, DATA)
    assert response.headers["Content-Length"] == "4096"
    assert response.headers["Accept-Ranges"] == "bytes"
    assert response.version == 10


@pytest.mark.parametrize(
    "ext,kind",
    [("mp3", "audio/mpeg"), ("wav", "audio/x-wav"), ("flac", "audio/flac"),
     ("m4a", "audio/mp4"), ("ogg", "audio/ogg")],
)
def test_content_types(setup, ext, kind):
    host, music, _ = setup
    assert _request(host.register(_song(music, f"s.{ext}")))[0].headers["Content-Type"] == kind


@pytest.mark.parametrize("kind", ["registered", "speech"])
@pytest.mark.parametrize(
    "header,status,first,last",
    [
        ("bytes=1000-1999", 206, 1000, 1999),
        ("bytes=4000-", 206, 4000, 4095),
        ("bytes=-100", 206, 3996, 4095),
        ("bytes=-9999", 206, 0, 4095),
        ("bytes=4090-9999", 206, 4090, 4095),
        ("bytes=0-1,4-5", 200, 0, 4095),
        ("bytes=9-3", 200, 0, 4095),
        ("bytes=abc", 200, 0, 4095),
        ("items=0-1", 200, 0, 4095),
    ],
)
def test_ranges(setup, kind, header, status, first, last):
    host, music, _ = setup
    url = host.register(_song(music)) if kind == "registered" else host.url_for("speech.wav")
    response, body = _request(url, headers={"Range": header})
    assert response.status == status
    assert body == DATA[first : last + 1]
    assert response.headers["Content-Length"] == str(len(body))
    if status == 206:
        assert response.headers["Content-Range"] == f"bytes {first}-{last}/4096"


@pytest.mark.parametrize("header", ["bytes=4096-", "bytes=9000-9001", "bytes=-0"])
def test_unsatisfiable_range(setup, header):
    host, music, _ = setup
    response, body = _request(host.register(_song(music)), headers={"Range": header})
    assert (response.status, body) == (416, b"")
    assert response.headers["Content-Range"] == "bytes */4096"


def test_head(setup):
    host, music, _ = setup
    url = host.register(_song(music))
    response, body = _request(url, "HEAD", {"Range": "bytes=0-1"})
    assert (response.status, body, response.headers["Content-Length"]) == (200, b"", "4096")


def test_speech_url_is_unchanged(setup):
    host, _, _ = setup
    assert host.url_for("speech.wav") == f"http://127.0.0.1:{host.port}/speech.wav"
    response, body = _request(host.url_for("speech.wav"))
    assert (body, response.headers["Content-Type"]) == (DATA, "audio/x-wav")


def test_nothing_else_is_reachable(setup):
    host, music, tmp_path = setup
    _song(music)
    (tmp_path / "secret.txt").write_text("secret")
    (host.root / "link.wav").symlink_to(tmp_path / "secret.txt")
    base = f"http://127.0.0.1:{host.port}"
    for path in ["/", "/m/", "/m", "/m/unknown.flac", "/a.flac", "/../secret.txt",
                 "/%2e%2e/secret.txt", "/..%2fsecret.txt", "/link.wav", "/%00", "//["]:
        response, body = _request(base + path)
        assert response.status == 404, path
        assert b"secret" not in body and b"a.flac" not in body


def test_containment_is_checked_on_every_request(setup):
    host, music, tmp_path = setup
    song = _song(music)
    url = host.register(song)
    outside = tmp_path / "outside.flac"
    outside.write_bytes(b"outside")
    song.unlink()
    assert _request(url)[0].status == 404
    song.symlink_to(outside)
    assert _request(url)[0].status == 404


def test_register_refuses_outside_files(setup):
    host, music, tmp_path = setup
    outside = tmp_path / "outside.flac"
    outside.write_bytes(b"x")
    (music / "link.flac").symlink_to(outside)
    for path in (outside, music / "link.flac"):
        with pytest.raises(ValueError):
            host.register(path)


def test_stalled_client_neither_blocks_others_nor_stays(setup):
    host, music, _ = setup
    url = host.register(_song(music, "big.flac", b"z" * (32 * 1024 * 1024)))
    stalled = socket.socket()
    stalled.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    stalled.connect(("127.0.0.1", host.port))
    stalled.sendall(f"GET /{url.split('/', 3)[3]} HTTP/1.0\r\n\r\n".encode())
    stalled.recv(100)  # the response has started; now stop reading
    started = time.monotonic()
    assert _request(host.url_for("speech.wav"))[1] == DATA
    assert time.monotonic() - started < 1.0
    time.sleep(1.2)  # past the 0.5 s socket timeout
    stalled.settimeout(5)
    received = 0
    try:
        while chunk := stalled.recv(1 << 20):
            received += len(chunk)
    except ConnectionResetError:
        pass
    stalled.close()
    assert received < 32 * 1024 * 1024, "the server should have given up"


def test_dropped_requests_are_silent(setup, capfd):
    host, music, _ = setup
    url = host.register(_song(music, "big.flac", b"z" * (8 * 1024 * 1024)))
    for _ in range(5):
        client = socket.create_connection(("127.0.0.1", host.port))
        client.sendall(f"GET /{url.split('/', 3)[3]} HTTP/1.0\r\n\r\n".encode())
        client.recv(10)
        client.close()
    time.sleep(0.5)
    assert _request(host.url_for("speech.wav"))[0].status == 200
    assert capfd.readouterr() == ("", "")


def test_default_socket_timeout_is_60_seconds(tmp_path):
    assert AudioHost(tmp_path, "127.0.0.1", port=8999).timeout == 60.0
