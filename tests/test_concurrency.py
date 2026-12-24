"""Calls that overlap: the control, topology and discovery locks, and
transport commands against a stale topology view.

Interleavings are forced with events. A thread is known to be waiting for the
control lock when the `contention` fixture says so, so no test guesses with a
sleep. The only timed waits are bounds on a hang, and "still blocked" checks
that can only ever pass by mistake, never fail by one.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from soco import config as soco_config
from soco.exceptions import SoCoSlaveException
from soco.zonegroupstate import ZoneGroupState

from mcp_sonos import controller as controller_mod
from mcp_sonos import playlists as playlists_mod
from mcp_sonos._coordination import ControlLock, topology_lock
from mcp_sonos.controller import GroupingError, SonosController
from mcp_sonos.playlists import PlaylistError

from tests._fakes import FakeHousehold, SoCoFake

WAIT = 5.0  # bound on a hang
BLOCKED = 0.2  # how long a blocked thread is watched
EXTERNAL = "http://cdn.example.com/a.mp3"
# Commands that change who is grouped with whom.
GROUPING = {"join", "unjoin", "partymode"}


class Call(threading.Thread):
    """A call on its own thread; `result()` re-raises what it raised."""

    def __init__(self, fn, *args, name=None, **kwargs):
        super().__init__(daemon=True, name=name)
        self._call = lambda: fn(*args, **kwargs)
        self._value = self._error = None
        self.start()

    def run(self):
        try:
            self._value = self._call()
        except BaseException as e:  # noqa: B036 - handed to the test thread
            self._error = e

    def result(self):
        self.join(WAIT)
        assert not self.is_alive(), f"{self.name} hung"
        if self._error is not None:
            raise self._error
        return self._value


def wait_for(event: threading.Event) -> None:
    assert event.wait(WAIT), "timed out waiting for an event"


class Gate:
    """A step that blocks until the test releases it."""

    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()

    def __call__(self, *args):
        self.entered.set()
        wait_for(self.release)


@pytest.fixture
def contention(monkeypatch):
    """An event set whenever a thread has to wait for a control lock."""
    contended = threading.Event()

    def _enter(lock):
        if not lock._lock.acquire(blocking=False):
            contended.set()
            lock._lock.acquire()
        lock._owner = threading.get_ident()
        lock._depth += 1
        return lock

    monkeypatch.setattr(ControlLock, "__enter__", _enter)
    return contended


class House:
    """A controller over a fake household, recording every command."""

    def __init__(self, ctl: SonosController):
        self.ctl = ctl
        self.household = FakeHousehold()
        self.log: list[tuple[str, str, str]] = []  # thread, speaker, command
        self.speakers = [
            SoCoFake(player_name=name, uid=f"RINCON_{name.upper()}")
            for name in ("Kitchen", "Lounge", "Patio")
        ]
        self.kitchen, self.lounge, self.patio = self.speakers
        self.household.attach(*self.speakers)
        for s in self.speakers:
            s.lock_held = ctl._control.held
            s.on_command = self._record
        self.gates: dict[tuple[str, str], Gate] = {}  # (thread, command)

    def _record(self, speaker, command):
        # An announcement speaks on its own thread, named after its caller's.
        thread = threading.current_thread().name.removeprefix("announce/")
        self.log.append((thread, speaker.player_name, command))
        gate = self.gates.pop((thread, command), None)
        if gate:
            gate()

    def unlocked(self) -> list:
        return [(s.player_name, c) for s in self.speakers for c in s.unlocked_commands]

    def commands(self, thread: str) -> list[str]:
        return [c for t, _, c in self.log if t == thread]


@pytest.fixture
def ctl(monkeypatch, tmp_path):
    monkeypatch.setattr(controller_mod.AudioHost, "start", lambda self: None)
    monkeypatch.setattr(
        controller_mod.AudioHost, "url_for", lambda self, name: f"http://test.invalid/{name}"
    )
    monkeypatch.setattr(
        controller_mod, "synthesize", lambda text, cache_dir, **kw: Path("say.wav")
    )
    monkeypatch.setattr(
        SonosController, "_wait_until_stopped", staticmethod(lambda *a, **kw: None)
    )
    # The controller's waits only: a worker that cannot sleep spins.
    monkeypatch.setattr(
        controller_mod,
        "time",
        SimpleNamespace(sleep=lambda *_: None, monotonic=time.monotonic),
    )
    monkeypatch.setattr(playlists_mod, "POLL_INTERVAL", 0.01)
    monkeypatch.setattr(controller_mod, "CLIP_POLL_SECONDS", 0.001)
    controller = SonosController(cache_dir=tmp_path)
    controller._sleep = lambda *_: None
    yield controller
    for activity in controller.activities.live():
        controller.activities.end(activity)  # lets clip watchers go
    for session in list(controller.playlists._sessions.values()):
        session.stop_event.set()
        if session.thread:
            session.thread.join(WAIT)


@pytest.fixture
def house(monkeypatch, ctl):
    home = House(ctl)
    monkeypatch.setattr(
        controller_mod.sp, "discover_speakers", lambda *a, **kw: list(home.speakers)
    )
    return home


def voice_playlist(ctl, name="pl", count=2):
    """A worker-engine playlist (its URLs are the audio host's)."""
    base = f"http://{ctl._host_ip}:{ctl.audio.port}"
    urls = [f"{base}/{name}{i}.wav" for i in range(count)]
    for i in range(count):
        (ctl.cache_dir / f"{name}{i}.wav").write_bytes(b"RIFF")  # an unknown URL is refused
    ctl.playlists.replace(name, [{"url": url} for url in urls])
    return urls


def playing(speaker: SoCoFake, url: str) -> threading.Event:
    """An event set when `speaker` is told to play `url`."""
    event = threading.Event()
    original = speaker.play_uri

    def play_uri(uri, title=None, force_radio=False):
        original(uri, title)
        if uri == url:
            event.set()

    speaker.play_uri = play_uri
    return event


# ---------------------------------------------------------------------------
# What happens under the control lock, and what never does
# ---------------------------------------------------------------------------


def test_every_command_is_sent_under_the_control_lock(house):
    ctl, kitchen = house.ctl, house.kitchen
    # A native queue that is playing, so play_url and say resume and seek.
    kitchen._queue = ["a", "b"]
    kitchen._transport = {"current_transport_state": "PLAYING"}
    kitchen._track = {**kitchen._track, "playlist_position": "1", "position": "0:00:30"}

    ctl.play_url(["Kitchen", "Lounge"], EXTERNAL)
    ctl.say(["Kitchen"], "hello")
    ctl.say(["all"], "hello", volume=20)
    ctl.play_stream(["Patio"], EXTERNAL)

    ctl.playlists.replace("queue", [{"url": EXTERNAL}])
    ctl.playlist_play(["Lounge"], "queue")
    for control in (ctl.playlists.next_track, ctl.playlists.previous_track):
        control("Lounge")
    ctl.playlists.stop("Lounge")

    first, second = voice_playlist(ctl)
    on_second = playing(kitchen, second)
    on_first = playing(kitchen, first)
    ctl.playlist_play(["Kitchen"], "pl")
    wait_for(on_first)
    ctl.playlists.next_track("Kitchen")  # the worker sends stop, then play_uri
    wait_for(on_second)
    on_first.clear()
    ctl.playlists.previous_track("Kitchen")
    wait_for(on_first)
    # A native queue replaces the running worker.
    ctl.playlist_play(["Kitchen"], "queue")

    for transport in (ctl.pause, ctl.resume, ctl.next_track, ctl.previous_track, ctl.stop):
        transport("Kitchen")
    ctl.group("Kitchen", ["Lounge", "Patio"])
    ctl.ungroup("Patio")
    ctl.partymode("Kitchen")
    ctl.dissolve_all_groups()

    sent = {command for _, _, command in house.log}
    assert sent >= {
        "play", "play_uri", "play_from_queue", "stop", "pause", "next", "previous",
        "seek", "play_mode", "clear_queue", "add_multiple_to_queue",
        "join", "unjoin",
    }
    assert house.unlocked() == []


def test_discovery_synthesis_and_waits_happen_without_the_lock(monkeypatch, house):
    ctl = house.ctl
    held: dict[str, list[bool]] = {"discover": [], "synthesize": [], "wait": [], "sleep": []}

    def note(key, value=None):
        held[key].append(ctl._control.held())
        return value

    monkeypatch.setattr(
        controller_mod.sp,
        "discover_speakers",
        lambda *a, **kw: note("discover", list(house.speakers)),
    )
    monkeypatch.setattr(
        controller_mod, "synthesize", lambda *a, **kw: note("synthesize", Path("say.wav"))
    )
    monkeypatch.setattr(
        SonosController, "_wait_until_stopped", staticmethod(lambda *a, **kw: note("wait"))
    )

    def expired(call, *args):
        ctl._speakers_ts = 0.0  # each call has to discover
        return call(*args)

    expired(ctl.say, ["Kitchen"], "hello")
    expired(ctl.say, ["all"], "hello")
    expired(ctl.play_url, ["Kitchen"], EXTERNAL)
    expired(ctl.partymode, "Kitchen")
    expired(ctl.dissolve_all_groups)
    expired(ctl.group, "Kitchen", ["Lounge"])

    first, _ = voice_playlist(ctl)
    started = playing(house.kitchen, first)
    expired(ctl.playlist_play, ["Kitchen"], "pl")
    wait_for(started)

    # play_stream's settle and confirm waits (the grouping confirmation polls,
    # 0.1s, are under the lock on purpose).
    ctl._sleep = lambda seconds: seconds >= 0.5 and note("sleep")
    expired(ctl.play_stream, ["Patio"], EXTERNAL)

    for key, values in held.items():
        assert values and not any(values), f"{key} ran under the control lock: {values}"
    assert len(held["discover"]) >= 8


# ---------------------------------------------------------------------------
# A slow speaker, and overlapping regroups
# ---------------------------------------------------------------------------


def test_blocked_command_does_not_block_reads_or_volume(house):
    ctl = house.ctl
    ctl.list_speakers()
    gate = house.gates[("stopper", "stop")] = Gate()
    stopper = Call(ctl.stop, "Kitchen", name="stopper")
    wait_for(gate.entered)

    assert len(Call(ctl.list_speakers).result()) == 3
    assert Call(ctl.now_playing, "Patio").result()["speaker"] == "Patio"
    assert Call(ctl.set_volume, "Patio", 12).result()["volume"] == 12
    assert stopper.is_alive()

    gate.release.set()
    stopper.result()


PAIRS = {
    "playlist_play / play_stream": (
        lambda c: c.playlist_play(["Lounge", "Patio"], "queue"),
        lambda c: c.play_stream(["Kitchen", "Patio"], EXTERNAL),
    ),
    "play_url / say": (
        lambda c: c.play_url(["Lounge", "Patio"], EXTERNAL),
        lambda c: c.say(["Kitchen", "Patio"], "hello"),
    ),
    "group / dissolve_all_groups": (
        lambda c: c.group("Patio", ["Lounge"]),
        lambda c: c.dissolve_all_groups(),
    ),
    "ungroup / partymode": (
        lambda c: c.ungroup("Lounge"),
        lambda c: c.partymode("Patio"),
    ),
    "say all / group": (
        lambda c: c.say(["all"], "hello"),
        lambda c: c.group("Lounge", ["Patio"]),
    ),
}


@pytest.mark.parametrize("swap", [False, True], ids=["in-order", "swapped"])
@pytest.mark.parametrize("pair", PAIRS)
def test_overlapping_regroups_never_interleave(house, contention, pair, swap):
    ctl = house.ctl
    ctl.playlists.replace("queue", [{"url": EXTERNAL}])
    house.household.group(house.kitchen, [house.lounge])
    first, second = PAIRS[pair][::-1] if swap else PAIRS[pair]
    # Hold the first call inside its first grouping step.
    gates = {command: Gate() for command in GROUPING}
    for command, gate in gates.items():
        house.gates[("first", command)] = gate
    a = Call(first, ctl, name="first")
    entered = next(g for _ in range(500) for g in gates.values() if g.entered.wait(0.01))
    for command in GROUPING:
        house.gates.pop(("first", command), None)

    b = Call(second, ctl, name="second")
    wait_for(contention)
    assert house.commands("second") == []

    entered.release.set()
    a.result()
    b.result()

    steps = [t for t, _, c in house.log if c in GROUPING]
    assert "second" in steps
    # All of the first call's grouping before any of the second's. `say(all)`
    # ungroups once more after its clip, a separate step that may come last.
    if "say all" in pair:
        say_all = "second" if swap else "first"
        other = "first" if swap else "second"
        start, end = steps.index(other), len(steps) - steps[::-1].index(other)
        assert say_all not in steps[start:end]
    else:
        assert steps == sorted(steps, key=["first", "second"].index)
    assert house.unlocked() == []


# ---------------------------------------------------------------------------
# Topology lock
# ---------------------------------------------------------------------------


def test_real_zone_group_state_serializes_polls_and_cache_clears():
    """The wrap is on SoCo's own class, so it covers objects that discovery
    and `@only_on_master` use."""
    gate = Gate()
    requests: list[str] = []

    class _Service:
        def __init__(self, name, block):
            self.name, self.block = name, block

        def GetZoneGroupState(self):
            requests.append(self.name)
            if self.block:
                gate()
            return {"ZoneGroupState": "<ZoneGroupState><ZoneGroups/></ZoneGroupState>"}

    class _Speaker:
        _is_satellite = False
        ip_address = "192.0.2.1"

        def __init__(self, name, block=False):
            self.zoneGroupTopology = _Service(name, block)

    zgs = ZoneGroupState()
    slow = Call(zgs.poll, _Speaker("slow", block=True))
    wait_for(gate.entered)
    clear = Call(zgs.clear_cache)
    other = Call(zgs.poll, _Speaker("other"))
    clear.join(BLOCKED)
    other.join(BLOCKED)
    assert clear.is_alive() and other.is_alive()
    assert requests == ["slow"]

    gate.release.set()
    slow.result()
    clear.result()
    other.result()
    # The clear could not be overwritten by the poll that was already running.
    assert requests in (["slow", "other"], ["slow"])
    zgs.clear_cache()
    zgs.poll(_Speaker("after"))
    assert requests[-1] == "after"


def test_no_cache_clear_between_a_sync_and_its_read(house):
    ctl, kitchen = house.ctl, house.kitchen
    zgs = kitchen.zone_group_state
    gate = Gate()
    order: list[str] = []

    def read(speaker):
        gate()
        order.append("read")

    syncing = Call(ctl._sync_view, kitchen, read=read)
    wait_for(gate.entered)
    other = Call(lambda: (zgs.clear_cache(), order.append("clear")))
    other.join(BLOCKED)
    assert other.is_alive()

    gate.release.set()
    syncing.result()
    other.result()
    assert order == ["read", "clear"]


def test_topology_lock_is_free_while_sync_view_waits(house):
    ctl, kitchen = house.ctl, house.kitchen
    house.household.enable_lag().group(house.lounge, [kitchen])
    free = []

    def sleep(_):
        def probe():
            got = topology_lock.acquire(timeout=WAIT)
            if got:
                topology_lock.release()
            return got

        free.append(Call(probe).result())
        house.household.group(kitchen, [])

    ctl._sleep = sleep
    ctl._sync_view(kitchen, expect_coordinator=True)
    assert free == [True]


# ---------------------------------------------------------------------------
# Stale views, refusals, and a speaker that really moved
# ---------------------------------------------------------------------------

# tool -> (the fake's method, the call)
TRANSPORT = {
    "pause": ("pause", lambda c: c.pause("Kitchen")),
    "resume": ("play", lambda c: c.resume("Kitchen")),
    "stop": ("stop", lambda c: c.stop("Kitchen")),
    "next_track": ("next", lambda c: c.next_track("Kitchen")),
    "previous_track": ("previous", lambda c: c.previous_track("Kitchen")),
    "playlist_next": ("next", lambda c: c.playlists.next_track("Kitchen")),
    "playlist_previous": ("previous", lambda c: c.playlists.previous_track("Kitchen")),
    "playlist_stop": ("stop", lambda c: c.playlists.stop("Kitchen")),
}


def fail(speaker, method, error, times):
    """Make `speaker.method` raise `error` for its first `times` calls."""
    original = getattr(speaker, method)
    attempts = []

    def wrapper(*args, **kwargs):
        attempts.append(1)
        if len(attempts) <= times:
            raise error
        return original(*args, **kwargs)

    setattr(speaker, method, wrapper)
    return attempts


@pytest.mark.parametrize("tool", TRANSPORT)
def test_transport_recovers_from_one_stale_view(house, tool):
    method, call = TRANSPORT[tool]
    attempts = fail(house.kitchen, method, SoCoSlaveException("stale"), 1)
    call(house.ctl)
    assert len(attempts) == 2
    assert house.unlocked() == []


@pytest.mark.parametrize("tool", TRANSPORT)
def test_transport_reports_a_failed_recovery(house, tool):
    method, call = TRANSPORT[tool]
    attempts = fail(house.kitchen, method, SoCoSlaveException("stale"), 2)
    with pytest.raises(GroupingError):
        call(house.ctl)
    assert len(attempts) == 2


@pytest.mark.parametrize(
    "tool",
    ["resume", "next_track", "previous_track", "playlist_next", "playlist_previous"],
)
def test_transport_reports_a_refusal(house, tool):
    method, call = TRANSPORT[tool]
    fail(house.kitchen, method, RuntimeError("UPnP 701"), 1)
    with pytest.raises(RuntimeError, match="701"):
        call(house.ctl)


def test_transport_follows_a_speaker_that_moved(house):
    ctl = house.ctl
    ctl.list_speakers()
    lounge = house.lounge
    stale = house.kitchen.stop

    def moved_then_refuse():
        house.household.group(lounge, [house.kitchen])
        house.kitchen.stop = stale
        raise SoCoSlaveException("not the coordinator")

    house.kitchen.stop = moved_then_refuse
    assert ctl.stop("Kitchen")["coordinator"] == "Lounge"
    assert lounge.stop_call_count == 1


def test_playlist_follows_a_speaker_that_moved(house):
    ctl, kitchen, lounge = house.ctl, house.kitchen, house.lounge
    first, second = voice_playlist(ctl)
    on_first = playing(kitchen, first)
    on_second = playing(lounge, second)
    ctl.playlist_play(["Kitchen"], "pl")
    wait_for(on_first)

    house.household.group(lounge, [kitchen])
    ctl.playlists.next_track("Kitchen")
    wait_for(on_second)


# ---------------------------------------------------------------------------
# A replaced worker sends nothing more
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("engine", ["worker", "native_queue"])
def test_replaced_worker_never_plays(house, contention, engine):
    ctl, kitchen = house.ctl, house.kitchen
    old = voice_playlist(ctl, "old")
    if engine == "worker":
        voice_playlist(ctl, "new")
    else:
        ctl.playlists.replace("new", [{"url": EXTERNAL}])

    with ctl._control:
        ctl.playlists.play("Kitchen", "old", speaker=kitchen)
        worker = ctl.playlists._sessions[kitchen.uid].thread
        wait_for(contention)  # the old worker is about to play its first item
        result = ctl.playlists.play("Kitchen", "new", speaker=kitchen)
    worker.join(WAIT)

    assert not worker.is_alive()
    assert result["engine"] == engine
    assert not {uri for uri, _ in kitchen.play_uri_log} & set(old)


def test_replaced_worker_does_not_send_its_skip_stop(house, contention):
    ctl, kitchen = house.ctl, house.kitchen
    first, _ = voice_playlist(ctl, "old")
    ctl.playlists.replace("new", [{"url": EXTERNAL}])
    on_first = playing(kitchen, first)
    ctl.playlist_play(["Kitchen"], "old")
    wait_for(on_first)
    worker = ctl.playlists._sessions[kitchen.uid].thread
    with ctl._control:
        ctl.playlists.next_track("Kitchen")
        wait_for(contention)  # the worker wants to stop the track
        ctl.playlists.play("Kitchen", "new", speaker=kitchen)
        mark = len(house.log)
    worker.join(WAIT)

    assert not worker.is_alive()
    assert house.log[mark:] == []


# ---------------------------------------------------------------------------
# Grouping failures are reported
# ---------------------------------------------------------------------------


def test_ungroup_reports_a_failure(house):
    fail(house.patio, "unjoin", OSError("unreachable"), 1)
    with pytest.raises(GroupingError, match="Patio.*unreachable"):
        house.ctl.ungroup("Patio")


def test_dissolve_all_groups_tries_every_speaker_and_names_failures(house):
    house.household.group(house.kitchen, [house.lounge, house.patio])
    fail(house.kitchen, "unjoin", OSError("unreachable"), 1)
    with pytest.raises(GroupingError, match="1 of 3.*Kitchen: unreachable"):
        house.ctl.dissolve_all_groups()
    assert {s for _, s, c in house.log if c == "unjoin"} == {"Lounge", "Patio"}


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


class Discovery:
    """`discover_speakers` whose calls block until released, each returning a
    new list."""

    def __init__(self, monkeypatch):
        self.gates: list[Gate] = [Gate() for _ in range(3)]
        self.lists = [[SoCoFake(player_name=f"S{i}", uid=f"RINCON_{i}")] for i in range(3)]
        self.calls = 0
        monkeypatch.setattr(controller_mod.sp, "discover_speakers", self)

    def __call__(self):
        n = self.calls
        self.calls += 1
        self.gates[n]()
        return self.lists[n]


@pytest.fixture
def discovery(monkeypatch, ctl):
    return Discovery(monkeypatch)


def test_plain_expiry_serves_the_previous_list(ctl, discovery):
    ctl._speakers = previous = [SoCoFake()]
    ctl._speakers_ts = 1e-9  # expired, not invalidated

    refreshing = Call(ctl._speakers_fresh, max_age=0)
    wait_for(discovery.gates[0].entered)
    assert Call(ctl._speakers_fresh, max_age=0).result() is previous

    discovery.gates[0].release.set()
    assert refreshing.result() is discovery.lists[0]
    assert discovery.calls == 1


def test_first_callers_wait_for_one_discovery(ctl, discovery):
    first = Call(ctl._speakers_fresh)
    wait_for(discovery.gates[0].entered)
    second = Call(ctl._speakers_fresh)
    second.join(BLOCKED)
    assert second.is_alive()

    discovery.gates[0].release.set()
    assert first.result() is second.result() is discovery.lists[0]
    assert discovery.calls == 1


def test_invalidation_during_discovery_is_not_lost(ctl, discovery):
    first = Call(ctl._speakers_fresh)
    wait_for(discovery.gates[0].entered)

    ctl._invalidate_speakers()
    waiting = Call(ctl._speakers_fresh)
    discovery.gates[0].release.set()
    assert first.result() is discovery.lists[0]
    assert ctl._speakers_ts == 0.0 or discovery.gates[1].entered.is_set()

    # The caller that came after the invalidation gets a new list.
    wait_for(discovery.gates[1].entered)
    discovery.gates[1].release.set()
    assert waiting.result() is discovery.lists[1]
    assert ctl._speakers_ts != 0.0
    assert discovery.calls == 2


# ---------------------------------------------------------------------------
# Atomic replace, and the request timeout
# ---------------------------------------------------------------------------


def test_playlist_from_page_keeps_old_contents_on_failure(monkeypatch, ctl):
    ctl.playlists.replace("pl", [{"url": EXTERNAL, "title": "old"}])
    monkeypatch.setattr(
        controller_mod,
        "extract_audio_urls",
        lambda *a, **kw: [
            {"url": EXTERNAL, "title": "a"},
            {"url": "ftp://nope", "title": "b"},
        ],
    )
    for name in ("pl", "fresh"):
        with pytest.raises(PlaylistError):
            ctl.playlist_from_page(name, "http://example.com/page")

    assert [i.title for i in ctl.playlists.get("pl").items] == ["old"]
    assert [p["name"] for p in ctl.playlists.list_all()] == ["pl"]


def test_running_worker_plays_replaced_contents(monkeypatch, house):
    ctl, kitchen = house.ctl, house.kitchen
    first, _ = voice_playlist(ctl)
    on_first = playing(kitchen, first)
    ctl.playlist_play(["Kitchen"], "pl")
    wait_for(on_first)
    playlist = ctl.playlists.get("pl")
    new = f"http://{ctl._host_ip}:{ctl.audio.port}/new.wav"
    on_new = playing(kitchen, new)
    (ctl.cache_dir / "new.wav").write_bytes(b"RIFF")
    monkeypatch.setattr(controller_mod, "extract_audio_urls", lambda *a, **kw: [{"url": new, "title": "new"}])

    ctl.playlist_from_page("pl", "http://example.com/page")

    assert ctl.playlists.get("pl") is playlist
    ctl.playlists.next_track("Kitchen")
    wait_for(on_new)
    assert [uri for uri, _ in kitchen.play_uri_log] == [first, new]


def test_soco_request_timeout_is_lowered():
    assert soco_config.REQUEST_TIMEOUT == (3, 10)  # (connect, answer)
