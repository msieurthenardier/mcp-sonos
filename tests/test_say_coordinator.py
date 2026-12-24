"""Regression test for the `say()` coordinator-routing bug.

Background (mission Known Issues): `smoke_test.py say()` fails with
`play_uri can only be called/used on the coordinator in a group` even
when `list_groups` reports the target speaker as its own singleton
coordinator. Reproduced 2 of 3 prior debrief smoke runs.

Investigation finding (Leg 04 Phase B): the SoCo Python object's
`group.coordinator` view and `coord.uid` agree — there is no
controller-visible divergence before the call. The divergence lives
between SoCo's in-process cache and the Sonos firmware. The fix shape
is therefore a `SoCoSlaveException`-catching retry: resync the
coordinator's own topology view and try once more. It never rediscovers,
because it runs under the control lock.

`SoCoSlaveException` is imported here (not in `tests/_fakes.py`), per
the fake's docstring contract that it stays SoCo-free.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from soco.exceptions import SoCoSlaveException

from mcp_sonos import controller as controller_mod
from mcp_sonos.controller import SonosController

from tests._fakes import SoCoFake


class _SlaveOnPlayUriFake(SoCoFake):
    """A SoCoFake whose `group.coordinator` view says coordinator-of-one,
    but whose `play_uri` raises `SoCoSlaveException` — modeling the
    SoCo-cache-vs-firmware divergence the mission Known Issue exhibits."""

    def play_uri(self, uri, title=None, force_radio=False):  # type: ignore[override]
        raise SoCoSlaveException(
            "play_uri can only be called/used on the coordinator in a group"
        )


@pytest.fixture
def stub_controller(monkeypatch, tmp_path):
    """Build a SonosController without binding the audio host port or
    hitting the network, and without invoking Piper TTS."""
    # Don't start the real HTTP audio host (binds a TCP port).
    monkeypatch.setattr(controller_mod.AudioHost, "start", lambda self: None)

    # Don't run Piper — synthesize() would try to download a voice.
    def _fake_synthesize(text, cache_dir, **kwargs):
        cache_dir = Path(cache_dir)
        cache_dir.mkdir(parents=True, exist_ok=True)
        out = cache_dir / "fake_tts.wav"
        out.write_bytes(b"RIFFfake")
        return out

    monkeypatch.setattr(controller_mod, "synthesize", _fake_synthesize)
    monkeypatch.setattr(
        controller_mod.AudioHost,
        "url_for",
        lambda self, filename: f"http://test.invalid/{filename}",
    )
    # `_wait_until_stopped` polls transport state; the fake transitions
    # to PLAYING on play_uri and never back to STOPPED on its own.
    # Skip the wait — the bug under test is in the play_uri call itself.
    monkeypatch.setattr(
        SonosController, "_wait_until_stopped", staticmethod(lambda *a, **kw: None)
    )

    ctl = SonosController(cache_dir=tmp_path)
    return ctl


def test_say_recovers_after_view_resync(monkeypatch, stub_controller):
    """Happy-path recovery: the first `play_uri` raises `SoCoSlaveException`
    (stale SoCo view), `say()` resyncs the coordinator's own view and retries.
    It does not rediscover: discovery never runs under the control lock."""
    speaker = SoCoFake(player_name="Kitchen", uid="RINCON_STALE001")
    speaker.play_uri_raise = SoCoSlaveException("not the coordinator")
    calls = {"n": 0}

    def _fake_discover(*a, **kw):
        calls["n"] += 1
        return [speaker]

    monkeypatch.setattr(controller_mod.sp, "discover_speakers", _fake_discover)

    result = stub_controller.say(["Kitchen"], "hello world")

    assert calls["n"] == 1
    assert result["coordinator"] == "Kitchen"
    assert speaker._track["uri"].startswith("http://test.invalid/")


def test_say_reports_grouping_error_when_the_retry_also_fails(
    monkeypatch, stub_controller
):
    """Worst-case bound: a `play_uri` that keeps raising surfaces as
    `GroupingError` after exactly one retry."""
    attempts = []

    class _AlwaysSlave(_SlaveOnPlayUriFake):
        def play_uri(self, uri, title=None, force_radio=False):
            attempts.append(uri)
            super().play_uri(uri, title)

    speaker = _AlwaysSlave(player_name="Kitchen", uid="RINCON_STALEA")
    monkeypatch.setattr(controller_mod.sp, "discover_speakers", lambda *a, **k: [speaker])

    with pytest.raises(controller_mod.GroupingError):
        stub_controller.say(["Kitchen"], "hello world")

    assert len(attempts) == 2
