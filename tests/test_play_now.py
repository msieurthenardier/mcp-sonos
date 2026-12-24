"""`play_url` returning once the speaker plays, the clip watcher, reloading a
paused stream, and music across grouping changes. The household and fixtures
are `test_concurrency.py`'s; its fakes model the hardware facts in leg 4.
"""

from __future__ import annotations

import threading
import wave

import pytest

from mcp_sonos import controller as controller_mod
from mcp_sonos import tts as tts_mod

from tests.test_concurrency import (  # noqa: F401 - fixtures
    EXTERNAL,
    WAIT,
    Call,
    Gate,
    ctl,
    house,
    playing,
    wait_for,
)
from tests.test_precedence import (
    at,
    audio,
    end_clips,
    native_queue,
    start_playlist,
    ticks,
    transport,
)

CLIP = "http://cdn.example.com/clip.mp3"


def after_play(speaker, state, status="OK", duration="0:00:00", uri=None):
    """`play_uri` on `speaker` leaves it in `state` instead of PLAYING."""
    original = speaker.play_uri

    def play_uri(url, title=None, force_radio=False):
        original(url, title)
        transport(speaker, state, status)
        speaker._track = {**speaker._track, "duration": duration}

    speaker.play_uri = play_uri


def sleeps(ctl) -> list:
    """Record `play_url`'s waits, and whether the control lock was held."""
    seen: list = []
    ctl._sleep = lambda seconds: seen.append((seconds, ctl._control.held()))
    return seen


def returns(speaker) -> int:
    return speaker.call_log.count("play_from_queue")


# ---------------------------------------------------------------------------
# What `play_url` reports
# ---------------------------------------------------------------------------


def test_a_clip_that_plays_returns_at_once(house):
    waits = sleeps(house.ctl)
    result = house.ctl.play_url(["Kitchen"], CLIP)
    assert result["state"] == "PLAYING" and "replaced" not in result
    assert waits == []


@pytest.mark.parametrize(
    "status, reads", [("ERROR_OCCURRED", 2), ("OK", 10)], ids=["refused", "stopped"]
)
def test_a_clip_that_does_not_play_is_an_error_and_the_queue_returns(
    house, status, reads
):
    native_queue(house.kitchen)
    after_play(house.kitchen, "STOPPED", status)
    waits = sleeps(house.ctl)
    with pytest.raises(RuntimeError, match="did not play"):
        house.ctl.play_url(["Kitchen"], CLIP)
    assert waits == [(0.2, False)] * (reads - 1)
    end_clips(house.ctl)
    assert returns(house.kitchen) == 1


def test_a_very_short_clip_may_already_be_over(house):
    after_play(house.kitchen, "STOPPED", duration="0:00:02")
    assert house.ctl.play_url(["Kitchen"], CLIP)["state"] == "STOPPED"


def test_a_slow_source_is_returned_as_it_is_after_six_seconds(house):
    after_play(house.kitchen, "TRANSITIONING")
    waits = sleeps(house.ctl)
    assert house.ctl.play_url(["Kitchen"], CLIP)["state"] == "TRANSITIONING"
    assert waits == [(0.2, False)] * 29


def test_a_clip_stopped_while_starting_is_replaced(house):
    ctl = house.ctl
    after_play(house.kitchen, "TRANSITIONING")
    gate = Gate()
    ctl._sleep = lambda seconds: gate.entered.is_set() or gate()
    call = Call(ctl.play_url, ["Kitchen"], CLIP)
    wait_for(gate.entered)
    ctl.stop("Kitchen")
    gate.release.set()
    assert call.result()["replaced"] is True


# ---------------------------------------------------------------------------
# The clip watcher
# ---------------------------------------------------------------------------


def test_a_slow_clip_that_never_plays_still_gives_the_queue_back(house):
    native_queue(house.kitchen)
    after_play(house.kitchen, "TRANSITIONING")
    sleeps(house.ctl)
    house.ctl.play_url(["Kitchen"], CLIP)
    end_clips(house.ctl, house.kitchen)
    assert returns(house.kitchen) == 1


def test_a_clip_taken_over_from_outside_gives_nothing_back(house):
    native_queue(house.kitchen)
    house.ctl.play_url(["Kitchen"], CLIP)
    house.kitchen._track = {**house.kitchen._track, "uri": "http://elsewhere/x.mp3"}
    for watcher in house.ctl._clip_watchers:
        watcher.join(WAIT)
        assert not watcher.is_alive()
    assert returns(house.kitchen) == 0


def test_the_watcher_gives_up_after_the_timeout(monkeypatch, house):
    monkeypatch.setattr(controller_mod, "PLAY_URL_RESUME_TIMEOUT_SECONDS", 0)
    native_queue(house.kitchen)
    house.ctl.play_url(["Kitchen"], CLIP)
    end_clips(house.ctl)
    assert returns(house.kitchen) == 0
    assert house.kitchen._transport["current_transport_state"] == "PLAYING"


def test_the_watcher_ends_when_its_clip_is_replaced(house):
    house.ctl.play_url(["Kitchen"], CLIP)
    first = house.ctl._clip_watchers[0]
    house.ctl.play_stream(["Kitchen"], EXTERNAL)
    first.join(WAIT)
    assert not first.is_alive()


# ---------------------------------------------------------------------------
# Only a speaker's own, coordinated queue comes back (squawk 0012)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("call", ["say", "play_url"])
def test_an_announcement_on_a_follower_starts_no_old_queue(house, call):
    ctl, lounge = house.ctl, house.lounge
    house.household.group(house.kitchen, [lounge])
    native_queue(lounge)  # a follower says PLAYING, and has a leftover queue
    if call == "say":
        ctl.say(["Lounge"], "hello")
    else:
        ctl.play_url(["Lounge"], CLIP)
        end_clips(ctl, lounge)
    assert returns(lounge) == 0


def test_a_leftover_queue_under_other_music_does_not_start(house):
    native_queue(house.kitchen)
    house.kitchen._current_uri = "x-rincon-mp3radio://cdn.example.com/radio"
    house.ctl.say(["Kitchen"], "hello")
    assert returns(house.kitchen) == 0


# ---------------------------------------------------------------------------
# A paused stream
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("paused_state", ["PAUSED_PLAYBACK", "STOPPED"])
def test_resume_loads_a_paused_stream_again(house, paused_state):
    ctl, kitchen = house.ctl, house.kitchen
    ctl.play_stream(["Kitchen"], EXTERNAL)
    kitchen.pause = lambda: transport(kitchen, paused_state)
    ctl.pause("Kitchen")

    result = ctl.resume("Kitchen")

    assert result["state"] == "PLAYING" and "replaced" not in result
    assert audio(kitchen) == [EXTERNAL, EXTERNAL]
    assert "play" not in [c for _, _, c in house.log]


def test_resume_leaves_someone_elses_audio_to_a_bare_play(house):
    ctl, kitchen = house.ctl, house.kitchen
    ctl.play_stream(["Kitchen"], EXTERNAL)
    ctl.pause("Kitchen")
    kitchen._current_uri = "http://elsewhere/x.mp3"
    ctl.resume("Kitchen")
    assert audio(kitchen) == [EXTERNAL]
    assert house.log[-1][2] == "play"


# ---------------------------------------------------------------------------
# Grouping changes
# ---------------------------------------------------------------------------


def lounge_takes_over(house, urls):
    """The playlist goes on from Lounge with its next song."""
    ctl, lounge = house.ctl, house.lounge
    activity = ctl.activities.on(lounge.uid)
    assert activity.owner == lounge.uid and house.kitchen.uid not in activity.members
    assert audio(lounge) == []  # it carries on; nothing was reloaded
    at(lounge, "0:02:59", "0:03:00")
    ticks(ctl)
    following = playing(lounge, urls[1])
    transport(lounge, "STOPPED")
    wait_for(following)
    ticks(ctl)
    assert ctl.playlists.status("Lounge")["speaker"] == "Lounge"
    worker = ctl.playlists._sessions[lounge.uid].thread
    ctl.stop("Lounge")
    worker.join(WAIT)
    assert not worker.is_alive() and not ctl.playlists._sessions


@pytest.mark.parametrize("call", ["ungroup", "group"])
def test_playlist_stays_with_the_members_its_coordinator_left(house, call):
    ctl = house.ctl
    urls, _ = start_playlist(house, ["Kitchen", "Lounge"])
    if call == "ungroup":
        ctl.ungroup("Kitchen")
    else:
        ctl.group("Patio", ["Kitchen"])
    lounge_takes_over(house, urls)


def test_the_worker_is_held_while_the_group_changes(house):
    ctl = house.ctl
    urls, worker = start_playlist(house, ["Kitchen", "Lounge"])
    at(house.kitchen, "0:01:00")
    ticks(ctl)
    gate = house.gates[("regroup", "join")] = Gate()  # Kitchen has left, stopped
    regroup = Call(ctl.group, "Patio", ["Kitchen"], name="regroup")
    wait_for(gate.entered)
    ticks(ctl, 10)
    assert worker.is_alive()
    gate.release.set()
    regroup.result()
    lounge_takes_over(house, urls)


def test_a_stream_moves_with_its_members(house):
    ctl = house.ctl
    ctl.play_stream(["Kitchen", "Lounge"], EXTERNAL)
    ctl.ungroup("Kitchen")
    assert ctl.activities.on(house.lounge.uid).owner == house.lounge.uid
    assert ctl.activities.on(house.kitchen.uid) is None


def test_music_that_does_not_move_ends(house):
    ctl = house.ctl
    _, worker = start_playlist(house, ["Kitchen", "Lounge"])
    house.household._carry_on = lambda *a: transport(house.kitchen, "STOPPED")
    ctl.ungroup("Kitchen")
    worker.join(WAIT)
    assert not worker.is_alive()
    assert not ctl.activities.live()


def test_ungrouping_a_follower_leaves_the_music(house):
    ctl = house.ctl
    _, worker = start_playlist(house, ["Kitchen", "Lounge"])
    ctl.ungroup("Lounge")
    assert ctl.activities.on(house.kitchen.uid).members == {house.kitchen.uid}
    ticks(ctl)
    assert worker.is_alive()


@pytest.mark.parametrize("call", ["dissolve_all_groups", "partymode", "say_all"])
def test_followers_are_detached_before_coordinators(house, call):
    ctl = house.ctl
    # Sorted by name, the coordinator would otherwise go first.
    house.household.group(house.kitchen, [house.lounge, house.patio])
    if call == "dissolve_all_groups":
        ctl.dissolve_all_groups()
    elif call == "partymode":
        ctl.partymode("Patio")
    else:
        ctl.say(["all"], "hello")
    detached = [name for _, name, c in house.log if c == "unjoin"]
    assert detached[0] != "Kitchen"
    assert detached.index("Lounge") < (
        detached.index("Kitchen") if "Kitchen" in detached else len(detached)
    )


def test_dissolving_leaves_the_music_where_it_was(house):
    ctl = house.ctl
    _, worker = start_playlist(house, ["Kitchen", "Lounge"])
    ctl.dissolve_all_groups()
    ticks(ctl)
    assert worker.is_alive()
    assert house.kitchen._transport["current_transport_state"] == "PLAYING"
    assert house.lounge._transport["current_transport_state"] != "PLAYING"


def test_stop_on_a_speaker_that_left_in_the_app_spares_the_group(house):
    ctl = house.ctl
    _, worker = start_playlist(house, ["Kitchen", "Lounge"])
    house.household.do_unjoin(house.lounge.uid)  # not through this service

    ctl.stop("Lounge")

    ticks(ctl)
    assert worker.is_alive()
    assert house.kitchen._transport["current_transport_state"] == "PLAYING"
    assert ctl.activities.on(house.kitchen.uid).members == {house.kitchen.uid}


def test_stop_on_a_speaker_not_grouped_yet_still_wins(house):
    ctl = house.ctl
    ctl.playlists.replace("queue", [{"url": EXTERNAL}])
    gate = house.gates[("starter", "join")] = Gate()
    starter = Call(ctl.playlist_play, ["Kitchen", "Lounge"], "queue", name="starter")
    wait_for(gate.entered)
    stopper = Call(ctl.stop, "Lounge", name="stopper")
    for _ in range(int(WAIT * 100)):
        if not ctl.activities.live():
            break
        threading.Event().wait(0.01)
    assert not ctl.activities.live()  # cancelled without the control lock
    gate.release.set()
    assert starter.result()["replaced"] is True
    stopper.result()


# ---------------------------------------------------------------------------
# Speech synthesis
# ---------------------------------------------------------------------------


def test_the_same_text_synthesized_twice_at_once_succeeds(monkeypatch, tmp_path):
    both = threading.Barrier(2)

    class _Voice:
        def synthesize_wav(self, text, wav: wave.Wave_write, syn_config=None):
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(22050)
            both.wait(WAIT)  # both temporary files are open
            wav.writeframes(b"\0\0" * 10)

    monkeypatch.setattr(tts_mod._VoiceCache, "get", classmethod(lambda cls, name: _Voice()))
    calls = [Call(tts_mod.synthesize, "hello", tmp_path) for _ in range(2)]
    first, second = (c.result() for c in calls)
    assert first == second
    assert [p.name for p in tmp_path.iterdir()] == [first.name]
