"""Whether a failure means a speaker could not be reached.

A leaf: nothing from this package. Unreachable is a connection error, a
timeout, no route, or no speakers found. A speaker that answered with an
error (UPnP or HTTP) refused, which is something else.
"""

from __future__ import annotations

import errno
import urllib.error
from functools import wraps

import requests
from urllib3.exceptions import ConnectTimeoutError, NewConnectionError

_NETWORK_ERRNOS = {
    errno.ENETDOWN,
    errno.ENETUNREACH,
    errno.EHOSTDOWN,
    errno.EHOSTUNREACH,
    errno.ETIMEDOUT,
}


class NoSpeakersFound(RuntimeError):
    """Raised when configured seeds, learned seeds, the bounded scan, and
    SSDP all find nothing.

    Signals an environment/network failure (same taxonomy as
    `lan_host_ip()`'s failure), not a bad name — see `SpeakerNotFound` for
    that case. The message names every stage's outcome (including any
    learned seeds that were tried) plus actionable hints; FastMCP forwards
    it to the calling agent verbatim.
    """


class SpeakerUnreachable(RuntimeError):
    """What a tool call raises for a speaker it could not reach. `names` is the
    name that was asked for, or all of them: which one failed is not known."""

    def __init__(self, names, cause: BaseException):
        names = [names] if isinstance(names, str) else list(names)
        if len(names) == 1:
            who = f"speaker {names[0]!r}"
        else:
            who = "one of the speakers " + ", ".join(map(repr, names))
        super().__init__(f"{who} cannot be reached: {cause}")


def unreachable(error: BaseException | None) -> bool:
    """Follows `raise ... from`, so our own errors keep their class."""
    while error is not None:
        # HTTPError first: it is an OSError. urllib is the voice download and
        # page fetch, never a speaker command.
        if isinstance(error, (requests.HTTPError, urllib.error.URLError)):
            return False
        if isinstance(
            error,
            (
                requests.ConnectionError,
                requests.Timeout,
                ConnectionError,
                TimeoutError,
                NoSpeakersFound,
                SpeakerUnreachable,
            ),
        ):
            return True
        if isinstance(error, OSError) and error.errno in _NETWORK_ERRNOS:
            return True
        error = error.__cause__
    return False


def never_connected(error: BaseException) -> bool:
    """Whether a `requests` failure happened while connecting, so that nothing
    was sent. A read timeout, a reset or a closed connection is not one."""
    if isinstance(error, requests.ConnectTimeout):
        return True
    if not isinstance(error, requests.ConnectionError) or not error.args:
        return False
    # requests wraps urllib3's MaxRetryError, whose `reason` is the failure.
    reason = getattr(error.args[0], "reason", None)
    return isinstance(reason, (NewConnectionError, ConnectTimeoutError))


def names_speaker(method):
    """For a public method whose first argument names the speaker or speakers
    (and `group`'s second, the members): an unreachable failure says so, with
    the names that were asked for."""

    @wraps(method)
    def inner(self, *args, **kwargs):
        try:
            return method(self, *args, **kwargs)
        except (NoSpeakersFound, SpeakerUnreachable):
            raise
        except Exception as e:
            if not unreachable(e):
                raise
            given = [*args, *kwargs.values()]
            names = given[0]
            if len(given) > 1 and isinstance(given[1], list):
                names = [names, *given[1]]
            raise SpeakerUnreachable(names, e) from e

    return inner
