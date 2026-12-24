"""Which failures mean a speaker could not be reached."""

from __future__ import annotations

import errno
import socket
import threading
import urllib.error

import pytest
import requests
from soco import SoCo
from soco.exceptions import SoCoSlaveException, SoCoUPnPException
from soco.services import Service
from urllib3.exceptions import MaxRetryError, NewConnectionError, ProtocolError

from mcp_sonos import _coordination

from mcp_sonos._coordination import GroupingError
from mcp_sonos._reach import (
    NoSpeakersFound,
    SpeakerUnreachable,
    names_speaker,
    never_connected,
    unreachable,
)


def caused_by(error: BaseException, cause: BaseException) -> BaseException:
    error.__cause__ = cause
    return error


@pytest.mark.parametrize(
    "error",
    [
        requests.ConnectionError("refused"),
        requests.ConnectTimeout("connect"),
        requests.ReadTimeout("read"),
        ConnectionResetError(),
        socket.timeout(),
        OSError(errno.EHOSTUNREACH, "No route to host"),
        OSError(errno.ENETUNREACH, "Network is unreachable"),
        NoSpeakersFound("none"),
        SpeakerUnreachable("Kitchen", ConnectionError()),
        caused_by(GroupingError("join failed"), requests.ConnectionError()),
    ],
    ids=repr,
)
def test_unreachable(error):
    assert unreachable(error)


@pytest.mark.parametrize(
    "error",
    [
        SoCoUPnPException("Transition not available", "701", "<xml/>"),
        SoCoSlaveException("not the coordinator"),
        requests.HTTPError("403"),
        urllib.error.URLError("page fetch"),
        urllib.error.HTTPError("http://x", 404, "missing", {}, None),
        OSError(errno.ENOENT, "no such file"),
        ValueError("bad"),
        caused_by(GroupingError("refused"), SoCoSlaveException("no")),
        None,
    ],
    ids=repr,
)
def test_not_unreachable(error):
    assert not unreachable(error)


# ---------------------------------------------------------------------------
# A connection never made is tried once more
# ---------------------------------------------------------------------------


def refused() -> requests.ConnectionError:
    reason = NewConnectionError(None, "no route")
    return requests.ConnectionError(MaxRetryError(None, "/", reason))


class Answer:
    status_code = 200
    headers: dict = {}
    text = (
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body>'
        "<u:R xmlns:u=\"urn:x\"><State>ok</State></u:R></s:Body></s:Envelope>"
    )


@pytest.fixture
def wire(monkeypatch):
    """`requests.post` raises what is queued, then answers."""
    failures, sent = [], []

    def post(url, **kwargs):
        sent.append(kwargs["headers"]["SOAPACTION"])
        if failures:
            raise failures.pop(0)
        return Answer()

    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(_coordination, "CONNECT_RETRY_PAUSE_SECONDS", 0)
    return failures, sent


@names_speaker
def send(_self, name: str, action: str):
    service = SoCo("192.0.2.1").avTransport  # never contacted: `post` is faked
    return service.send_command(action, [("InstanceID", 0)])


@pytest.mark.parametrize("action", ["GetTransportInfo", "Stop"])
@pytest.mark.parametrize(
    "failure", [requests.ConnectTimeout("slow"), refused()], ids=["timeout", "refused"]
)
def test_one_failed_connect_is_retried(wire, action, failure):
    failures, sent = wire
    failures.append(failure)
    assert send(None, "Kitchen", action) == {"State": "ok"}
    assert len(sent) == 2


def test_two_failed_connects_are_unreachable(wire):
    failures, sent = wire
    failures.extend([refused(), refused()])
    with pytest.raises(SpeakerUnreachable, match="'Kitchen' cannot be reached"):
        send(None, "Kitchen", "Stop")
    assert len(sent) == 2


@pytest.mark.parametrize(
    "failure",
    [
        requests.ReadTimeout("read"),
        requests.ConnectionError(ProtocolError("Connection aborted.", ConnectionResetError())),
        requests.HTTPError("403"),
    ],
    ids=["read timeout", "reset", "answer"],
)
def test_what_may_have_arrived_is_not_repeated(wire, failure):
    failures, sent = wire
    failures.append(failure)
    with pytest.raises((SpeakerUnreachable, requests.HTTPError)):
        send(None, "Kitchen", "Stop")
    assert len(sent) == 1


def test_the_wrap_is_installed_once():
    wrapped = Service.send_command
    _coordination._install_connect_retry()
    assert Service.send_command is wrapped
    assert not hasattr(wrapped.__wrapped__, "__wrapped__")


def failure_of(port: int) -> Exception:
    with pytest.raises(requests.ConnectionError) as caught:
        requests.post(f"http://127.0.0.1:{port}/", data=b"x", timeout=(2, 2))
    return caught.value


def test_real_refused_connection_was_never_made():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))  # bound, not listening: refused
        assert never_connected(failure_of(sock.getsockname()[1]))


def test_real_closed_connection_may_have_arrived():
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()

        def close_on_request() -> None:
            conn, _ = server.accept()
            conn.recv(1024)
            conn.close()

        thread = threading.Thread(target=close_on_request, daemon=True)
        thread.start()
        assert not never_connected(failure_of(server.getsockname()[1]))
        thread.join(2)
