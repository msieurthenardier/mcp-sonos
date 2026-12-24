"""A speaker that cannot be reached: its music is held as recovering and
continues when it answers.

`Net` is the clock and the wait between tries, so no test waits for a real
retry. While `Net.freeze()` holds the recovering thread between two tries, a
test can act on a speaker that answers again before recovery has seen it.
"""

from __future__ import annotations

import threading
import time

import pytest
import requests
from soco.exceptions import SoCoException

from mcp_sonos import controller as controller_mod
from mcp_sonos import playlists as playlists_mod
from mcp_sonos._activity import HELD
from mcp_sonos._reach import SpeakerUnreachable
from mcp_sonos.playlists import PlaybackError

from tests.test_concurrency import (  # noqa: F401 - fixtures
    EXTERNAL,
    WAIT,
    ctl,
    house,
    voice_playlist,
)
from tests.test_precedence import (  # noqa: F401
    REAL_WAIT,
    at,
    audio,
    native_queue,
    start_playlist,
    ticks,
    transport,
)


def until(condition, what="the condition") -> None:
    deadline = time.monotonic() + WAIT
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.001)


class Net:
    def __init__(self, ctl):
        self.ctl = ctl
        self.now = 1000.0
        self.delays: list = []
        self.locked_waits = 0
        self.waiting = threading.Event()
        self._go = threading.Event()
        self._go.set()
        ctl.playlists._clock = lambda: self.now
        ctl.playlists._retry_wait = self.wait

    def wait(self, ended: threading.Event, seconds: float) -> None:
        self.locked_waits += self.ctl._control.held()
        self.delays.append(seconds)
        self.waiting.set()
        while not self._go.wait(0.001) and not ended.is_set():
            pass
        ended.wait(0.001)

    def freeze(self) -> None:
        """Returns once the recovering thread is held between two tries."""
        self._go.clear()
        self.waiting.clear()
        assert self.waiting.wait(WAIT), "nothing is being recovered"

    def thaw(self) -> None:
        self._go.set()


@pytest.fixture
def net(house):
    audio_host = house.ctl.audio  # speech URLs on the audio host, as deployed
    audio_host.url_for = lambda name: f"http://{house.ctl._host_ip}:{audio_host.port}/{name}"
    net = Net(house.ctl)
    yield net
    net.thaw()
    assert net.locked_waits == 0
    assert house.unlocked() == []


def music(ctl, speaker):
    return ctl.activities.on(speaker.uid)


def playing_on(house, net, position="0:01:00"):
    """A worker playlist on Kitchen, its first song read at `position`."""
    urls, worker = start_playlist(house)
    at(house.kitchen, position)
    ticks(house.ctl)
    return urls, worker


def drop(house, net, state="STOPPED"):
    """Kitchen goes off the network; `state` is what it is in when it returns,
    at position 0, as a speaker that ran out of buffer reports."""
    kitchen = house.kitchen
    kitchen.dropped = True
    until(lambda: music(house.ctl, kitchen).recovering, "recovery")
    net.freeze()
    if state:
        transport(kitchen, state)
        at(kitchen, "0:00:00")


def back(house, net):
    """The speaker answers again and recovery sees it."""
    house.kitchen.dropped = False
    net.thaw()
    activity = music(house.ctl, house.kitchen)
    until(lambda: not activity.recovering, "the end of recovery")


# ---------------------------------------------------------------------------
# The playlist worker
# ---------------------------------------------------------------------------


def test_stopped_speaker_plays_on_from_the_last_position(house, net):
    urls, _ = playing_on(house, net)
    drop(house, net)
    assert house.ctl.playlists.status("Kitchen")["recovering"] is True
    back(house, net)

    until(lambda: audio(house.kitchen) == [urls[0], urls[0]])
    assert house.kitchen.seek_last == "0:01:00"


def test_tries_come_after_1_2_then_every_5_seconds(house, net):
    playing_on(house, net)
    house.kitchen.dropped = True
    until(lambda: len(net.delays) >= 5, "five tries")
    assert net.delays[:5] == [1, 2, 5, 5, 5]


@pytest.mark.parametrize(
    "state, shown",
    [("PLAYING", False), ("PAUSED_PLAYBACK", True), ("TRANSITIONING", False)],
)
def test_song_still_there_is_followed(house, net, state, shown):
    urls, _ = playing_on(house, net)
    drop(house, net, state)
    if state == "TRANSITIONING":  # read again for up to 15 s, then playing
        house.kitchen.dropped = False
        tries = len(net.delays)
        net.thaw()
        until(lambda: len(net.delays) > tries + 2)
        assert music(house.ctl, house.kitchen).recovering
        net.now += 16
    back(house, net)
    ticks(house.ctl)

    assert audio(house.kitchen) == urls[:1]
    assert house.ctl.playlists.status("Kitchen").get("paused", False) is shown


def test_paused_music_is_kept_at_its_position_until_resumed(house, net):
    urls, _ = playing_on(house, net)
    house.ctl.pause("Kitchen")
    ticks(house.ctl)
    drop(house, net)  # it dropped out, and lost its place
    net.now += 3600
    back(house, net)
    ticks(house.ctl, 10)
    assert audio(house.kitchen) == urls[:1]

    house.ctl.resume("Kitchen")
    until(lambda: audio(house.kitchen) == [urls[0], urls[0]])
    assert house.kitchen.seek_last == "0:01:00"


@pytest.mark.parametrize(
    "position, duration, following",
    [("0:02:56", "0:03:00", 1), ("0:02:50", "0:03:00", 0), ("0:02:59", "0:00:00", 0)],
)
def test_moves_on_only_if_the_song_was_almost_over(
    house, net, position, duration, following
):
    urls, _ = start_playlist(house)
    at(house.kitchen, position, duration)
    ticks(house.ctl)
    drop(house, net)
    back(house, net)

    until(lambda: audio(house.kitchen)[1:] == [urls[following]])


@pytest.mark.parametrize("call", [None, "next_track", "previous_track"])
def test_command_that_never_arrived_is_sent_on_return(house, net, call):
    """The speaker is still on the song before: it gets the next one."""
    kitchen, lists = house.kitchen, house.ctl.playlists
    urls, _ = playing_on(house, net, "0:02:59")
    if call == "previous_track":
        lists.next_track("Kitchen")
        until(lambda: audio(kitchen)[-1:] == [urls[1]])
        ticks(house.ctl)
    before = len(audio(kitchen))
    expected = urls[0] if call == "previous_track" else urls[1]
    if call is None:  # the song ends, and the start of the next is lost
        lost, act = "play_uri", lambda: transport(kitchen, "STOPPED")
    else:  # the skip's stop is lost
        lost, act = "stop", lambda: getattr(lists, call)("Kitchen")

    def go_off_the_network(speaker, command):
        if command == lost:
            speaker.on_command = house._record
            speaker.dropped = True

    net._go.clear()
    kitchen.on_command = go_off_the_network
    act()
    until(lambda: net.waiting.is_set() and music(house.ctl, kitchen).recovering)
    back(house, net)

    until(lambda: len(audio(kitchen)) > before)
    ticks(house.ctl)
    assert audio(kitchen)[before:] == [expected]


def test_first_song_that_never_arrived_is_not_skipped(house, net):
    urls = voice_playlist(house.ctl)
    house.kitchen.play_uri_raise = requests.ConnectionError("gone")
    house.ctl.playlist_play(["Kitchen"], "pl")

    until(lambda: audio(house.kitchen) == urls[:1])


def test_timed_out_command_that_worked_is_not_sent_twice(house, net):
    urls = voice_playlist(house.ctl)
    house.kitchen.lose_answer.add("play_uri")
    house.ctl.playlist_play(["Kitchen"], "pl")
    until(lambda: house.kitchen.play_uri_log)
    activity = music(house.ctl, house.kitchen)
    until(lambda: not activity.recovering)
    ticks(house.ctl)

    assert audio(house.kitchen) == urls[:1]


@pytest.mark.parametrize("what", ["something else", "a follower"])
def test_speaker_on_something_else_ends_the_session(house, net, what):
    urls, worker = playing_on(house, net)
    drop(house, net, state=None)
    if what == "a follower":
        house.household.group(house.lounge, [house.kitchen])
    else:
        house.kitchen._track = {**house.kitchen._track, "uri": EXTERNAL}
    house.kitchen.dropped = False
    net.thaw()

    worker.join(WAIT)
    assert not worker.is_alive() and audio(house.kitchen) == urls[:1]


def test_our_speech_is_waited_out_then_the_song_plays_on(house, net):
    urls, _ = playing_on(house, net)
    drop(house, net, state=None)
    kitchen = house.kitchen
    kitchen._track = {
        **kitchen._track,
        "uri": f"http://{house.ctl._host_ip}:{house.ctl.audio.port}/say.wav",
    }
    kitchen.dropped = False
    tries = len(net.delays)
    net.thaw()
    until(lambda: len(net.delays) > tries + 2)
    assert audio(kitchen) == urls[:1]

    transport(kitchen, "STOPPED")
    until(lambda: audio(kitchen) == [urls[0], urls[0]])


def test_gap_without_a_failed_read_is_recovered_too(house, net):
    urls, _ = playing_on(house, net)
    net._go.clear()
    net.now += 6  # the process slept, and the song stopped meanwhile
    transport(house.kitchen, "STOPPED")

    until(lambda: audio(house.kitchen) == [urls[0], urls[0]])


@pytest.mark.parametrize(
    "stops, position, followed",
    [(1, "0:01:30", [0]), (2, "0:01:30", [0]), (1, "0:02:58", [1])],
)
def test_speaker_running_dry_after_it_returned(house, net, stops, position, followed):
    """One STOPPED soon after a gap is played on; a second ends the playlist;
    a natural end moves on."""
    kitchen = house.kitchen
    urls, worker = playing_on(house, net)
    drop(house, net, "PLAYING")
    back(house, net)
    at(kitchen, position)
    ticks(house.ctl)

    transport(kitchen, "STOPPED")
    until(lambda: len(audio(kitchen)) == 2)
    assert audio(kitchen)[1:] == [urls[i] for i in followed]
    if stops == 2:
        ticks(house.ctl)
        transport(kitchen, "STOPPED")
        worker.join(WAIT)
        assert not worker.is_alive() and len(audio(kitchen)) == 2


@pytest.mark.parametrize(
    "paused, elapsed, ends",
    [
        (False, 299, False),
        (False, 301, True),
        (False, -10, True),
        (True, 3600, False),
        (True, 24 * 3600 + 1, True),
    ],
)
def test_how_long_an_unreachable_speaker_is_waited_for(
    house, net, paused, elapsed, ends, caplog
):
    _, worker = playing_on(house, net)
    if paused:
        house.ctl.pause("Kitchen")
    house.kitchen.dropped = True
    until(lambda: music(house.ctl, house.kitchen).recovering)
    net.now += elapsed
    if ends:
        worker.join(WAIT)
        assert not worker.is_alive() and "too long" in caplog.text
    else:
        tries = len(net.delays)
        until(lambda: len(net.delays) > tries + 3)
        assert worker.is_alive()


def test_music_resumed_from_outside_is_followed_as_playing(house, net):
    urls, _ = playing_on(house, net)
    house.ctl.pause("Kitchen")
    ticks(house.ctl)
    drop(house, net, "PLAYING")
    at(house.kitchen, "0:01:10")
    back(house, net)

    assert "paused" not in house.ctl.playlists.status("Kitchen")
    assert audio(house.kitchen) == urls[:1]


def test_next_song_pending_under_a_pause_waits_for_resume(house, net):
    kitchen = house.kitchen
    urls, _ = playing_on(house, net, "0:02:59")

    def go_off_the_network(speaker, command):
        if command == "play_uri":
            speaker.on_command = house._record
            speaker.dropped = True

    net._go.clear()
    kitchen.on_command = go_off_the_network
    transport(kitchen, "STOPPED")  # the first song ended
    until(lambda: net.waiting.is_set() and music(house.ctl, kitchen).recovering)
    with pytest.raises(SpeakerUnreachable):
        house.ctl.pause("Kitchen")
    back(house, net)
    ticks(house.ctl, 8)
    assert audio(kitchen) == urls[:1]

    house.ctl.resume("Kitchen")
    until(lambda: audio(kitchen) == urls[:2])


def test_a_skip_closes_the_run_dry_window(house, net):
    kitchen = house.kitchen
    urls, worker = playing_on(house, net)
    drop(house, net, "PLAYING")
    back(house, net)
    house.ctl.playlists.next_track("Kitchen")
    until(lambda: audio(kitchen) == urls[:2])
    at(kitchen, "0:01:00")
    ticks(house.ctl)

    transport(kitchen, "STOPPED")  # no gap before this one

    worker.join(WAIT)
    assert not worker.is_alive() and audio(kitchen) == urls[:2]


def test_removed_song_gives_way_to_the_next(house, net):
    urls, _ = playing_on(house, net)
    drop(house, net)
    house.ctl.playlists.remove("pl", 0)
    back(house, net)

    until(lambda: audio(house.kitchen) == urls[:2])


# ---------------------------------------------------------------------------
# Calls during recovery, before and after the speaker answers
# ---------------------------------------------------------------------------

ANSWERS = pytest.mark.parametrize("answers", [False, True], ids=["before", "after"])


@ANSWERS
def test_stop_ends_recovering_music(house, net, answers):
    urls, worker = playing_on(house, net)
    drop(house, net, "PLAYING")
    house.kitchen.dropped = not answers
    if answers:
        assert house.ctl.stop("Kitchen")["state"] == "STOPPED"
    else:
        with pytest.raises(SpeakerUnreachable, match="'Kitchen' cannot be reached"):
            house.ctl.stop("Kitchen")
    # The recovering worker is still held between tries: ending it wakes it.
    worker.join(WAIT)
    assert not worker.is_alive() and audio(house.kitchen) == urls[:1]


@ANSWERS
def test_pause_of_recovering_music(house, net, answers):
    kitchen = house.kitchen
    urls, _ = playing_on(house, net)
    drop(house, net, "PLAYING")  # it played on by itself
    kitchen.dropped = not answers
    if answers:
        house.ctl.pause("Kitchen")
    else:
        with pytest.raises(SpeakerUnreachable):
            house.ctl.pause("Kitchen")
    back(house, net)
    ticks(house.ctl, 8)

    assert kitchen._transport["current_transport_state"] == "PAUSED_PLAYBACK"
    assert house.ctl.playlists.status("Kitchen")["paused"] is True
    assert audio(kitchen) == urls[:1]


def test_unsent_pause_is_not_undone_by_a_speaker_that_still_reads_playing(house, net):
    urls, _ = playing_on(house, net)
    kitchen = house.kitchen

    def fail_pause(speaker, command):
        if command == "pause":
            speaker.on_command = house._record
            raise requests.ConnectionError("gone")

    kitchen.on_command = fail_pause
    with pytest.raises(SpeakerUnreachable):
        house.ctl.pause("Kitchen")
    until(lambda: kitchen._transport["current_transport_state"] == "PAUSED_PLAYBACK")
    ticks(house.ctl)
    assert house.ctl.playlists.status("Kitchen")["paused"] is True


def test_refused_pause_is_undone(house, net):
    playing_on(house, net)

    def refuse(speaker, command):
        if command == "pause":
            raise RuntimeError("UPnP Error 701")

    house.kitchen.on_command = refuse
    with pytest.raises(playlists_mod.PlaybackError):
        house.ctl.pause("Kitchen")
    ticks(house.ctl)
    assert "paused" not in house.ctl.playlists.status("Kitchen")


@ANSWERS
def test_resume_withdraws_an_unsent_pause_and_sends_nothing(house, net, answers):
    kitchen = house.kitchen
    playing_on(house, net)
    drop(house, net, "PLAYING")
    with pytest.raises(SpeakerUnreachable):
        house.ctl.pause("Kitchen")
    kitchen.dropped = not answers
    sent = len(house.log)

    assert house.ctl.resume("Kitchen")["recovering"] is True
    assert len(house.log) == sent
    back(house, net)
    ticks(house.ctl)
    assert [c for _, _, c in house.log[sent:]] == []
    assert kitchen._transport["current_transport_state"] == "PLAYING"


@ANSWERS
@pytest.mark.parametrize("call", ["next_track", "previous_track"])
def test_skip_of_recovering_music(house, net, call, answers):
    kitchen, lists = house.kitchen, house.ctl.playlists
    urls, _ = playing_on(house, net)
    lists.next_track("Kitchen")
    until(lambda: audio(kitchen)[-1:] == [urls[1]])
    ticks(house.ctl)
    drop(house, net)
    kitchen.dropped = not answers
    if not answers:
        with pytest.raises(SpeakerUnreachable):
            getattr(lists, call)("Kitchen")
        assert lists.status("Kitchen")["current_index"] == 1
        back(house, net)
        until(lambda: audio(kitchen)[2:] == [urls[1]])
        return
    getattr(lists, call)("Kitchen")
    assert audio(kitchen) == urls[:2]  # not while the hold is there
    back(house, net)
    until(lambda: audio(kitchen)[2:] == [urls[2 if call == "next_track" else 0]])


@ANSWERS
def test_new_music_replaces_recovering_music(house, net, answers):
    _, worker = playing_on(house, net)
    old = music(house.ctl, house.kitchen)
    drop(house, net)
    if answers:
        house.kitchen.dropped = False
        house.ctl.play_stream(["Kitchen"], EXTERNAL)
        worker.join(WAIT)
        assert old.ended and not worker.is_alive()
    else:  # it fails, and the music still comes back
        with pytest.raises(SpeakerUnreachable):
            house.ctl.play_stream(["Kitchen"], EXTERNAL)
        assert music(house.ctl, house.kitchen) is old and old.recovering


@ANSWERS
def test_deleting_the_playlist_ends_it(house, net, answers):
    _, worker = playing_on(house, net)
    drop(house, net)
    house.kitchen.dropped = not answers
    house.ctl.playlists.delete("pl")

    worker.join(WAIT)
    assert not worker.is_alive()


@ANSWERS
def test_speech_neither_ends_nor_takes_over_recovering_music(house, net, answers):
    kitchen = house.kitchen
    urls, _ = playing_on(house, net)
    drop(house, net)
    activity = music(house.ctl, kitchen)
    kitchen.dropped = not answers
    if answers:
        house.ctl.say(["Kitchen"], "hello")
        transport(kitchen, "STOPPED")
    else:
        with pytest.raises(SpeakerUnreachable):
            house.ctl.say(["Kitchen"], "hello")
    assert activity.recovering and music(house.ctl, kitchen) is activity
    back(house, net)

    until(lambda: audio(kitchen)[-1] == urls[0] and len(audio(kitchen)) > 1)
    assert kitchen.seek_last == "0:01:00"


@ANSWERS
def test_grouping_leaves_recovering_music_alone(house, net, answers):
    urls, _ = playing_on(house, net)
    drop(house, net)
    activity = music(house.ctl, house.kitchen)
    house.kitchen.dropped = not answers
    house.ctl.group("Lounge", ["Patio"])
    if answers:
        house.ctl.group("Kitchen", ["Lounge"])
    assert activity.recovering and activity.state == HELD
    back(house, net)

    until(lambda: audio(house.kitchen) == [urls[0], urls[0]])


def test_status_answers_for_a_speaker_discovery_no_longer_finds(house, net):
    playing_on(house, net)
    drop(house, net)
    house.speakers.remove(house.kitchen)
    house.ctl._invalidate_speakers()

    status = house.ctl.playlists.status("Kitchen")
    assert status["recovering"] is True and status["speaker"] == "Kitchen"


@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.now_playing("Kitchen"),
        lambda c: c.set_volume("Kitchen", 10),
        lambda c: c.pause(name="Kitchen"),
        lambda c: c.playlists.status("Kitchen"),
    ],
)
def test_tool_call_to_an_unreachable_speaker_says_so(house, net, call):
    house.ctl.list_speakers()
    house.kitchen.dropped = True
    with pytest.raises(SpeakerUnreachable, match="'Kitchen' cannot be reached"):
        call(house.ctl)


# ---------------------------------------------------------------------------
# Announcements
# ---------------------------------------------------------------------------


def speak_and_drop(house, monkeypatch, meanwhile=None):
    """`say` on Kitchen, which drops off the network during the speech."""

    def wait(speaker, timeout=None, cancelled=None):
        house.kitchen.dropped = True
        if meanwhile:
            meanwhile()

    monkeypatch.setattr(type(house.ctl), "_wait_until_stopped", staticmethod(wait))
    result = house.ctl.say(["Kitchen"], "hello", volume=70)
    monkeypatch.setattr(
        type(house.ctl), "_wait_until_stopped", staticmethod(lambda *a, **kw: None)
    )
    return result


def start_music(house, kind):
    kitchen = house.kitchen
    if kind == "playlist":
        start_playlist(house)
    elif kind == "queue":
        native_queue(kitchen)
        return  # tracked only once speech comes
    elif kind == "stream":
        house.ctl.play_stream(["Kitchen"], EXTERNAL)
    else:
        house.ctl.play_url(["Kitchen"], EXTERNAL)
    at(kitchen, "0:01:00")
    if kind == "playlist":
        ticks(house.ctl)


def came_back(kitchen, kind):
    if kind == "queue":
        return kitchen.call_log.count("play_from_queue") == 1
    return len(kitchen.play_uri_log) >= 3 and "say.wav" not in audio(kitchen)[-1]


@pytest.mark.parametrize("kind", ["playlist", "queue", "stream", "clip"])
def test_music_that_cannot_be_given_back_recovers(house, net, monkeypatch, kind):
    kitchen = house.kitchen
    start_music(house, kind)
    speak_and_drop(house, monkeypatch)
    activity = music(house.ctl, kitchen)
    assert activity.recovering
    net.freeze()
    with pytest.raises(SpeakerUnreachable):  # not left waiting in line
        house.ctl.say(["Kitchen"], "again")

    transport(kitchen, "STOPPED")
    back(house, net)
    until(lambda: came_back(kitchen, kind), "the music")
    assert kitchen.volume == 40
    if kind in ("playlist", "clip"):
        assert kitchen.seek_last == "0:01:00"


def test_volume_someone_changed_is_left(house, net, monkeypatch):
    start_music(house, "playlist")
    speak_and_drop(house, monkeypatch)
    net.freeze()
    house.kitchen._volume = 15
    transport(house.kitchen, "STOPPED")
    back(house, net)

    assert house.kitchen.volume == 15


@pytest.mark.parametrize("kind", ["playlist", "stream"])
def test_music_that_cannot_be_noted_fails_the_speech_and_recovers(house, net, kind):
    start_music(house, kind)
    house.kitchen.dropped = True
    with pytest.raises(SpeakerUnreachable):
        house.ctl.say(["Kitchen"], "hello")

    assert music(house.ctl, house.kitchen).recovering


def test_failed_read_during_speech_does_not_end_the_wait(house, net):
    kitchen = house.kitchen
    kitchen.dropped = True
    waiting = threading.Thread(
        target=REAL_WAIT, args=(kitchen, 30, threading.Event()), daemon=True
    )
    waiting.start()
    waiting.join(1.0)
    assert waiting.is_alive()

    kitchen.dropped = False  # STOPPED
    waiting.join(WAIT)
    assert not waiting.is_alive()


@pytest.mark.parametrize("call", ["pause", "stop"])
@pytest.mark.parametrize("kind", ["playlist", "stream"])
def test_pause_or_stop_during_a_failing_give_back_wins(
    house, net, monkeypatch, call, kind
):
    kitchen = house.kitchen
    start_music(house, kind)
    halts = []

    def halt():
        try:
            getattr(house.ctl, call)("Kitchen")
        except SpeakerUnreachable as e:
            halts.append(e)

    speak_and_drop(house, monkeypatch, meanwhile=halt)
    assert halts
    sent = len(audio(kitchen))
    kitchen.dropped = False

    activity = music(house.ctl, kitchen)
    if activity:
        until(lambda: not activity.recovering)
    assert len(audio(kitchen)) == sent


def clip_over_a_queue(house):
    """A clip playing over a native queue, which it owes a return to."""
    native_queue(house.kitchen)
    house.ctl.play_url(["Kitchen"], EXTERNAL)


def test_queue_return_that_cannot_be_sent_is_sent_on_return(house, net):
    kitchen = house.kitchen
    clip_over_a_queue(house)

    def go_off_the_network(speaker, command):
        if command == "play_from_queue":
            speaker.on_command = house._record
            speaker.dropped = True

    net._go.clear()
    kitchen.on_command = go_off_the_network
    transport(kitchen, "STOPPED")  # the clip is over
    until(lambda: net.waiting.is_set(), "recovery")
    assert "play_from_queue" not in kitchen.call_log
    kitchen.dropped = False
    net.thaw()

    until(lambda: "play_from_queue" in kitchen.call_log)
    until(lambda: music(house.ctl, kitchen) is None)


@pytest.mark.parametrize("resumed", [False, True], ids=["paused", "resumed"])
def test_unsent_pause_of_a_stream(house, net, resumed):
    kitchen = house.kitchen
    house.ctl.play_stream(["Kitchen"], EXTERNAL)
    kitchen.dropped = True
    with pytest.raises(SpeakerUnreachable):
        house.ctl.pause("Kitchen")
    net.freeze()
    activity = music(house.ctl, kitchen)
    if resumed:
        house.ctl.resume("Kitchen")
    kitchen.dropped = False
    net.thaw()
    until(lambda: not activity.recovering)

    state = kitchen._transport["current_transport_state"]
    assert state == ("PLAYING" if resumed else "PAUSED_PLAYBACK")
    assert len(audio(kitchen)) == 1


@pytest.mark.parametrize("elapsed, ends", [(301, True), (-10, True), (299, False)])
def test_a_stream_is_given_up_after_5_minutes(house, net, elapsed, ends):
    house.ctl.play_stream(["Kitchen"], EXTERNAL)
    house.kitchen.dropped = True
    with pytest.raises(SpeakerUnreachable):
        house.ctl.say(["Kitchen"], "hello")
    activity = music(house.ctl, house.kitchen)
    net.freeze()
    net.now += elapsed
    net.thaw()

    if ends:
        until(lambda: activity.ended)
    else:
        tries = len(net.delays)
        until(lambda: len(net.delays) > tries + 2)
        assert activity.recovering


def test_volume_of_a_follower_out_of_reach_is_kept_for_the_next_speech(
    house, net, monkeypatch
):
    ctl = house.ctl
    house.household.group(house.kitchen, [house.lounge])
    start_playlist(house, ("Kitchen", "Lounge"))

    def wait(speaker, timeout=None, cancelled=None):
        house.lounge.dropped = True

    monkeypatch.setattr(type(ctl), "_wait_until_stopped", staticmethod(wait))
    ctl.say(["Kitchen", "Lounge"], "hello", volume=70)
    house.lounge.dropped = False
    assert house.lounge.volume == 70
    monkeypatch.setattr(
        type(ctl), "_wait_until_stopped", staticmethod(lambda *a, **kw: None)
    )

    ctl.say(["Kitchen", "Lounge"], "again", volume=60)

    assert house.lounge.volume == 40


def test_group_names_every_speaker_asked_for(house, net):
    house.ctl.list_speakers()
    house.lounge.dropped = True
    with pytest.raises(SpeakerUnreachable, match="one of the speakers 'Kitchen', 'Lounge'"):
        house.ctl.group("Kitchen", ["Lounge"])


# ---------------------------------------------------------------------------
# A `resume` that could not be carried out yet
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["playlist", "queue", "stream", "clip"])
@pytest.mark.parametrize("then", ["nothing", "pause"])
def test_resume_while_unreachable_is_carried_out(house, net, kind, then):
    kitchen = house.kitchen
    start_music(house, kind)
    if kind == "queue":  # tracked once something holds it
        house.ctl.say(["Kitchen"], "hello")
    house.ctl.pause("Kitchen")
    ticks(house.ctl) if kind == "playlist" else None
    if kind == "playlist":
        drop(house, net, state=None)
    else:
        kitchen.dropped = True
        with pytest.raises(SpeakerUnreachable):
            house.ctl.say(["Kitchen"], "x")
        net.freeze()
    assert house.ctl.resume("Kitchen")["recovering"] is True
    if then == "pause":
        with pytest.raises(SpeakerUnreachable):
            house.ctl.pause("Kitchen")
    sent = len(house.log)

    back(house, net)

    def playing():
        return kitchen._transport["current_transport_state"] == "PLAYING"

    if then == "nothing":
        until(playing, "the music")
        assert music(house.ctl, kitchen).state == "playing"
    else:
        ticks(house.ctl) if kind == "playlist" else None
        assert not playing() and len(house.log) == sent
        assert music(house.ctl, kitchen).state == "paused"


def test_resume_survives_a_play_that_does_not_get_through(house, net):
    kitchen = house.kitchen
    playing_on(house, net)
    house.ctl.pause("Kitchen")
    ticks(house.ctl)
    drop(house, net, state=None)
    house.ctl.resume("Kitchen")
    failed = []

    def fail_once(speaker, command):
        house._record(speaker, command)
        if command == "play" and not failed:
            failed.append(1)
            raise requests.ConnectionError("gone again")

    kitchen.on_command = fail_once
    back(house, net)

    assert failed and kitchen._transport["current_transport_state"] == "PLAYING"
    assert music(house.ctl, kitchen).state == "playing"


def test_resume_between_songs_whose_send_fails(house, net):
    kitchen = house.kitchen
    urls, _ = playing_on(house, net)
    house.ctl.pause("Kitchen")
    ticks(house.ctl)
    transport(kitchen, "STOPPED")  # lost its place: the song is sent again

    def fail_once(speaker, command):
        house._record(speaker, command)
        if command == "play_uri":
            speaker.on_command = house._record
            transport(speaker, "PAUSED_PLAYBACK")
            raise requests.ConnectionError("gone")

    kitchen.on_command = fail_once
    house.ctl.resume("Kitchen")

    until(lambda: kitchen._transport["current_transport_state"] == "PLAYING")
    until(lambda: not music(house.ctl, kitchen).recovering)
    assert music(house.ctl, kitchen).state == "playing"


# ---------------------------------------------------------------------------
# A command that arrived, its answer lost
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["queue", "stream", "clip"])
def test_music_already_given_back_is_not_sent_again(house, net, kind):
    kitchen = house.kitchen
    start_music(house, kind)
    command = "play_from_queue" if kind == "queue" else "play_uri"
    real = getattr(kitchen, command)
    calls, spoke = [], []

    def lose_the_answer(*args, **kwargs):
        real(*args, **kwargs)
        if kind != "queue" and args[0] != EXTERNAL:
            spoke.append(1)
            return
        if kind == "queue":
            kitchen._current_uri = None
            kitchen._track = {**kitchen._track, "uri": "http://x/q.mp3"}
        elif not spoke:
            return
        calls.append(args)
        if len(calls) == 1:
            raise requests.ReadTimeout("answer lost")

    setattr(kitchen, command, lose_the_answer)
    house.ctl.say(["Kitchen"], "hello")

    until(lambda: not music(house.ctl, kitchen).recovering)
    assert len(calls) == 1
    assert music(house.ctl, kitchen).state == "playing"


# ---------------------------------------------------------------------------
# The noted position belongs to one song
# ---------------------------------------------------------------------------


def noted(house, net):
    """Paused, dropped and back stopped: the position is noted."""
    urls, _ = playing_on(house, net)
    house.ctl.pause("Kitchen")
    ticks(house.ctl)
    drop(house, net)
    back(house, net)
    ticks(house.ctl)
    return urls


def test_position_noted_for_a_song_resumed_outside_is_not_used_later(house, net):
    kitchen = house.kitchen
    urls = noted(house, net)
    transport(kitchen, "PLAYING")  # in the Sonos app
    at(kitchen, "0:02:59")
    ticks(house.ctl)
    kitchen.seek_last = None

    transport(kitchen, "STOPPED")
    until(lambda: audio(kitchen)[-1] == urls[1])
    ticks(house.ctl)

    assert kitchen.seek_last is None


@pytest.mark.parametrize(
    "position, sought", [("0:02:00", None), ("0:00:02", "0:01:00")]
)
def test_following_a_playing_song_never_seeks_back(house, net, position, sought):
    kitchen = house.kitchen
    playing_on(house, net)
    session = house.ctl.playlists._sessions[kitchen.uid]
    drop(house, net, state="PLAYING")
    session.resume = (session.current_item, "0:01:00")  # a seek not yet made
    at(kitchen, position)
    kitchen.seek_last = None

    back(house, net)

    assert kitchen.seek_last == sought


# ---------------------------------------------------------------------------
# Lookups, volumes, a refused pause
# ---------------------------------------------------------------------------


def test_recovery_never_discovers_under_the_control_lock(house, net, monkeypatch):
    ctl = house.ctl
    playing_on(house, net)
    ctl.activities.set_members(
        music(ctl, house.kitchen), {house.kitchen.uid, house.lounge.uid}
    )
    held = []

    def discover(*args, **kwargs):
        held.append(ctl._control.held())
        return list(house.speakers)

    monkeypatch.setattr(controller_mod.sp, "discover_speakers", discover)
    drop(house, net)
    house.lounge._volume = 70
    ctl.playlists.volumes.note(
        house.lounge.uid, name="Lounge", original=40, announced=70,
        speech="x", speaker=None, loaded=True,
    )
    ctl._speakers_ts = 0.0  # the list has expired

    back(house, net)

    assert held and not any(held)
    assert house.lounge.volume == 40


def test_startup_volume_restore_yields_to_a_new_announcement(house, net):
    lists, kitchen = house.ctl.playlists, house.kitchen
    entry = dict(name="Kitchen", original=40, announced=70, speech="x", speaker=None)
    lists.volumes.note(kitchen.uid, loaded=True, **entry)
    kitchen._volume = 70

    def a_say_in_between(uid):
        lists.volumes.note(uid, **{**entry, "speaker": kitchen})
        return kitchen

    lists._find_speaker = a_say_in_between
    lists._restore_noted()

    assert kitchen.volume == 70


@pytest.mark.parametrize("resumed", [False, True], ids=["playing", "resume pending"])
def test_refused_pause_of_held_music_is_undone(house, net, resumed):
    kitchen = house.kitchen
    playing_on(house, net)
    if resumed:
        house.ctl.pause("Kitchen")
        ticks(house.ctl)
    drop(house, net, state="PLAYING")
    activity = music(house.ctl, kitchen)
    if resumed:
        house.ctl.resume("Kitchen")
    kitchen.dropped = False

    def refuse(speaker, command):
        house._record(speaker, command)
        if command == "pause":
            raise SoCoException("701")

    kitchen.on_command = refuse

    with pytest.raises(PlaybackError):
        house.ctl.pause("Kitchen")

    assert activity.recovering and not activity.paused_underneath
    assert activity.unsent_resume is resumed


@pytest.mark.parametrize("kind", ["queue", "clip", "queue return"])
def test_position_is_restored_when_only_the_answer_was_lost(house, net, kind):
    kitchen = house.kitchen
    kitchen._play_mode = "SHUFFLE_NOREPEAT"  # noted with the queue
    if kind == "queue return":
        clip_over_a_queue(house)
    else:
        start_music(house, kind)
    command = "play_uri" if kind == "clip" else "play_from_queue"
    real = getattr(kitchen, command)
    lost = []

    def lose_the_answer(*args, **kwargs):
        real(*args, **kwargs)
        if (kind == "clip" and args[0] != EXTERNAL) or lost:
            return
        lost.append(1)
        at(kitchen, "0:00:00")  # the seek and play mode never followed
        kitchen._play_mode = "NORMAL"
        if command == "play_from_queue":
            kitchen._current_uri = None
            kitchen._track = {
                **kitchen._track,
                "uri": "http://x/q.mp3",
                "playlist_position": "2",
            }
        kitchen.seek_last = None
        raise requests.ReadTimeout("answer lost")

    setattr(kitchen, command, lose_the_answer)
    if kind == "queue return":
        transport(kitchen, "STOPPED")  # the clip is over
        until(lambda: music(house.ctl, kitchen) is None)
    else:
        house.ctl.say(["Kitchen"], "hello")
        until(lambda: not music(house.ctl, kitchen).recovering)
        until(lambda: kitchen.seek_last is not None, "the seek")

    assert kitchen.seek_last == ("0:01:00" if kind == "clip" else "0:00:30")
    if kind != "clip":
        assert kitchen._play_mode == "SHUFFLE_NOREPEAT"
    assert len(lost) == 1


def resume_while_unreachable(house, net, kind, resume=True):
    """Paused, out of reach, then `resume`: recovery has not tried yet."""
    kitchen = house.kitchen
    start_music(house, kind)
    if kind == "queue":
        house.ctl.say(["Kitchen"], "hello")  # tracked, position noted
    house.ctl.pause("Kitchen")
    kitchen.dropped = True
    with pytest.raises(SpeakerUnreachable):
        house.ctl.say(["Kitchen"], "x")
    net.freeze()
    if resume:
        house.ctl.resume("Kitchen")


@pytest.mark.parametrize("kind", ["queue", "clip"])
def test_pause_after_a_pending_resume_keeps_the_speakers_place(house, net, kind):
    kitchen = house.kitchen
    resume_while_unreachable(house, net, kind)
    with pytest.raises(SpeakerUnreachable):
        house.ctl.pause("Kitchen")
    back(house, net)
    until(lambda: kitchen._transport["current_transport_state"] == "PAUSED_PLAYBACK")
    sent = len(house.log)

    house.ctl.resume("Kitchen")

    assert [c for _, _, c in house.log[sent:]] == ["play"]


def speech_over(house, kitchen):
    """The speaker is left on a speech file, stopped."""
    uri = f"http://{house.ctl._host_ip}:{house.ctl.audio.port}/say.wav"
    kitchen._track = {**kitchen._track, "uri": uri}
    kitchen._current_uri = uri
    transport(kitchen, "STOPPED")


@pytest.mark.parametrize("kind", ["queue", "stream", "clip"])
@pytest.mark.parametrize("when", ["before recovery", "after recovery"])
# "after recovery": nothing is pending, and `resume` comes once it is back.
def test_resume_on_unnoted_speech_loads_the_music_again(house, net, kind, when):
    kitchen = house.kitchen
    resume_while_unreachable(house, net, kind, resume=when == "before recovery")
    kitchen.dropped = False
    house.ctl.say(["Kitchen"], "news")  # the music is held unread
    speech_over(house, kitchen)
    sent = len(house.log)
    back(house, net)
    if when == "after recovery":
        house.ctl.resume("Kitchen")

    command = "play_from_queue" if kind == "queue" else "play_uri"
    until(lambda: command in [c for _, _, c in house.log[sent:]], "the reload")
    assert "play" not in [c for _, _, c in house.log[sent:]]


# ---------------------------------------------------------------------------
# A song that ends between the two reads of a poll
# ---------------------------------------------------------------------------


class EndsBetweenReads:
    """Once armed, the song ends just after the next read of the transport or
    the track: the speaker stops and its position is back at 0."""

    def __init__(self, speaker):
        self.speaker, self.armed = speaker, False
        for name in ("get_current_transport_info", "get_current_track_info"):
            setattr(speaker, name, self._then_end(getattr(speaker, name)))

    def _then_end(self, read):
        def inner():
            answer = read()
            if self.armed:
                self.armed = False
                transport(self.speaker, "STOPPED")
                at(self.speaker, "0:00:00")
            return answer

        return inner


@pytest.mark.parametrize("window", [False, True], ids=["outside", "inside window"])
def test_song_ending_between_the_reads_moves_on(house, net, window):
    kitchen, lists = house.kitchen, house.ctl.playlists
    urls, _ = playing_on(house, net, "0:02:59")
    if window:  # just after a gap, a STOPPED song is played on once
        drop(house, net, state="PLAYING")
        at(kitchen, "0:02:59")
        back(house, net)
        ticks(house.ctl)
    ends = EndsBetweenReads(kitchen)

    class Arm:  # the worker sets this at the top of a poll, before both reads
        real = lists._iteration_event
        done = False

        def set(self):
            if not self.done:
                self.done = ends.armed = True
            self.real.set()

        def __getattr__(self, name):
            return getattr(self.real, name)

    lists._iteration_event = Arm()

    until(lambda: audio(kitchen)[-1] != urls[0] or not lists._sessions)

    assert audio(kitchen) == urls[:2]


def test_song_ending_as_speech_notes_its_position_moves_on(house, net, monkeypatch):
    kitchen, ctl = house.kitchen, house.ctl
    urls, _ = playing_on(house, net, "0:02:59")
    ends = EndsBetweenReads(kitchen)
    note = ctl._note_position

    def ending(activity):
        ends.armed = True
        return note(activity)

    monkeypatch.setattr(ctl, "_note_position", ending)

    def speech_ends(speaker, timeout=None, cancelled=None):
        transport(speaker, "STOPPED")

    monkeypatch.setattr(type(ctl), "_wait_until_stopped", staticmethod(speech_ends))

    ctl.say(["Kitchen"], "hello")

    until(lambda: urls[1] in audio(kitchen), "the next song")
    assert audio(kitchen).count(urls[0]) == 1


# ---------------------------------------------------------------------------
# The first song of a playlist, lost before it arrived
# ---------------------------------------------------------------------------


def replace_playlist(house, net, meanwhile=None):
    """`pl` is playing; `other` replaces it, and its first `play_uri` is lost
    in a drop. Returns `other`'s first URL."""
    kitchen = house.kitchen
    playing_on(house, net)
    (url, _) = voice_playlist(house.ctl, "other")
    # The old one as a library song: not to be taken for speech.
    old = f"http://{house.ctl._host_ip}:{house.ctl.audio.port}/m/old.mp3"
    kitchen._track = {**kitchen._track, "uri": old}
    kitchen._current_uri = old

    def drop_the_send(speaker, command):
        house._record(speaker, command)
        if command == "play_uri":
            speaker.on_command = house._record
            speaker.dropped = True

    net._go.clear()
    kitchen.on_command = drop_the_send
    assert house.ctl.playlist_play(["Kitchen"], "other")["started"] is True
    until(net.waiting.is_set, "recovery")
    if meanwhile:
        meanwhile(kitchen)
    kitchen.dropped = False
    net.thaw()
    return url


@pytest.mark.parametrize("state", ["PLAYING", "PAUSED_PLAYBACK", "STOPPED"])
def test_lost_first_song_is_sent_to_a_speaker_still_on_its_old_one(house, net, state):
    url = replace_playlist(house, net, lambda k: transport(k, state))

    until(lambda: audio(house.kitchen)[-1] == url)
    assert house.ctl.playlists.status("Kitchen")["playlist"] == "other"


def test_lost_first_song_after_a_takeover_is_not_sent(house, net, caplog):
    def take_over(kitchen):
        kitchen._track = {**kitchen._track, "uri": EXTERNAL}
        kitchen._current_uri = EXTERNAL

    url = replace_playlist(house, net, take_over)

    until(lambda: not house.ctl.playlists._sessions, "the session to end")
    assert url not in audio(house.kitchen)
    assert "on something else" in caplog.text


@pytest.mark.parametrize("lasting", [False, True], ids=["one read", "into the send"])
def test_drop_while_playlist_play_notes_the_speaker(house, net, lasting):
    """Unnoted, it is judged as before: a stopped speaker is sent the song."""
    kitchen = house.kitchen
    playing_on(house, net)
    (url, _) = voice_playlist(house.ctl, "other")
    read = kitchen.get_current_track_info
    failed = []

    def fail_the_note():
        if threading.current_thread() is threading.main_thread() and not failed:
            failed.append(1)
            kitchen.dropped = lasting
            raise requests.ConnectionError("gone")
        return read()

    net._go.clear()
    kitchen.get_current_track_info = fail_the_note
    house.ctl.playlist_play(["Kitchen"], "other")
    if lasting:
        until(net.waiting.is_set, "recovery")
        transport(kitchen, "STOPPED")
        kitchen.dropped = False
    net.thaw()

    assert failed
    until(lambda: audio(kitchen)[-1] == url)


# ---------------------------------------------------------------------------
# Recovery changes nothing on playback it did not send
# ---------------------------------------------------------------------------


def app_plays_the_queue(kitchen):
    """Someone goes back to their own queue, shuffle off."""
    kitchen._current_uri = None
    kitchen._track = {
        **kitchen._track,
        "uri": "http://x/q.mp3",
        "playlist_position": "2",
    }
    at(kitchen, "0:00:05")
    transport(kitchen, "PLAYING")
    kitchen._play_mode = "NORMAL"


@pytest.mark.parametrize("step", ["clip replay", "clip resume", "queue resume"])
def test_playback_started_in_the_app_is_left_as_it_is(house, net, monkeypatch, step):
    kitchen = house.kitchen
    kitchen._play_mode = "SHUFFLE_NOREPEAT"  # noted with the queue
    if step == "queue resume":
        resume_while_unreachable(house, net, "queue")
    else:
        clip_over_a_queue(house)
        if step == "clip replay":
            net._go.clear()
            speak_and_drop(house, monkeypatch)
        else:
            house.ctl.pause("Kitchen")
            kitchen.dropped = True
            with pytest.raises(SpeakerUnreachable):
                house.ctl.say(["Kitchen"], "x")
            net.freeze()
            house.ctl.resume("Kitchen")
    activity = music(house.ctl, kitchen)
    kitchen.dropped = False
    app_plays_the_queue(kitchen)
    sent = len(house.log)
    kitchen.seek_last = None

    net.thaw()
    until(lambda: activity.ended or not activity.recovering)
    for thread in threading.enumerate():  # anything it still has to send
        if thread.name == "recover":
            thread.join(WAIT)

    assert [c for _, _, c in house.log[sent:]] == []
    assert (kitchen._play_mode, kitchen.seek_last) == ("NORMAL", None)


@pytest.mark.parametrize("ends", [False, True], ids=["still playing", "just ended"])
def test_stale_track_in_a_poll_is_not_trusted(house, net, ends):
    """The first read is of the song before; the speaker has ours."""
    kitchen, lists = house.kitchen, house.ctl.playlists
    playing_on(house, net)
    session = lists._sessions[kitchen.uid]
    real = kitchen.get_current_track_info
    at(kitchen, "0:00:01")
    ticks(house.ctl)
    reads, second = [], threading.Event()

    def stale_then_ours():
        if threading.current_thread() is not session.thread or second.is_set():
            return real()
        reads.append(1)
        if len(reads) == 1:
            return {**real(), "uri": EXTERNAL, "position": "0:02:59"}
        second.set()
        if ends:  # between the state and this read
            transport(kitchen, "STOPPED")
            at(kitchen, "0:00:00")
        answer = real()
        kitchen.dropped = True  # nothing later can correct what was taken
        return answer

    net._go.clear()
    kitchen.get_current_track_info = stale_then_ours
    until(net.waiting.is_set, "recovery")

    assert session.seen == (1, 180)
    assert lists._sessions[kitchen.uid] is session


# ---------------------------------------------------------------------------
# A song that ends by itself during a short gap (a stalled request)
# ---------------------------------------------------------------------------


def stall(house, net, seconds):
    """One request to Kitchen hangs for `seconds`; the song stops meanwhile."""
    drop(house, net)
    net.now += seconds


def test_a_song_ending_during_a_stall_after_recovery_is_not_replayed(house, net):
    urls, _ = playing_on(house, net)
    drop(house, net, "PLAYING")
    back(house, net)  # inside the run-dry window from here
    at(house.kitchen, "0:02:53")
    ticks(house.ctl)

    stall(house, net, 10)
    house.kitchen.dropped = False
    net.thaw()

    until(lambda: audio(house.kitchen) == urls[:2])


def test_a_song_ending_during_a_stall_moves_on_outside_the_window(house, net):
    urls, _ = playing_on(house, net, "0:02:53")

    stall(house, net, 10)
    house.kitchen.dropped = False
    net.thaw()

    until(lambda: audio(house.kitchen) == urls[:2])


@pytest.mark.parametrize(
    "position, gap", [("0:02:40", 21), ("0:01:00", 10)], ids=["long", "mid-song"]
)
def test_other_gaps_still_continue_from_the_position(house, net, position, gap):
    urls, _ = playing_on(house, net, position)

    stall(house, net, gap)
    back(house, net)

    until(lambda: audio(house.kitchen) == [urls[0], urls[0]])
    assert house.kitchen.seek_last == position


@pytest.mark.parametrize("window", [False, True], ids=["outside", "inside"])
@pytest.mark.parametrize("position, ended", [("0:02:52", True), ("0:01:00", False)])
def test_stopped_read_by_the_poll_after_a_short_wait(
    house, net, window, position, ended
):
    """No failed request: the reading is just late, within a healthy gap."""
    kitchen = house.kitchen
    urls, worker = playing_on(house, net)
    if window:
        drop(house, net, "PLAYING")
        back(house, net)
    at(kitchen, position)
    ticks(house.ctl)

    net.now += 4  # under GAP_SECONDS
    transport(kitchen, "STOPPED")
    at(kitchen, "0:00:00")

    if ended:
        until(lambda: audio(kitchen) == urls[:2])
    elif window:  # the buffer ran out: played on, once
        until(lambda: audio(kitchen) == [urls[0], urls[0]])
    else:  # stopped by someone
        worker.join(WAIT)
        assert not worker.is_alive() and audio(kitchen) == urls[:1]
