"""Announcements wait in line, speak on their own threads and give the
speakers back (DD-4, DD-6, DD-7). Speech is held open by the test; nothing
here waits for real.
"""

from __future__ import annotations

import queue
import threading
import wave
from pathlib import Path

import pytest
from soco.exceptions import SoCoException

from mcp_sonos import controller as controller_mod
from mcp_sonos._activity import PAUSED, ActivityRegistry, AnnouncementPlaying
from mcp_sonos._line import AnnouncementLine, LineFull
from mcp_sonos.controller import SonosController

from tests.test_concurrency import (  # noqa: F401 - fixtures
    EXTERNAL,
    WAIT,
    Call,
    Gate,
    contention,
    ctl,
    house,
    wait_for,
)
from tests.test_precedence import (
    at,
    audio,
    native_queue,
    start_playlist,
    ticks,
    transport,
)

SPEECH = "http://test.invalid/say.wav"


class Speech:
    def __init__(self, speaker, timeout, cancelled):
        self.speaker, self.timeout, self.cancelled = speaker, timeout, cancelled
        self.over = threading.Event()

    def end(self):
        self.over.set()


@pytest.fixture
def speeches(monkeypatch, house):
    """Every speech lasts until the test ends it, or something cuts it off."""
    started: queue.Queue = queue.Queue()
    every: list[Speech] = []

    def wait(speaker, timeout, cancelled):
        speech = Speech(speaker, timeout, cancelled)
        every.append(speech)
        started.put(speech)
        while not cancelled.is_set() and not speech.over.wait(0.002):
            pass

    monkeypatch.setattr(SonosController, "_wait_until_stopped", staticmethod(wait))
    yield lambda: started.get(timeout=WAIT)
    for speech in every:
        speech.end()
    for thread in house.ctl._announcements:
        thread.join(WAIT)


def say(house, *names, **kwargs) -> Call:
    return Call(house.ctl.say, list(names), "hello", name="say", **kwargs)


def seeks(speaker) -> list:
    """Positions sought, in order."""
    found: list = []
    speaker.seek = found.append
    return found


# ---- the line ----------------------------------------------------------------


def test_the_line_keeps_arrival_order_and_does_not_starve_all():
    line = AnnouncementLine()
    first, everyone, later = line.join("K"), line.join(None), line.join("P")
    assert not line._blocked(first)
    assert line._blocked(everyone)
    assert line._blocked(later)  # it may not pass the earlier ["all"]
    line.wait_turn(first)
    line.leave(first)
    assert not line._blocked(everyone) and line._blocked(later)


def test_the_line_lets_disjoint_announcements_run_together():
    line = AnnouncementLine()
    kitchen, patio = line.join("K"), line.join("P")
    line.wait_turn(kitchen)
    line.wait_turn(patio)
    assert kitchen.running and patio.running


def test_a_turn_that_grew_onto_taken_speakers_waits_again():
    line = AnnouncementLine()
    patio, kitchen = line.join("P"), line.join("K")
    line.wait_turn(kitchen)
    line.wait_turn(patio)
    assert line.widen(kitchen, "KP") is False and not kitchen.running
    line.leave(patio)
    line.wait_turn(kitchen)
    assert line.widen(kitchen, "KP") is True


def test_the_ninth_announcement_fails_at_once():
    line = AnnouncementLine()
    tickets = [line.join("K") for _ in range(8)]
    with pytest.raises(LineFull):
        line.join("P")
    line.leave(tickets[0])
    line.join("P")


def test_overlapping_announcements_take_turns_and_others_do_not(house, speeches):
    first = say(house, "Kitchen")
    a = speeches()
    second = say(house, "Kitchen")
    other = say(house, "Patio")
    assert speeches().speaker is house.patio
    assert len(audio(house.kitchen)) == 1
    a.end()
    b = speeches()
    assert b.speaker is house.kitchen and first.result()["coordinator"] == "Kitchen"
    b.end()
    second.result()
    assert other.is_alive()


def test_a_bystander_counts_as_overlap(house, speeches):
    house.household.group(house.kitchen, [house.lounge])
    say(house, "Lounge")  # would stop Kitchen
    a = speeches()
    say(house, "Kitchen")
    assert audio(house.kitchen) == []
    a.end()
    assert speeches().speaker is house.kitchen


def test_say_returns_while_the_speech_goes_on(monkeypatch, house, speeches):
    monkeypatch.setattr(controller_mod, "SAY_WAIT_SECONDS", 0.0)
    assert house.ctl.say(["Kitchen"], "hello")["finished"] is False
    a = speeches()
    assert not a.cancelled.is_set()
    a.end()
    for thread in house.ctl._announcements:
        thread.join(WAIT)
    assert house.ctl._line._tickets == []


def test_the_end_of_speech_is_awaited_for_its_length_plus_ten(
    monkeypatch, house, speeches
):
    def synthesize(text, cache_dir, **kwargs):
        with wave.open(str(cache_dir / "long.wav"), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(100)
            wav.writeframes(bytes(2 * 100 * 90))
        return Path("long.wav")

    monkeypatch.setattr(controller_mod, "synthesize", synthesize)
    say(house, "Kitchen")
    assert speeches().timeout == 100.0


def test_a_failed_announcement_frees_the_line_and_returns_the_music(house, speeches):
    urls, _ = start_playlist(house)
    house.kitchen.play_uri_raise = RuntimeError("refused")
    original = house.kitchen.play_uri

    def refuse_speech(uri, title=None, force_radio=False):
        if uri != SPEECH:
            house.kitchen.play_uri_raise = None
        original(uri, title)

    house.kitchen.play_uri = refuse_speech
    with pytest.raises(RuntimeError):
        house.ctl.say(["Kitchen"], "hello")
    assert house.ctl._line._tickets == []
    assert audio(house.kitchen)[-1] == urls[0]


# ---- giving back -------------------------------------------------------------


def interrupted_playlist(house, speeches, **kwargs):
    urls, worker = start_playlist(house)
    at(house.kitchen, "0:01:10")
    call = say(house, "Kitchen", **kwargs)
    return urls, worker, call, speeches()


def test_a_playlist_song_continues_where_it_was(house, speeches):
    sought = seeks(house.kitchen)
    urls, worker, call, speech = interrupted_playlist(house, speeches)
    ticks(house.ctl)
    speech.end()
    assert "interrupted" not in call.result()
    assert audio(house.kitchen) == [urls[0], SPEECH, urls[0]]
    assert sought == ["0:01:10"]
    ticks(house.ctl)
    assert worker.is_alive()
    at(house.kitchen, "0:02:59")
    ticks(house.ctl)
    started = threading.Event()
    original = house.kitchen.play_uri
    house.kitchen.play_uri = lambda *a, **kw: (original(*a, **kw), started.set())
    transport(house.kitchen, "STOPPED")
    wait_for(started)
    assert audio(house.kitchen)[-1] == urls[1]


def test_a_failed_seek_plays_the_song_from_the_start(house, speeches):
    house.kitchen.seek_raise = RuntimeError("no ranges")
    urls, worker, call, speech = interrupted_playlist(house, speeches)
    speech.end()
    call.result()
    assert audio(house.kitchen)[-1] == urls[0]
    assert worker.is_alive()


def test_what_was_paused_stays_paused_and_resume_continues(house, speeches):
    sought = seeks(house.kitchen)
    urls, worker = start_playlist(house)
    at(house.kitchen, "0:01:10")
    house.ctl.pause("Kitchen")
    call = say(house, "Kitchen")
    speeches().end()
    call.result()
    ticks(house.ctl)  # still on the speech: not a takeover
    assert audio(house.kitchen) == [urls[0], SPEECH]
    assert house.ctl.activities.on(house.kitchen.uid).state == PAUSED
    house.ctl.resume("Kitchen")
    ticks(house.ctl)
    assert audio(house.kitchen)[-1] == urls[0]
    assert sought == ["0:01:10"] and worker.is_alive()


def regroup_away(house):
    house.ctl.group("Patio", ["Kitchen"])


NOTHING_RETURNS = {
    "stop": lambda h: h.ctl.stop("Kitchen"),
    "pause": lambda h: h.ctl.pause("Kitchen"),
    "newer music": lambda h: h.ctl.play_stream(["Kitchen"], EXTERNAL),
    "deleted playlist": lambda h: h.ctl.playlists.delete("pl"),
    "no longer coordinator": lambda h: h.household.group(h.patio, [h.kitchen]),
    "regrouped away": regroup_away,
    "taken over": lambda h: h.kitchen.play_uri("http://elsewhere.invalid/x.mp3"),
}


@pytest.mark.parametrize("what", NOTHING_RETURNS)
def test_nothing_comes_back_after(house, speeches, what):
    urls, worker, call, speech = interrupted_playlist(house, speeches)
    NOTHING_RETURNS[what](house)
    speech.end()
    call.result()
    worker.join(WAIT)
    assert not worker.is_alive()
    assert audio(house.kitchen).count(urls[0]) == 1


def test_a_grouping_call_ends_speech_and_the_coordinator_gets_its_music(
    house, speeches
):
    urls, worker, call, speech = interrupted_playlist(house, speeches)
    house.ctl.group("Kitchen", ["Lounge"])
    assert call.result()["interrupted"] is True
    assert audio(house.kitchen)[-1] == urls[0]
    assert worker.is_alive()


def test_a_stream_comes_back(house, speeches):
    house.ctl.play_stream(["Kitchen"], EXTERNAL)
    call = say(house, "Kitchen")
    speeches().end()
    call.result()
    assert audio(house.kitchen) == [EXTERNAL, SPEECH, EXTERNAL]


@pytest.mark.parametrize("paused", [False, True])
def test_a_queue_started_elsewhere_comes_back(house, speeches, paused):
    sought = seeks(house.kitchen)
    native_queue(house.kitchen)
    house.kitchen.play_mode = "SHUFFLE_NOREPEAT"
    if paused:
        transport(house.kitchen, "PAUSED_PLAYBACK")
    call = say(house, "Kitchen")
    speech = speeches()
    house.kitchen.play_mode = "NORMAL"
    speech.end()
    call.result()
    if paused:
        assert "play_from_queue" not in house.kitchen.call_log
        house.ctl.resume("Kitchen")
    assert house.kitchen.play_from_queue_last_index == 1
    assert house.kitchen.play_mode == "SHUFFLE_NOREPEAT"
    assert sought == ["0:00:30"]


def test_say_all_continues_every_coordinator_alone(house, speeches):
    for speaker in (house.kitchen, house.patio):
        native_queue(speaker)
    call = say(house, "all")
    speech = speeches()
    for speaker in (house.kitchen, house.patio):
        speaker._current_uri = None
    speech.end()
    call.result()
    for speaker in (house.kitchen, house.patio):
        assert "play_from_queue" in speaker.call_log
        assert house.household.members_of(speaker.uid) == [speaker.uid]
    assert "play_from_queue" not in house.lounge.call_log


@pytest.mark.parametrize("heard", [True, False])
def test_a_clip_and_its_queue_come_back(house, speeches, heard):
    """A clip still playing continues; one that had finished only hands its
    queue back."""
    native_queue(house.kitchen)
    house.ctl.play_url(["Kitchen"], EXTERNAL)
    at(house.kitchen, "0:00:10")
    if not heard:
        transport(house.kitchen, "STOPPED")
    call = say(house, "Kitchen")
    speeches().end()
    call.result()
    if heard:
        assert audio(house.kitchen) == [EXTERNAL, SPEECH, EXTERNAL]
        assert "play_from_queue" not in house.kitchen.call_log
        transport(house.kitchen, "STOPPED")
        for watcher in house.ctl._clip_watchers:
            watcher.join(WAIT)
    assert house.kitchen.play_from_queue_last_index == 1


def test_a_starter_caught_settling_leaves_the_start_to_the_announcement(
    house, speeches
):
    gate = Gate()
    house.ctl._sleep = lambda s: s >= 1.0 and not gate.entered.is_set() and gate()
    starter = Call(house.ctl.play_stream, ["Kitchen"], EXTERNAL, name="older")
    wait_for(gate.entered)
    call = say(house, "Kitchen")
    speeches().end()
    call.result()
    gate.release.set()
    result = starter.result()
    assert result["after_announcement"] is True and "replaced" not in result
    assert audio(house.kitchen) == [SPEECH, EXTERNAL]


# ---- volume, and speech that is cut short ------------------------------------


@pytest.mark.parametrize("changed", [False, True])
def test_volume_returns_where_music_does(house, speeches, changed):
    start_playlist(house, ["Kitchen", "Lounge"])
    house.kitchen.volume, house.lounge.volume = 11, 12
    call = say(house, "Kitchen", "Lounge", volume=60)
    speech = speeches()
    assert house.lounge.volume == 60
    if changed:
        house.lounge.volume = 33  # someone turned it down meanwhile
    speech.end()
    call.result()
    assert house.kitchen.volume == 11
    assert house.lounge.volume == (33 if changed else 12)


def test_a_speaker_with_nothing_to_give_back_keeps_the_volume(house, speeches):
    house.patio.volume = 11
    call = say(house, "Patio", volume=60)
    speeches().end()
    call.result()
    assert house.patio.volume == 60


def test_say_all_in_the_background_restores_volume(monkeypatch, house, speeches):
    monkeypatch.setattr(controller_mod, "SAY_WAIT_SECONDS", 0.0)
    native_queue(house.kitchen)
    house.kitchen.volume, house.patio.volume = 11, 12
    house.ctl.say(["all"], "hello", volume=60)
    speech = speeches()
    house.kitchen._current_uri = None
    speech.end()
    for thread in house.ctl._announcements:
        thread.join(WAIT)
    assert house.kitchen.volume == 11 and house.patio.volume == 60


def test_a_grouping_call_stops_the_speech(house, speeches):
    call = say(house, "Kitchen")
    speeches()
    house.ctl.group("Kitchen", ["Lounge"])
    call.result()
    assert house.kitchen._transport["current_transport_state"] == "STOPPED"


def test_a_failed_broadcast_is_undone_and_the_music_returns(house, speeches):
    urls, worker = start_playlist(house)
    house.kitchen.volume = 11
    original = house.kitchen.play_uri

    def refuse_speech(uri, title=None, force_radio=False):
        if uri == SPEECH:
            raise RuntimeError("refused")
        original(uri, title)

    house.kitchen.play_uri = refuse_speech
    with pytest.raises(RuntimeError, match="refused"):
        house.ctl.say(["all"], "hello", volume=60)
    for speaker in house.speakers:
        assert house.household.members_of(speaker.uid) == [speaker.uid]
    assert audio(house.kitchen)[-1] == urls[0]
    assert house.kitchen.volume == 11 and worker.is_alive()


# ---- one announcement after another ------------------------------------------


def waiting_in_line(house) -> threading.Event:
    """Set when the next announcement has joined the line."""
    joined = threading.Event()
    join = house.ctl._line.join

    def watched(speakers):
        ticket = join(speakers)
        joined.set()
        return ticket

    house.ctl._line.join = watched
    return joined


def two_in_line(house, speeches, gap=False, **second):
    """A playlist, a speech over it at volume 40, and another one waiting."""
    urls, worker = start_playlist(house)
    at(house.kitchen, "0:01:10")
    house.kitchen.volume = 11
    first = say(house, "Kitchen", volume=40)
    speech = speeches()
    joined = waiting_in_line(house)
    house.gap = between_turns(house)  # holds the second after its wait
    if not gap:
        house.gap.release.set()
    other = say(house, "Kitchen", **second)
    wait_for(joined)
    return urls, worker, (first, speech), other


@pytest.mark.parametrize("volume", [None, 60])
def test_music_stays_away_between_announcements_in_line(house, speeches, volume):
    sought = seeks(house.kitchen)
    urls, worker, (first, speech), other = two_in_line(house, speeches, volume=volume)
    speech.end()
    second = speeches()
    first.result()
    assert audio(house.kitchen) == [urls[0], SPEECH, SPEECH]
    second.end()
    other.result()
    assert audio(house.kitchen) == [urls[0], SPEECH, SPEECH, urls[0]]
    assert sought == ["0:01:10"] and house.kitchen.volume == 11
    ticks(house.ctl)
    assert worker.is_alive()


def between_turns(house) -> Gate:
    """Holds the next announcement after its wait, before it takes over."""
    gate = Gate()
    wait_turn = house.ctl._line.wait_turn

    def held(ticket):
        wait_turn(ticket)
        if not gate.entered.is_set():
            gate()

    house.ctl._line.wait_turn = held
    return gate


@pytest.mark.parametrize("what", ["stop", "pause", "newer music"])
def test_a_request_between_announcements_cancels_the_return(house, speeches, what):
    urls, worker, (first, speech), other = two_in_line(house, speeches, gap=True)
    gap = house.gap
    speech.end()
    wait_for(gap.entered)
    NOTHING_RETURNS[what](house)
    gap.release.set()
    speeches().end()
    other.result()
    worker.join(WAIT)
    assert not worker.is_alive()
    assert audio(house.kitchen).count(urls[0]) == 1


def test_a_skip_between_announcements_is_refused(house, speeches):
    urls, worker, (first, speech), other = two_in_line(house, speeches, gap=True)
    gap = house.gap
    speech.end()
    wait_for(gap.entered)
    with pytest.raises(AnnouncementPlaying):
        house.ctl.next_track("Kitchen")
    gap.release.set()
    speeches().end()
    other.result()


def test_music_returns_if_the_next_announcement_fails(monkeypatch, house, speeches):
    urls, worker, (first, speech), other = two_in_line(house, speeches)

    def refuse(*args, **kwargs):
        raise RuntimeError("no plan")

    monkeypatch.setattr(house.ctl, "_plan_targets", refuse)
    speech.end()
    with pytest.raises(RuntimeError, match="no plan"):
        other.result()
    assert audio(house.kitchen) == [urls[0], SPEECH, urls[0]]
    assert house.kitchen.volume == 11 and worker.is_alive()


def test_an_overlap_found_only_at_the_turn_still_waits(house, speeches):
    say(house, "Kitchen")
    first = speeches()
    gate = between_turns(house)
    widened = threading.Event()
    widen = house.ctl._line.widen

    def watched(ticket, speakers):
        taken = widen(ticket, speakers)
        if not taken:
            widened.set()
        return taken

    house.ctl._line.widen = watched
    say(house, "Patio")  # alone when it joins the line
    wait_for(gate.entered)
    house.household.group(house.kitchen, [house.patio])  # in the Sonos app
    gate.release.set()
    wait_for(widened)
    assert audio(house.patio) == []
    first.end()
    assert speeches().speaker is house.patio


# ---- requests that arrive while something starts -----------------------------


@pytest.mark.parametrize("call", ["stop", "pause"])
def test_stop_while_the_turn_is_starting_ends_the_speech_and_the_queue(
    monkeypatch, house, speeches, contention, call
):
    native_queue(house.kitchen)
    gate = Gate()
    plan = house.ctl._plan_targets

    def slow_plan(*args, **kwargs):
        gate()
        return plan(*args, **kwargs)

    monkeypatch.setattr(house.ctl, "_plan_targets", slow_plan)
    speech = say(house, "Kitchen")
    wait_for(gate.entered)
    halt = Call(getattr(house.ctl, call), "Kitchen", name="halt")
    wait_for(contention)
    gate.release.set()

    assert "replaced" not in halt.result()
    assert speech.result()["interrupted"] is True
    assert "play_from_queue" not in house.kitchen.call_log
    assert house.kitchen._transport["current_transport_state"] != "PLAYING"


def test_a_pause_beats_a_stream_waiting_to_be_restarted(house, speeches):
    for speaker in (house.kitchen, house.patio):
        house.ctl.play_stream([speaker.player_name], EXTERNAL)
    gate = Gate()
    original = house.kitchen.play_uri

    def play_uri(uri, title=None, force_radio=False):
        if uri == EXTERNAL:
            gate()
        original(uri, title)

    house.kitchen.play_uri = play_uri
    call = say(house, "all")
    speeches().end()
    wait_for(gate.entered)  # Kitchen is restarting, Patio waits its turn
    pause = Call(house.ctl.pause, "Patio", name="pause")
    gate.release.set()
    pause.result()
    call.result()
    assert audio(house.patio) == [EXTERNAL]
    house.ctl.resume("Patio")
    assert audio(house.patio) == [EXTERNAL, EXTERNAL]


def refuse_one_join(speaker):
    join = speaker.join

    def refusing(other):
        speaker.join = join
        raise SoCoException("UPnP Error 1001 received")

    speaker.join = refusing


@pytest.mark.parametrize(
    "call",
    [
        lambda h: h.ctl.say(["all"], "hello"),
        lambda h: h.ctl.partymode("Kitchen"),
        lambda h: h.ctl.play_url(["Kitchen", "Patio"], EXTERNAL),
        lambda h: h.ctl.group("Kitchen", ["Patio"]),
    ],
    ids=["say all", "partymode", "play_url", "group"],
)
def test_a_refused_join_is_tried_again(house, call):
    refuse_one_join(house.patio)
    grouped = []
    house.patio.on_command = lambda speaker, command: grouped.append(command)
    call(house)
    assert grouped.count("join") == 1  # the refused one never reached the fake


def test_a_pause_just_before_the_next_song_is_sent_holds_it(house):
    urls, worker = start_playlist(house)
    gate = Gate()
    wait_while_paused = house.ctl.playlists._wait_while_paused

    def then_hold(session):
        waited = wait_while_paused(session)
        if not gate.entered.is_set():
            gate()
        return waited

    house.ctl.playlists._wait_while_paused = then_hold
    at(house.kitchen, "0:02:59")
    ticks(house.ctl)
    transport(house.kitchen, "STOPPED")
    wait_for(gate.entered)
    house.ctl.pause("Kitchen")
    gate.release.set()
    ticks(house.ctl)
    assert audio(house.kitchen) == urls[:1] and worker.is_alive()


def test_a_coordinator_say_stops_as_a_bystander_starts_no_next_song(house, speeches):
    urls, worker = start_playlist(house, ["Kitchen", "Lounge"])
    at(house.kitchen, "0:02:59")
    call = say(house, "Lounge")
    speeches().end()
    call.result()
    worker.join(WAIT)
    assert not worker.is_alive()
    assert audio(house.kitchen) == urls[:1]


# ---- handing music on --------------------------------------------------------


def test_a_takeover_during_the_first_speech_is_not_overridden(house, speeches):
    urls, worker, (first, speech), other = two_in_line(house, speeches)
    radio = "http://radio.invalid/live.mp3"
    house.kitchen.play_uri(radio)  # someone in the Sonos app
    speech.end()
    speeches().end()
    other.result()
    worker.join(WAIT)
    assert not worker.is_alive()
    assert audio(house.kitchen) == [urls[0], SPEECH, radio, SPEECH]


def test_music_is_not_kept_for_a_call_another_speech_holds_back(house, speeches):
    urls, worker = start_playlist(house)
    patio_call = say(house, "Patio")
    patio = speeches()  # stays
    kitchen_call = say(house, "Kitchen")
    kitchen = speeches()
    joined = waiting_in_line(house)
    combined = say(house, "Kitchen", "Patio")
    wait_for(joined)
    restored = threading.Event()
    original = house.kitchen.play_uri
    house.kitchen.play_uri = lambda *a, **kw: (original(*a, **kw), restored.set())
    kitchen.end()
    wait_for(restored)
    assert audio(house.kitchen)[-1] == urls[0]
    patio.end()
    speeches().end()  # the combined call's turn
    for call in (patio_call, kitchen_call, combined):
        call.result()


def test_an_heir_must_cover_the_speaker():
    line = AnnouncementLine()
    kitchen, patio = line.join("K"), line.join("P")
    line.wait_turn(kitchen)
    assert line.heir(kitchen, "K") is None
    both = line.join("KP")
    assert line.heir(kitchen, "K") is None  # behind `patio`, which waits too
    line.leave(patio)
    assert line.heir(kitchen, "K") is both


def test_a_running_later_ticket_blocks_an_earlier_one():
    line = AnnouncementLine()
    earlier, later = line.join("P"), line.join("K")
    line.wait_turn(later)
    assert line.widen(earlier, "K") is False


def test_a_paused_activity_stops_its_starter():
    registry = ActivityRegistry()
    seq = registry.next_seq()
    activity = registry.start("stream", "K", ["K"], seq)
    request = controller_mod._Request(registry, seq, {"K"}, activity=activity)
    request.check()
    registry.pause(["K"], registry.next_seq())  # no claim: only the state says so
    with pytest.raises(controller_mod._Replaced):
        request.check()


def test_speakers_are_joined_only_once_each_reports_itself_alone(house):
    house.household.group(house.kitchen, [house.patio])
    events: list = []
    pending: list = []
    unjoin = house.patio.unjoin

    def slow_unjoin():
        house.patio.unjoin = unjoin
        pending.extend([None, None, unjoin])  # still grouped for a few reads

    def sleep(seconds):
        if pending:
            done = pending.pop(0)
            if done:
                done()
                events.append("alone")

    house.patio.unjoin = slow_unjoin
    house.ctl._sleep = sleep
    house.patio.on_command = lambda speaker, command: events.append(command)
    house.ctl.partymode("Kitchen")
    assert events.index("alone") < events.index("join")
