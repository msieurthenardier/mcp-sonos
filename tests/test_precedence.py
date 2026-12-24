"""The newest request wins, and stop, pause, next, previous and resume act on
what is playing (DD-3, DD-4, DD-8, DD-9). Interleavings are forced with events,
as in `test_concurrency.py`, whose fake household this uses.
"""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from soco.exceptions import SoCoException

from mcp_sonos import controller as controller_mod
from mcp_sonos._activity import ANNOUNCEMENT, PAUSED, PLAYING, AnnouncementPlaying
from mcp_sonos.controller import SonosController
from mcp_sonos.playlists import PlaybackError

from tests.test_concurrency import (  # noqa: F401 - fixtures
    EXTERNAL,
    GROUPING,
    WAIT,
    Call,
    Gate,
    contention,
    ctl,
    fail,
    house,
    playing,
    voice_playlist,
    wait_for,
)

REAL_WAIT = SonosController._wait_until_stopped  # before any fixture patches it


def ticks(ctl, count=4):
    """Let the worker go round `count` times."""
    event = ctl.playlists._iteration_event
    for _ in range(count):
        event.clear()
        wait_for(event)


def audio(speaker) -> list[str]:
    return [uri for uri, _ in speaker.play_uri_log]


def worker_of(ctl, speaker):
    return ctl.playlists._sessions[speaker.uid].thread


def start_playlist(house, members=("Kitchen",), count=3):
    """A worker playlist on Kitchen, playing its first song."""
    urls = voice_playlist(house.ctl, count=count)
    started = playing(house.kitchen, urls[0])
    house.ctl.playlist_play(list(members), "pl")
    wait_for(started)
    ticks(house.ctl)
    return urls, worker_of(house.ctl, house.kitchen)


def at(speaker, position, duration="0:03:00"):
    speaker._track = {**speaker._track, "position": position, "duration": duration}


def transport(speaker, state, status="OK"):
    speaker._transport = {
        "current_transport_state": state,
        "current_transport_status": status,
    }


def native_queue(speaker):
    """A native queue started elsewhere, playing."""
    speaker._queue = ["a", "b"]
    speaker._transport = {"current_transport_state": "PLAYING"}
    speaker._track = {**speaker._track, "playlist_position": "2", "position": "0:00:30"}


def end_clips(ctl, *speakers) -> None:
    """The clips on `speakers` end; wait for their watchers."""
    for speaker in speakers:
        transport(speaker, "STOPPED")
    for watcher in ctl._clip_watchers:
        watcher.join(WAIT)
        assert not watcher.is_alive()


def clip_gate(monkeypatch) -> Gate:
    """Hold the first clip's wait open."""
    gate = Gate()

    def wait(speaker, timeout=None, cancelled=None):
        if not gate.entered.is_set():
            gate()

    monkeypatch.setattr(SonosController, "_wait_until_stopped", staticmethod(wait))
    return gate


# ---------------------------------------------------------------------------
# Overlapping music requests
# ---------------------------------------------------------------------------

REQUESTS = {
    "play_url": lambda c, names, tag: c.play_url(names, f"{EXTERNAL}?{tag}"),
    "play_stream": lambda c, names, tag: c.play_stream(names, f"{EXTERNAL}?{tag}"),
    "playlist_play": lambda c, names, tag: c.playlist_play(names, tag),
}
OLDER = ["Lounge", "Patio"]
NEWER = ["Kitchen", "Patio"]


def overlap_setup(house):
    for tag in ("older", "newer"):
        house.ctl.playlists.replace(tag, [{"url": f"{EXTERNAL}?{tag}"}])
    house.household.group(house.kitchen, [house.lounge])


def assert_newer_won(house):
    """Exactly the newer request's group, and only its audio after it began."""
    coordinators = [
        s for s in (house.kitchen, house.patio)
        if house.household.is_coordinator(s.uid)
        and house.household.members_of(s.uid)
        == sorted([house.kitchen.uid, house.patio.uid])
    ]
    assert len(coordinators) == 1
    c0 = coordinators[0]
    if audio(c0):  # a playlist of external URLs plays from the native queue
        assert audio(c0)[-1].endswith("?newer") or "play_from_queue" in c0.call_log
    heard = [t for t, _, c in house.log if c in ("play_uri", "play_from_queue")]
    assert heard and heard[-1] == "newer"
    assert house.unlocked() == []


@pytest.mark.parametrize("newer", REQUESTS)
@pytest.mark.parametrize("older", REQUESTS)
def test_newer_request_arrives_while_the_older_is_grouping(house, contention, older, newer):
    overlap_setup(house)
    gates = {command: Gate() for command in GROUPING}
    for command, gate in gates.items():
        house.gates[("older", command)] = gate
    a = Call(REQUESTS[older], house.ctl, OLDER, "older", name="older")
    entered = next(g for _ in range(500) for g in gates.values() if g.entered.wait(0.01))
    for command in GROUPING:
        house.gates.pop(("older", command), None)
    b = Call(REQUESTS[newer], house.ctl, NEWER, "newer", name="newer")
    wait_for(contention)
    entered.release.set()

    assert a.result()["replaced"] is True
    assert "replaced" not in b.result()
    assert "play_uri" not in house.commands("older")
    assert_newer_won(house)


@pytest.mark.parametrize("newer", REQUESTS)
@pytest.mark.parametrize("older", REQUESTS)
def test_older_request_reaches_the_lock_after_the_newer(monkeypatch, house, older, newer):
    overlap_setup(house)
    gate = Gate()
    resolve = house.ctl._resolve_targets

    def slow_resolve(names):
        targets = resolve(names)
        if names == OLDER:
            gate()
        return targets

    monkeypatch.setattr(house.ctl, "_resolve_targets", slow_resolve)
    a = Call(REQUESTS[older], house.ctl, OLDER, "older", name="older")
    wait_for(gate.entered)
    assert "replaced" not in Call(
        REQUESTS[newer], house.ctl, NEWER, "newer", name="newer"
    ).result()
    gate.release.set()

    assert a.result()["replaced"] is True
    assert house.commands("older") == []
    assert_newer_won(house)


@pytest.mark.parametrize("newer", [*REQUESTS, "stop", "pause"])
def test_request_during_a_settling_stream_replaces_it(house, newer):
    ctl = house.ctl
    overlap_setup(house)
    gate = Gate()
    ctl._sleep = lambda seconds: seconds >= 1.0 and not gate.entered.is_set() and gate()
    a = Call(ctl.play_stream, ["Kitchen"], f"{EXTERNAL}?older", name="older")
    wait_for(gate.entered)
    if newer in REQUESTS:
        REQUESTS[newer](ctl, ["Kitchen"], "newer")
    else:
        getattr(ctl, newer)("Kitchen")
    gate.release.set()

    assert a.result()["replaced"] is True
    assert f"{EXTERNAL}?older" not in audio(house.kitchen)


def test_an_older_stop_does_not_kill_newer_music(monkeypatch, house):
    ctl = house.ctl
    gate = Gate()
    resolve = ctl._resolve

    def slow_resolve(name):
        if not gate.entered.is_set():
            gate()
        return resolve(name)

    monkeypatch.setattr(ctl, "_resolve", slow_resolve)
    stopper = Call(ctl.stop, "Kitchen", name="stopper")
    wait_for(gate.entered)
    assert "replaced" not in ctl.play_stream(["Kitchen"], EXTERNAL)
    gate.release.set()

    assert stopper.result()["replaced"] is True
    assert house.commands("stopper") == []
    assert house.kitchen._transport["current_transport_state"] == "PLAYING"


# ---------------------------------------------------------------------------
# stop
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["Kitchen", "Lounge"])
@pytest.mark.parametrize("tool", ["stop", "playlist_stop"])
def test_stop_ends_a_worker_playlist(house, tool, name):
    ctl = house.ctl
    urls, worker = start_playlist(house, ["Kitchen", "Lounge"])
    stop = ctl.stop if tool == "stop" else ctl.playlists.stop
    stop(name)
    worker.join(WAIT)

    assert not worker.is_alive()
    assert audio(house.kitchen) == urls[:1]
    assert house.kitchen._transport["current_transport_state"] == "STOPPED"
    assert ctl.playlists.status("Kitchen")["engine"] == "native_queue"


def test_stop_while_a_playlist_is_starting_wins_and_later_music_plays(house, contention):
    ctl = house.ctl
    urls = voice_playlist(ctl)
    gate = house.gates[("starter", "join")] = Gate()
    starter = Call(ctl.playlist_play, ["Kitchen", "Lounge"], "pl", name="starter")
    wait_for(gate.entered)
    stopper = Call(ctl.stop, "Kitchen", name="stopper")
    wait_for(contention)
    gate.release.set()

    assert starter.result()["replaced"] is True
    stopper.result()
    assert audio(house.kitchen) == []
    started = playing(house.kitchen, urls[0])
    ctl.playlist_play(["Kitchen"], "pl")
    wait_for(started)


def test_stop_while_the_page_loads_wins(monkeypatch, house):
    ctl = house.ctl
    gate = Gate()

    def extract(*args, **kwargs):
        gate()
        return [{"url": EXTERNAL, "title": "a"}]

    monkeypatch.setattr(controller_mod, "extract_audio_urls", extract)
    call = Call(ctl.playlist_from_page, "page", "http://example.com/", speakers=["Kitchen"])
    wait_for(gate.entered)
    ctl.stop("Kitchen")
    gate.release.set()

    assert call.result()["replaced"] is True
    assert "play_from_queue" not in house.kitchen.call_log


def test_stop_and_pause_raise_when_the_speaker_keeps_playing(house):
    ctl, kitchen = house.ctl, house.kitchen
    for tool in ("stop", "pause"):
        transport(kitchen, "PLAYING")
        calls = []
        setattr(kitchen, tool, lambda: calls.append(1))
        with pytest.raises(PlaybackError, match="still playing"):
            getattr(ctl, tool)("Kitchen")
        assert len(calls) == 2  # once more after resyncing


@pytest.mark.parametrize("tool", ["stop", "pause"])
def test_stop_and_pause_succeed_on_a_stopped_speaker(house, tool):
    fail(house.kitchen, tool, SoCoException("701"), times=1)
    assert getattr(house.ctl, tool)("Kitchen")["state"] == "STOPPED"


def test_refused_pause_names_stop_and_leaves_the_music_playing(house):
    ctl, kitchen = house.ctl, house.kitchen
    ctl.play_stream(["Kitchen"], EXTERNAL)
    fail(kitchen, "pause", SoCoException("701"), times=2)
    with pytest.raises(PlaybackError, match="Use stop instead"):
        ctl.pause("Kitchen")
    assert ctl.activities.on(kitchen.uid).state == PLAYING


# ---------------------------------------------------------------------------
# pause, resume, next, previous on a worker playlist
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("tool", ["pause", "playlist"])
def test_paused_playlist_does_not_advance_and_resumes(house, tool):
    ctl, kitchen = house.ctl, house.kitchen
    urls, _ = start_playlist(house, ["Kitchen", "Lounge"])
    at(kitchen, "0:01:00")
    ticks(ctl)
    ctl.pause("Lounge")
    ticks(ctl, 10)
    assert audio(kitchen) == urls[:1]
    assert ctl.playlists.status("Kitchen")["paused"] is True

    result = ctl.resume("Lounge")
    ticks(ctl)
    assert result["engine"] == "worker"
    assert kitchen._transport["current_transport_state"] == "PLAYING"
    assert audio(kitchen) == urls[:1]  # a bare play, not a reload


def test_pause_between_two_songs_holds_the_second(monkeypatch, house):
    ctl, kitchen = house.ctl, house.kitchen
    urls, _ = start_playlist(house)
    gate = Gate()
    playable = ctl.playlists._playable

    def slow_playable(item):  # between choosing the song and sending it
        if threading.current_thread().name.startswith("playlist-") and not gate.entered.is_set():
            gate()
        return playable(item)

    monkeypatch.setattr(ctl.playlists, "_playable", slow_playable)
    at(kitchen, "0:02:59")
    ticks(ctl)
    transport(kitchen, "STOPPED")
    wait_for(gate.entered)  # the first song ended; the second is not started
    ctl.pause("Kitchen")
    gate.release.set()
    ticks(ctl, 10)
    assert audio(kitchen) == urls[:1]

    second = playing(kitchen, urls[1])
    ctl.resume("Kitchen")
    wait_for(second)
    assert audio(kitchen) == urls[:2]


def test_resume_replays_when_the_speaker_lost_the_song(house):
    ctl, kitchen = house.ctl, house.kitchen
    urls, _ = start_playlist(house)
    at(kitchen, "0:01:00")
    ticks(ctl)
    kitchen.pause = lambda: transport(kitchen, "STOPPED")
    ctl.pause("Kitchen")
    ticks(ctl, 10)
    assert audio(kitchen) == urls[:1]

    again = playing(kitchen, urls[0])
    ctl.resume("Kitchen")
    wait_for(again)
    assert audio(kitchen) == [urls[0], urls[0]]


def test_delete_ends_a_paused_playlist(house):
    ctl = house.ctl
    _, worker = start_playlist(house)
    ctl.pause("Kitchen")
    ctl.playlists.delete("pl")
    worker.join(WAIT)
    assert not worker.is_alive()


@pytest.mark.parametrize("paused", [False, True])
def test_next_and_previous_move_the_worker_playlist(house, paused):
    ctl, kitchen = house.ctl, house.kitchen
    urls, _ = start_playlist(house, ["Kitchen", "Lounge"])
    for tool, url in ((ctl.next_track, urls[1]), (ctl.previous_track, urls[0])):
        if paused:
            ctl.pause("Kitchen")
        moved = playing(kitchen, url)
        result = tool("Lounge")
        assert result["engine"] == "worker" and result["signaled"] in ("next", "previous")
        wait_for(moved)
        ticks(ctl)
    assert audio(kitchen) == [urls[0], urls[1], urls[0]]
    assert kitchen.next_call_count == kitchen.previous_call_count == 0


@pytest.mark.parametrize("tool", ["next_track", "previous_track", "resume"])
def test_skip_and_resume_error_during_an_announcement(monkeypatch, house, tool):
    ctl = house.ctl
    gate = clip_gate(monkeypatch)
    speech = Call(ctl.say, ["Kitchen"], "hello")
    wait_for(gate.entered)
    with pytest.raises(AnnouncementPlaying):
        getattr(ctl, tool)("Kitchen")
    gate.release.set()
    assert "interrupted" not in speech.result()


# ---------------------------------------------------------------------------
# A blocking clip and the queue underneath it
# ---------------------------------------------------------------------------

CLIPS = {
    "play_url": lambda c: c.play_url(["Kitchen"], f"{EXTERNAL}?clip"),
    "say": lambda c: c.say(["Kitchen"], "hello"),
}


def start_clip(monkeypatch, ctl, clip):
    """Start a clip and leave it playing. Returns what ends it."""
    if clip == "play_url":
        result = CLIPS[clip](ctl)
        return lambda: result
    gate = clip_gate(monkeypatch)
    call = Call(CLIPS[clip], ctl)
    wait_for(gate.entered)

    def finish():
        gate.release.set()
        return call.result()

    return finish


@pytest.mark.parametrize("tool", ["stop", "pause"])
@pytest.mark.parametrize("clip", CLIPS)
def test_stop_or_pause_during_a_clip_keeps_the_queue_from_returning(
    monkeypatch, house, clip, tool
):
    ctl = house.ctl
    native_queue(house.kitchen)
    finish = start_clip(monkeypatch, ctl, clip)
    getattr(ctl, tool)("Kitchen")
    finish()
    if tool == "pause":
        ctl.stop("Kitchen")  # lets the paused clip's watcher go
    end_clips(ctl, house.kitchen)
    assert "play_from_queue" not in house.kitchen.call_log


@pytest.mark.parametrize(
    "first,second",
    [(a, b) for a in CLIPS for b in CLIPS if (a, b) != ("say", "say")],
)
def test_a_second_clip_inherits_the_queue_return(monkeypatch, house, first, second):
    ctl = house.ctl
    native_queue(house.kitchen)
    finish = start_clip(monkeypatch, ctl, first)
    CLIPS[second](ctl)
    result = finish()
    if first == "say":
        assert result["interrupted"] is True
    end_clips(ctl, house.kitchen)
    assert house.kitchen.call_log.count("play_from_queue") == 1
    assert house.kitchen.play_from_queue_last_index == 1


def test_real_clip_wait_returns_once_cancelled(house):
    transport(house.kitchen, "PLAYING")
    cancelled = threading.Event()
    looked = threading.Event()
    info = house.kitchen.get_current_transport_info

    def watched():
        looked.set()
        return info()

    house.kitchen.get_current_transport_info = watched
    waiter = Call(REAL_WAIT, house.kitchen, 60, cancelled)
    wait_for(looked)
    cancelled.set()
    waiter.result()


@pytest.mark.parametrize("newer", ["stop", "play_url", "nothing"])
def test_say_all_ungroups_only_if_nothing_else_happened(monkeypatch, house, newer):
    ctl = house.ctl
    gate = clip_gate(monkeypatch)
    speech = Call(ctl.say, ["all"], "hello", name="speech")
    wait_for(gate.entered)
    before = house.commands("speech").count("unjoin")
    if newer == "stop":
        ctl.stop("Lounge")
    elif newer == "play_url":
        ctl.play_url(["Kitchen"], EXTERNAL, detach=False)
    gate.release.set()
    result = speech.result()

    ungrouped_again = house.commands("speech").count("unjoin") > before
    assert ungrouped_again is (newer == "nothing")
    assert result.get("interrupted", False) is (newer != "nothing")


def test_a_waiting_announcement_survives_newer_music_and_gives_it_back(
    monkeypatch, house
):
    ctl = house.ctl
    gate = Gate()

    def synthesize(text, cache_dir, **kwargs):
        gate()
        return Path("say.wav")

    monkeypatch.setattr(controller_mod, "synthesize", synthesize)
    speech = Call(ctl.say, ["Kitchen"], "hello", name="speech")
    wait_for(gate.entered)
    ctl.stop("Kitchen")
    ctl.play_stream(["Kitchen"], EXTERNAL)
    gate.release.set()
    assert "interrupted" not in speech.result()
    heard = audio(house.kitchen)
    assert heard[0] == heard[-1] == EXTERNAL and heard[1].endswith("say.wav")


# ---------------------------------------------------------------------------
# Our own side effects
# ---------------------------------------------------------------------------


def test_playlist_stopped_as_a_bystander_does_not_go_on(house):
    ctl = house.ctl
    urls, worker = start_playlist(house, ["Kitchen", "Lounge"])
    ctl.play_url(["Lounge"], EXTERNAL)  # detaches Lounge, stops Kitchen
    worker.join(WAIT)
    assert not worker.is_alive()
    assert audio(house.kitchen) == urls[:1]
    assert ctl.activities.on(house.kitchen.uid) is None


@pytest.mark.parametrize("call", ["group", "partymode"])
def test_playlist_ends_when_its_speaker_stops_coordinating(house, call):
    ctl = house.ctl
    urls, worker = start_playlist(house)

    def party():  # the plain fake's partymode does nothing
        house.kitchen.join(house.patio)

    house.patio.partymode = party
    if call == "group":
        ctl.group("Patio", ["Kitchen"])
    else:
        ctl.partymode("Patio")
    worker.join(WAIT)
    assert not worker.is_alive()
    assert audio(house.kitchen) == urls[:1]


def test_group_changes_update_the_members(house):
    ctl = house.ctl
    start_playlist(house)
    ctl.group("Kitchen", ["Lounge"])
    activity = ctl.activities.on(house.lounge.uid)
    assert activity.members == {house.kitchen.uid, house.lounge.uid}
    ctl.ungroup("Lounge")
    assert activity.members == {house.kitchen.uid} and not activity.ended


def test_a_grouping_call_ends_an_announcement(monkeypatch, house):
    ctl = house.ctl
    gate = clip_gate(monkeypatch)
    speech = Call(ctl.say, ["Kitchen"], "hello")
    wait_for(gate.entered)
    ctl.group("Patio", ["Kitchen"])
    assert ctl.activities.on(house.kitchen.uid, ANNOUNCEMENT) is None
    gate.release.set()
    assert speech.result()["interrupted"] is True


# ---------------------------------------------------------------------------
# Stop from outside the service (DD-9)
# ---------------------------------------------------------------------------


def run_first_song(house, position, duration="0:03:00"):
    urls, worker = start_playlist(house, count=2)
    at(house.kitchen, position, duration)
    ticks(house.ctl)
    return urls, worker


@pytest.mark.parametrize("position", ["0:00:00", "0:00:06", "0:02:54"])
def test_song_stopped_early_ends_the_playlist(house, position):
    urls, worker = run_first_song(house, position)
    transport(house.kitchen, "STOPPED")
    at(house.kitchen, "0:00:00")
    worker.join(WAIT)
    assert not worker.is_alive()
    assert audio(house.kitchen) == urls[:1]


@pytest.mark.parametrize(
    "position, duration, status",
    [
        ("0:02:55", "0:03:00", "OK"),  # within the last 5 s
        ("0:02:59", "0:03:00", "OK"),
        ("0:00:12", "0:00:12", "OK"),
        ("0:00:06", "NOT_IMPLEMENTED", "OK"),  # duration unknown
        ("0:00:06", "0:00:00", "OK"),
        ("0:00:06", "0:03:00", "ERROR_OCCURRED"),  # a refused file
    ],
)
def test_song_that_ends_moves_on(house, position, duration, status):
    urls, _ = run_first_song(house, position, duration)
    second = playing(house.kitchen, urls[1])
    transport(house.kitchen, "STOPPED", status)
    wait_for(second)


def test_song_never_seen_playing_moves_on(house):
    ctl, kitchen = house.ctl, house.kitchen
    urls = voice_playlist(ctl)
    play_uri = kitchen.play_uri

    def refused(uri, title=None, force_radio=False):
        play_uri(uri, title)
        at(kitchen, "0:00:00")
        transport(kitchen, "STOPPED")

    kitchen.play_uri = refused
    second = playing(kitchen, urls[1])
    ctl.playlist_play(["Kitchen"], "pl")
    wait_for(second)


@pytest.mark.parametrize("paused_by", ["app", "service"])
def test_paused_song_then_stopped_outside_ends_the_playlist(house, paused_by):
    ctl, kitchen = house.ctl, house.kitchen
    urls, worker = run_first_song(house, "0:01:00")
    if paused_by == "app":
        transport(kitchen, "PAUSED_PLAYBACK")
    else:
        ctl.pause("Kitchen")
        assert ctl.activities.on(kitchen.uid).state == PAUSED
    ticks(ctl)
    transport(kitchen, "STOPPED")
    worker.join(WAIT)
    assert not worker.is_alive()
    assert audio(kitchen) == urls[:1]


def test_app_resume_of_a_paused_playlist_is_noticed(house):
    ctl, kitchen = house.ctl, house.kitchen
    urls, _ = run_first_song(house, "0:01:00")
    ctl.pause("Kitchen")
    ticks(ctl)
    transport(kitchen, "PLAYING")
    ticks(ctl, 10)
    assert ctl.activities.on(kitchen.uid).state == PLAYING


def test_pause_in_flight_is_not_taken_for_an_app_resume(house, contention):
    ctl, kitchen = house.ctl, house.kitchen
    start_playlist(house)
    gate = house.gates[("pauser", "pause")] = Gate()
    pauser = Call(ctl.pause, "Kitchen", name="pauser")
    wait_for(gate.entered)  # marked paused, the speaker still PLAYING
    wait_for(contention)  # the worker saw that, and is waiting to look again
    gate.release.set()
    pauser.result()
    ticks(ctl, 10)
    assert ctl.activities.on(kitchen.uid).state == PAUSED


# ---------------------------------------------------------------------------
# The number is taken on entry, before anything slow
# ---------------------------------------------------------------------------


def slow_library(monkeypatch, ctl, tmp_path) -> Gate:
    """`play_file` blocks reading the song."""
    gate = Gate()
    song = SimpleNamespace(file=tmp_path / "a.mp3", title="A", duration=100.0)

    def read(path):
        gate()
        return song

    monkeypatch.setattr(ctl.library, "roots", [SimpleNamespace(path=tmp_path)])
    monkeypatch.setattr(ctl.library, "song", read)
    monkeypatch.setattr(ctl.audio, "register", lambda file: f"{EXTERNAL}?file")
    return gate


@pytest.mark.parametrize("newer", ["stop", "pause", "playlist_play"])
def test_a_request_sent_while_play_file_reads_the_file_wins(
    monkeypatch, house, tmp_path, newer
):
    ctl = house.ctl
    ctl.playlists.replace("pl", [{"url": f"{EXTERNAL}?newer"}])
    gate = slow_library(monkeypatch, ctl, tmp_path)
    older = Call(ctl.play_file, ["Kitchen"], "music/a.mp3", name="older")
    wait_for(gate.entered)
    if newer == "playlist_play":
        ctl.playlist_play(["Kitchen"], "pl")
    else:
        getattr(ctl, newer)("Kitchen")
    gate.release.set()

    assert older.result()["replaced"] is True
    assert f"{EXTERNAL}?file" not in audio(house.kitchen)
    assert "play_uri" not in house.commands("older")


@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.resume("Kitchen"),
        lambda c: c.next_track("Kitchen"),
        lambda c: c.playlists.next_track("Kitchen"),
    ],
    ids=["resume", "next_track", "playlist_next"],
)
def test_a_stop_sent_while_a_resume_or_skip_looks_up_the_speaker_wins(
    monkeypatch, house, call
):
    ctl = house.ctl
    native_queue(house.kitchen)
    gate = Gate()
    resolve, lookup = ctl._resolve, ctl.playlists._resolve_coordinator

    def slow(real):
        def wrapped(name):
            found = real(name)
            if not gate.entered.is_set():
                gate()
            return found

        return wrapped

    monkeypatch.setattr(ctl, "_resolve", slow(resolve))
    monkeypatch.setattr(ctl.playlists, "_resolve_coordinator", slow(lookup))
    older = Call(call, ctl, name="older")
    wait_for(gate.entered)
    ctl.stop("Kitchen")
    gate.release.set()

    assert older.result()["replaced"] is True
    assert house.commands("older") == []
