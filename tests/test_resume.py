"""Playback saved in `playing.json` and resumed by the next controller.

`restart()` is a crash: it copies the state folder as it is, silences the old
controller, and builds a new one on the copy. The speakers are the same fakes.
"""

from __future__ import annotations

import json
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import requests
from soco.exceptions import SoCoException

from mcp_sonos import _store
from mcp_sonos import controller as controller_mod
from mcp_sonos import playlists as playlists_mod
from mcp_sonos._activity import ActivityRegistry
from mcp_sonos.audio_host import _pick_port
from mcp_sonos._reach import NoSpeakersFound, SpeakerUnreachable
from mcp_sonos._resume import Placeholder
from mcp_sonos.controller import SonosController

from tests.test_concurrency import (  # noqa: F401 - fixtures
    EXTERNAL,
    WAIT,
    ctl,
    house,
    voice_playlist,
)
from tests.test_precedence import at, audio, start_playlist, ticks, transport


@pytest.fixture(autouse=True)
def state(monkeypatch, tmp_path):
    # These tests write often, and late in a full run a flush takes seconds.
    monkeypatch.setattr(_store.os, "fsync", lambda fd: None)
    folder = tmp_path / "state"
    monkeypatch.setenv("MCP_STATE_DIR", str(folder))
    return folder


def until(condition, what="the condition") -> None:
    deadline = time.monotonic() + WAIT
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.002)


class Home:
    """The fake household and the controller now running on it."""

    def __init__(self, house, monkeypatch, tmp_path):
        self.house, self.monkeypatch, self.tmp_path = house, monkeypatch, tmp_path
        self.kitchen, self.lounge = house.kitchen, house.lounge
        self.ctl = house.ctl
        self.made: list = []
        self.folder = tmp_path / "state"
        self.offset = 0.0  # added to the new controller's clock
        self.delays: list = []
        self.found = True
        # Speech URLs on the audio host, as deployed, from the next
        # controller's first load on.
        url_for = lambda audio_host, name: (
            f"http://{house.ctl._host_ip}:{audio_host.port}/{name}"
        )
        monkeypatch.setattr(controller_mod.AudioHost, "url_for", url_for)
        monkeypatch.setattr(controller_mod.sp, "discover_speakers", self.discover)

    def discover(self, *a, **kw):
        if not self.found:
            raise NoSpeakersFound("nobody there")
        return list(self.house.speakers)

    def saved(self) -> dict:
        self.ctl.playlists.wait_saved()
        return json.loads((self.folder / "playing.json").read_text())

    def records(self) -> list:
        return self.saved()["records"]

    def crash(self) -> Path:
        """The state folder as it is now; the running controller goes silent."""
        self.ctl.playlists.wait_saved()
        copy = self.tmp_path / f"state{len(self.made) + 1}"
        shutil.copytree(self.folder, copy, ignore=shutil.ignore_patterns("*.tmp"))
        old = self.ctl
        for session in list(old.playlists._sessions.values()):
            session.stop_event.set()
            old.activities.end(session.activity)
            if session.thread:
                session.thread.join(WAIT)
                assert not session.thread.is_alive()
        old.store.close()
        for speaker in self.house.speakers:
            speaker.lock_held = None
        self.folder = copy
        return copy

    def edit(self, change) -> None:
        path = self.folder / "playing.json"
        data = json.loads(path.read_text())
        change(data)
        path.write_text(json.dumps(data))

    def build(self) -> SonosController:
        """A new controller on the folder; nothing is started."""
        self.monkeypatch.setenv("MCP_STATE_DIR", str(self.folder))
        new = SonosController(cache_dir=self.tmp_path, audio_port=self.ctl.audio.port)
        new._sleep = lambda *_: None
        new.playlists._clock = lambda: time.monotonic() + self.offset
        new.playlists._retry_wait = self.wait
        for speaker in self.house.speakers:
            speaker.lock_held = new._control.held
        self.made.append(new)
        self.ctl = new
        return new

    def wait(self, ended, seconds):
        assert not self.ctl._control.held()
        self.delays.append(seconds)
        ended.wait(0.002)

    def restart(self, change=None) -> SonosController:
        """`change` is made with the old service gone: it gets the saved data."""
        self.crash()
        if change:
            self.edit(change)
        new = self.build()
        self.sent = len(self.house.log)
        new.resume_playback()
        return new

    def commands(self) -> list:
        """(speaker, command) sent since the restart."""
        return [(s, c) for _, s, c in self.house.log[self.sent :]]

    def session(self):
        return self.ctl.playlists._sessions.get(self.kitchen.uid)

    def followed(self) -> None:
        until(lambda: not self.session().activity.recovering, "recovery")
        ticks(self.ctl)

    def ended(self) -> None:
        until(lambda: self.session() is None, "the session to end")

    def close(self):
        for made in self.made:
            for activity in made.activities.live():
                made.activities.end(activity)
            for session in list(made.playlists._sessions.values()):
                session.stop_event.set()
                if session.thread:
                    session.thread.join(WAIT)
            made.store.close()
        assert self.house.unlocked() == []


@pytest.fixture
def home(house, monkeypatch, tmp_path):
    home = Home(house, monkeypatch, tmp_path)
    yield home
    home.close()


def playing(home, members=("Kitchen",), position="0:01:00", count=3):
    """A worker playlist whose first song was read at `position` and saved."""
    urls, _ = start_playlist(home.house, members, count)
    at(home.kitchen, position)
    ticks(home.ctl)
    home.ctl.playlists._sessions[home.kitchen.uid].saved = 0
    ticks(home.ctl)
    return urls


def record(home) -> dict:
    (only,) = home.records()
    return only


def aged(seconds):
    def change(data):
        data["records"][0]["alive_at"] = time.time() - seconds

    return change


# ---------------------------------------------------------------------------
# The record
# ---------------------------------------------------------------------------


def test_record_of_a_playing_playlist(home):
    urls = playing(home, ("Kitchen", "Lounge"))
    ids = [item.id for item in home.ctl.playlists.get("pl").items]

    saved = record(home)

    assert saved["uid"] == home.kitchen.uid and saved["name"] == "Kitchen"
    assert dict(saved["members"]) == {
        home.kitchen.uid: "Kitchen", home.lounge.uid: "Lounge",
    }
    assert (saved["playlist"], saved["order"], saved["current"]) == ("pl", ids, ids[0])
    assert saved["sent"]["speech"] == urls[0].rsplit("/", 1)[1]
    assert (saved["position"], saved["duration"]) == (60, 180)
    assert abs(saved["alive_at"] - time.time()) < 5
    assert saved["paused"] is saved["unsent_pause"] is False


def finish(home):
    for _ in range(3):
        sent = len(audio(home.kitchen))
        at(home.kitchen, "0:02:59")
        ticks(home.ctl)
        transport(home.kitchen, "STOPPED")
        until(lambda: len(audio(home.kitchen)) > sent or home.session() is None)


ENDINGS = {
    "stop": lambda h: h.ctl.stop("Kitchen"),
    "playlist_stop": lambda h: h.ctl.playlists.stop("Kitchen"),
    "play_url": lambda h: h.ctl.play_url(["Kitchen"], EXTERNAL),
    "play_stream": lambda h: h.ctl.play_stream(["Kitchen"], EXTERNAL),
    "native queue": lambda h: (
        h.ctl.playlists.replace("web", [{"url": EXTERNAL}]),
        h.ctl.playlist_play(["Kitchen"], "web"),
    ),
    "bystander of music": lambda h: h.ctl.play_url(["Lounge"], EXTERNAL),
    "bystander of say": lambda h: h.ctl.say(["Lounge"], "hello"),
    "regroup": lambda h: h.ctl.group("Patio", ["Kitchen"]),
    "finished": finish,
    "deleted": lambda h: h.ctl.playlists.delete("pl"),
    "stopped outside": lambda h: transport(h.kitchen, "STOPPED"),
}


@pytest.mark.parametrize("ending", ENDINGS)
def test_music_that_ended_has_no_record(home, ending):
    playing(home, ("Kitchen", "Lounge") if ending.startswith("bystander") else ("Kitchen",))
    assert home.records()

    ENDINGS[ending](home)

    until(lambda: not home.records(), "the record to go")


def test_paused_is_saved_as_paused(home):
    playing(home)
    assert "saved" not in home.ctl.pause("Kitchen")
    assert record(home)["paused"] is True


def test_every_registry_change_is_reported():
    registry, changes = ActivityRegistry(), []
    registry.on_change = lambda: changes.append(1)
    steps = [
        lambda: registry.start("worker", "a", ["a"], 1),
        lambda: registry.hold(music, "g"),
        lambda: registry.recover(music),
        lambda: registry.resume_held(music),
        lambda: registry.release(music, "g"),
        lambda: registry.recovered(music),
        lambda: registry.pause(["a"], 5),
        lambda: registry.unpause(music),
        lambda: registry.set_members(music, ["b"]),
        lambda: registry.move(music, "b", [], None),
        lambda: registry.cancel(["b"], 9),
    ]
    music = None
    for i, step in enumerate(steps):
        before = len(changes)
        result = step()
        music = music or result
        assert len(changes) > before, f"step {i}"


def test_position_is_saved_without_rewriting_the_playlists(home):
    playing(home)
    playlists = (home.folder / "playlists.json").stat().st_mtime_ns
    session = home.session() or home.ctl.playlists._sessions[home.kitchen.uid]

    at(home.kitchen, "0:01:30")
    ticks(home.ctl)
    assert record(home)["position"] == 60  # not yet 5 s
    session.saved -= 5
    ticks(home.ctl)

    assert record(home)["position"] == 90
    assert (home.folder / "playlists.json").stat().st_mtime_ns == playlists


def test_only_our_own_song_moves_the_record_on(home):
    playing(home)
    session = home.ctl.playlists._sessions[home.kitchen.uid]
    transport(home.kitchen, "TRANSITIONING")
    home.kitchen._track = {**home.kitchen._track, "uri": EXTERNAL, "position": "0:00:07"}
    ticks(home.ctl)
    alive = session.alive_at
    ticks(home.ctl)

    assert session.alive_at == alive and session.seen == (60, 180)


@pytest.mark.parametrize("unreachable", [False, True])
def test_crash_right_after_stop_brings_nothing_back(home, unreachable):
    playing(home)
    home.kitchen.dropped = unreachable
    if unreachable:
        with pytest.raises(SpeakerUnreachable):
            home.ctl.stop("Kitchen")
    else:
        home.ctl.stop("Kitchen")
    copy = home.tmp_path / "at-return"
    shutil.copytree(home.folder, copy)

    assert json.loads((copy / "playing.json").read_text())["records"] == []


def test_a_write_that_fails_is_said(home, monkeypatch):
    playing(home)

    def broken(*args):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("mcp_sonos._store._replace", broken)

    result = home.ctl.pause("Kitchen")

    assert result["saved"] is False and "No space" in result["save_error"]


def test_a_song_is_named_in_the_record_before_it_is_sent(home):
    urls = playing(home, position="0:02:59")
    ids = [item.id for item in home.ctl.playlists.get("pl").items]
    named = []

    def look(speaker, command):
        if command == "play_uri":
            data = json.loads((home.folder / "playing.json").read_text())
            named.append(data["records"][0]["current"])

    home.kitchen.on_command = look
    transport(home.kitchen, "STOPPED")
    until(lambda: audio(home.kitchen) == urls[:2])

    assert named == [ids[1]]


# ---------------------------------------------------------------------------
# Starting again: the DD-4 table
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("transport_state", ["PLAYING", "TRANSITIONING"])
def test_song_still_playing_is_followed(home, transport_state):
    playing(home)
    if transport_state == "TRANSITIONING":
        home.crash()
        transport(home.kitchen, transport_state)
        new = home.build()
        home.sent = len(home.house.log)
        new.resume_playback()
        until(lambda: len(home.delays) > 2)
        home.offset += 16
    else:
        home.restart()
    home.followed()

    assert home.commands() == []
    assert "paused" not in home.ctl.playlists.status("Kitchen")


def test_song_paused_on_the_speaker_is_followed_as_paused(home):
    playing(home)
    home.restart(lambda data: transport(home.kitchen, "PAUSED_PLAYBACK"))
    home.followed()

    assert home.commands() == []
    assert home.ctl.playlists.status("Kitchen")["paused"] is True


@pytest.mark.parametrize("on", ["our song", "our speech"])
def test_stopped_speaker_plays_on_from_the_saved_position(home, on):
    urls = playing(home)

    def change(data):
        transport(home.kitchen, "STOPPED")
        at(home.kitchen, "0:00:00")
        if on == "our speech":
            uri = urls[0].rsplit("/", 1)[0] + "/said.wav"
            home.kitchen._track = {**home.kitchen._track, "uri": uri}

    home.restart(change)

    until(lambda: audio(home.kitchen) == [urls[0], urls[0]])
    assert home.kitchen.seek_last == "0:01:00"


def test_our_speech_is_waited_out(home):
    urls = playing(home)
    uri = urls[0].rsplit("/", 1)[0] + "/said.wav"

    def change(data):
        home.kitchen._track = {**home.kitchen._track, "uri": uri}

    home.restart(change)
    until(lambda: len(home.delays) > 2)
    assert home.commands() == []
    transport(home.kitchen, "STOPPED")

    until(lambda: audio(home.kitchen) == [urls[0], urls[0]])


def pending_next(data):
    """The record of a crash between choosing the second song and sending it."""
    only = data["records"][0]
    only["current"], only["position"] = only["order"][1], None


def test_song_before_the_pending_one_gets_the_next(home):
    urls = playing(home)
    home.restart(pending_next)

    until(lambda: audio(home.kitchen) == urls[:2])


def test_pending_song_under_a_pause_waits(home):
    urls = playing(home)
    home.ctl.pause("Kitchen")

    home.restart(pending_next)
    until(lambda: not home.session().activity.recovering)
    ticks(home.ctl, 8)
    assert home.commands() == []
    home.ctl.resume("Kitchen")

    until(lambda: audio(home.kitchen) == urls[:2])


@pytest.mark.parametrize("unsent", [True, False])
def test_paused_record_and_a_playing_speaker(home, unsent):
    playing(home)
    home.ctl.pause("Kitchen")

    def change(data):
        transport(home.kitchen, "PLAYING")
        data["records"][0]["unsent_pause"] = unsent

    home.restart(change)
    home.followed()

    assert home.commands() == ([("Kitchen", "pause")] if unsent else [])
    assert home.ctl.playlists.status("Kitchen").get("paused", False) is unsent


def test_paused_record_stays_at_its_position_until_resumed(home):
    urls = playing(home)
    home.ctl.pause("Kitchen")

    def change(data):  # with the old service gone
        aged(3600)(data)
        transport(home.kitchen, "STOPPED")
        at(home.kitchen, "0:00:00")

    home.restart(change)
    home.followed()
    assert home.commands() == []
    home.ctl.resume("Kitchen")

    until(lambda: audio(home.kitchen) == [urls[0], urls[0]])
    assert home.kitchen.seek_last == "0:01:00"


@pytest.mark.parametrize("what", ["something else", "a follower", "nothing sent"])
def test_speaker_on_something_else_is_left_alone(home, what):
    playing(home)

    def change(data):
        if what == "a follower":
            home.house.household.group(home.house.patio, [home.kitchen])
            return
        home.kitchen._track = {**home.kitchen._track, "uri": EXTERNAL}
        if what == "nothing sent":
            data["records"][0]["sent"] = None
            transport(home.kitchen, "PAUSED_PLAYBACK")

    home.restart(change)

    home.ended()
    assert home.commands() == [] and home.records() == []


def test_first_song_never_sent_goes_to_a_stopped_speaker(home):
    urls = playing(home)

    def change(data):
        transport(home.kitchen, "STOPPED")
        home.kitchen._track = {**home.kitchen._track, "uri": ""}
        data["records"][0].update(sent=None, position=None)

    home.restart(change)

    until(lambda: audio(home.kitchen) == [urls[0], urls[0]])


@pytest.mark.parametrize(
    "age, paused, resumed",
    [
        (299, False, True),
        (301, False, False),
        (-60, False, False),
        (23 * 3600, True, True),
        (25 * 3600, True, False),
    ],
)
def test_how_old_a_record_may_be(home, age, paused, resumed):
    playing(home)
    if paused:
        home.ctl.pause("Kitchen")

    new = home.restart(aged(age))

    if resumed:
        home.followed()
    else:
        assert new.playlists._sessions == {} and new.store.intact


def test_outage_is_measured_to_the_moment_the_speaker_answers(home):
    playing(home)
    home.kitchen.dropped = True
    home.restart(aged(297))
    until(lambda: len(home.delays) > 1)

    home.offset += 5
    home.kitchen.dropped = False

    home.ended()
    assert home.commands() == []


def test_order_index_and_later_additions_carry_on(home):
    urls = voice_playlist(home.ctl, count=5)
    home.ctl.playlist_play(["Kitchen"], "pl", shuffle=True, start_index=2)
    until(lambda: audio(home.kitchen))
    ticks(home.ctl)
    by_id = {item.id: item.url for item in home.ctl.playlists.get("pl").items}
    order = [by_id[i] for i in record(home)["order"]]
    assert order[0] == urls[2] == audio(home.kitchen)[0]
    home.ctl.playlists.remove("pl", urls.index(order[1]))
    extra = voice_playlist(home.ctl, "more", 1)[0]
    home.ctl.playlists.add("pl", extra)
    home.ctl.playlists.wait_saved()

    home.restart()
    home.followed()
    assert home.commands() == []

    expected = [*order[2:], extra]
    for url in expected:
        at(home.kitchen, "0:02:59")
        ticks(home.ctl)
        transport(home.kitchen, "STOPPED")
        until(lambda: audio(home.kitchen)[-1] == url, url)
    assert audio(home.kitchen)[1:] == expected


def test_current_song_no_longer_in_its_playlist_drops_the_record(home):
    playing(home)
    home.ctl.playlists.remove("pl", 0)
    home.ctl.playlists.wait_saved()

    new = home.restart()

    assert new.playlists._sessions == {} and home.commands() == []


def test_current_song_removed_before_the_speaker_is_found(home):
    playing(home)
    home.found = False
    home.restart()
    home.ctl.playlists.remove("pl", 0)

    home.ended()
    assert home.commands() == []


def test_unusable_records_do_not_harm_the_others(home):
    playing(home)

    def change(data):
        good = data["records"][0]
        data["records"] = [
            {**good, "uid": "RINCON_A", "playlist": "no such list"},
            {**good, "uid": "RINCON_B", "alive_at": "yesterday"},
            {**good, "uid": "RINCON_C", "current": "no such song"},
            "nonsense",
            good,
        ]

    new = home.restart(change)

    assert list(new.playlists._sessions) == [home.kitchen.uid]
    assert new.store.intact is False  # the malformed ones are kept aside
    assert list(home.folder.glob("playing.json.bad-*"))


def test_an_unknown_playlist_is_no_damage(home):
    playing(home)

    def change(data):
        data["records"][0]["playlist"] = "no such list"

    assert home.restart(change).store.intact is True


def test_folder_without_playing_json(home):
    voice_playlist(home.ctl)
    home.ctl.playlists.wait_saved()
    (home.folder / "playing.json").unlink(missing_ok=True)

    new = home.restart()

    assert new.playlists.get("pl").items and new.playlists._sessions == {}


def test_building_a_controller_sends_nothing(home):
    playing(home)
    home.crash()
    transport(home.kitchen, "STOPPED")
    sent = len(home.house.log)

    new = home.build()

    assert new.playlists.status("Kitchen")["recovering"] is True
    assert home.session().thread is None and len(home.house.log) == sent


def test_speech_a_record_names_is_protected(home):
    urls = playing(home)
    home.found = False
    new = home.restart()
    new.playlists._playlists.clear()

    assert urls[0].rsplit("/", 1)[1] in new.playlists.speech_names()


def test_dropped_after_three_recoveries_without_living_on(home, caplog):
    playing(home)
    home.found = False
    for attempt in range(1, 4):
        home.restart()
        assert record(home)["attempts"] == attempt

    new = home.restart()

    assert new.playlists._sessions == {} and "3 times" in caplog.text
    assert home.records() == [] or not new.playlists._sessions


def test_living_on_clears_the_count(home):
    playing(home)
    home.monkeypatch.setattr(playlists_mod, "STABLE_SECONDS", 0.01)
    home.restart()

    until(lambda: record(home)["attempts"] == 0, "the count to clear")


def test_nothing_is_resumed_if_the_count_cannot_be_saved(home):
    playing(home)
    home.crash()
    transport(home.kitchen, "STOPPED")
    new = home.build()

    def broken(*args):
        raise OSError(30, "Read-only file system")

    home.monkeypatch.setattr("mcp_sonos._store._replace", broken)
    sent = len(home.house.log)
    new.resume_playback()

    assert new.playlists._sessions == {} and len(home.house.log) == sent


# ---------------------------------------------------------------------------
# Before the speaker is found
# ---------------------------------------------------------------------------


@pytest.fixture
def unfound(home):
    playing(home, ("Kitchen", "Lounge"))
    home.found = False
    home.restart()
    return home


def test_status_pause_and_resume_before_the_speaker_is_found(unfound):
    lists = unfound.ctl.playlists
    status = lists.status("Kitchen")
    assert status["recovering"] is True and status["speaker"] == "Kitchen"
    with pytest.raises(SpeakerUnreachable):
        unfound.ctl.pause("Kitchen")
    assert record(unfound)["paused"] is True
    assert unfound.ctl.resume("Kitchen")["recovering"] is True
    assert record(unfound)["paused"] is False
    with pytest.raises(SpeakerUnreachable):
        lists.next_track("Kitchen")
    assert unfound.commands() == []


@pytest.mark.parametrize(
    "end",
    [
        lambda c: c.stop("Kitchen"),
        lambda c: c.playlists.stop("Kitchen"),
        lambda c: c.stop("Lounge"),  # a follower's name
        lambda c: c.playlists.delete("pl"),
    ],
)
def test_music_can_be_ended_before_the_speaker_is_found(unfound, end):
    try:
        end(unfound.ctl)
    except SpeakerUnreachable:
        pass

    unfound.ended()
    assert unfound.records() == []


@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.say(["Kitchen"], "hello"),
        lambda c: c.play_stream(["Kitchen"], EXTERNAL),
        lambda c: c.playlist_play(["Kitchen"], "pl"),
    ],
)
def test_audio_for_a_speaker_out_of_reach_fails_and_leaves_the_music(unfound, call):
    unfound.kitchen.dropped = True

    with pytest.raises((SpeakerUnreachable, NoSpeakersFound)):
        call(unfound.ctl)

    assert unfound.session().activity.recovering and unfound.records()


def test_found_by_uid_under_a_new_name_and_address(home):
    playing(home)
    home.found = False
    home.restart()
    home.kitchen.player_name, home.kitchen.ip_address = "Pantry", "192.168.1.99"
    home.found = True

    home.followed()

    assert record(home)["name"] == "Pantry"
    assert home.ctl.playlists.status("Pantry")["running"] is True


def test_stop_by_the_saved_name_ends_it_though_another_has_the_name(home):
    playing(home)
    home.house.speakers.remove(home.kitchen)
    home.restart()
    home.house.patio.player_name = "Kitchen"
    home.kitchen.player_name = "Old"

    home.ctl.stop("Kitchen")

    home.ended()


def test_a_speaker_long_missing_is_looked_up_rarely(home):
    playing(home)
    home.ctl.pause("Kitchen")
    home.crash()
    manager = home.build().playlists
    looks = []
    manager._find_speaker = lambda uid: looks.append(1)
    manager.resume_playback()
    until(lambda: len(looks) > 2)

    home.offset += 400
    until(lambda: len(home.delays) > 5)
    seen = len(looks)
    until(lambda: len(home.delays) > 20)
    assert len(looks) <= seen + 1
    seen = len(looks)
    home.offset += 300

    until(lambda: len(looks) > seen)


@pytest.mark.parametrize("found_first", [True, False])
def test_resume_is_not_forgotten_by_a_restart(home, found_first):
    playing(home)
    home.ctl.pause("Kitchen")
    home.found = False

    def change(data):
        transport(home.kitchen, "PAUSED_PLAYBACK")

    if found_first:  # resumed by the restarted service, before the next crash
        home.restart(change)
        home.ctl.resume("Kitchen")
    else:
        home.ctl.pause("Kitchen")
        home.restart(change)
        home.ctl.resume("Kitchen")
        home.restart()
    assert record(home)["unsent_resume"] is True
    home.found = True

    until(lambda: home.kitchen._transport["current_transport_state"] == "PLAYING")
    home.followed()
    assert home.ctl.playlists.status("Kitchen").get("paused") is None


def test_a_stream_the_service_forgot_says_to_play_it_again(home):
    def refuse(speaker, command):
        raise SoCoException("701 transition not available")

    home.kitchen.on_command = refuse

    with pytest.raises(playlists_mod.PlaybackError, match="play it again"):
        home.ctl.resume("Kitchen")


def test_the_placeholder_fails_as_an_unreachable_speaker_does():
    speaker = Placeholder("RINCON_A", "Kitchen")
    for use in (lambda: speaker.group, lambda: speaker.stop(), lambda: setattr(speaker, "volume", 1)):
        with pytest.raises(requests.ConnectionError):
            use()


# ---------------------------------------------------------------------------
# Volumes
# ---------------------------------------------------------------------------


def crash_during_speech(home, speakers=("Kitchen",)) -> None:
    """`say` at volume 70, and a crash while the speech plays."""
    speaking, release = threading.Event(), threading.Event()

    def wait(speaker, timeout=None, cancelled=None):
        speaking.set()
        release.wait(WAIT)

    home.monkeypatch.setattr(SonosController, "_wait_until_stopped", staticmethod(wait))
    old = home.ctl
    said = threading.Thread(
        target=old.say, args=(list(speakers), "hello"), kwargs={"volume": 70}
    )
    said.start()
    assert speaking.wait(WAIT)
    old.playlists.wait_saved()
    live = home.folder
    copy = home.tmp_path / "mid-speech"
    shutil.copytree(live, copy)
    release.set()
    said.join(WAIT)
    home.crash()
    shutil.rmtree(home.folder)
    shutil.copytree(copy, home.folder)
    for speaker in speakers:
        home.house.household.speakers[f"RINCON_{speaker.upper()}"]._volume = 70
    transport(home.kitchen, "STOPPED")
    home.monkeypatch.setattr(
        SonosController, "_wait_until_stopped", staticmethod(lambda *a, **kw: None)
    )


def resume(home):
    new = home.build()
    home.sent = len(home.house.log)
    new.resume_playback()
    return new


def test_volume_is_noted_before_it_is_changed(home):
    playing(home)
    noted = []

    def look(speaker, command):
        noted.append(home.ctl.playlists.volumes.saved())

    home.kitchen.on_command = look
    home.ctl.say(["Kitchen"], "hello", volume=70)

    entry = noted[0][home.kitchen.uid]
    assert (entry["original"], entry["announced"]) == (40, 70)
    assert entry["speech"].endswith("say.wav")
    assert home.saved()["volumes"] == {}  # put back, so no longer noted


@pytest.mark.parametrize("now, after", [(70, 40), (15, 15)])
@pytest.mark.parametrize("music", [True, False], ids=["playlist", "silent"])
def test_volume_left_at_the_speech_level_is_put_back(home, music, now, after):
    if music:
        playing(home)
    crash_during_speech(home)
    home.kitchen._volume = now

    resume(home)

    until(lambda: home.kitchen.volume == after and not home.saved()["volumes"])


def test_startup_waits_for_the_speech_before_the_volume(home):
    crash_during_speech(home)
    transport(home.kitchen, "PLAYING")

    resume(home)
    until(lambda: len(home.delays) > 2)
    assert home.kitchen.volume == 70
    transport(home.kitchen, "STOPPED")

    until(lambda: home.kitchen.volume == 40)


def test_new_speech_takes_the_noted_volume_as_the_original(home):
    crash_during_speech(home)
    new = home.build()

    new.say(["Kitchen"], "again", volume=55)

    entry = new.playlists.volumes.get(home.kitchen.uid)
    assert entry is None and home.kitchen.volume == 55  # silent: left, not noted


def test_new_speech_over_the_music_puts_the_noted_volume_back(home):
    playing(home)
    crash_during_speech(home)
    transport(home.kitchen, "PLAYING")
    new = home.build()
    new.resume_playback()
    until(lambda: home.session() is not None)

    new.say(["Kitchen"], "again", volume=55)

    until(lambda: home.kitchen.volume == 40)


# ---------------------------------------------------------------------------
# SIGTERM
# ---------------------------------------------------------------------------

# `server.main()` with the two searches that would reach the network removed.
_SERVER = """
from mcp_sonos import speakers
speakers._ssdp = lambda *a, **kw: []
speakers._scan = lambda *a, **kw: []
from mcp_sonos import server
server.main()
"""


def test_sigterm_leaves_the_music_saved_as_playing(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    item = {"id": "a", "kind": "track", "title": "t", "url": EXTERNAL}
    record = {
        "uid": "RINCON_KITCHEN", "name": "Kitchen",
        "members": [["RINCON_KITCHEN", "Kitchen"]],
        "playlist": "pl", "order": ["a"], "current": "a", "shuffle": False,
        "sent": item, "position": 60, "duration": 180, "alive_at": time.time(),
        "paused": False, "unsent_pause": False, "attempts": 0,
    }
    saved = state / "playing.json"
    (state / "playlists.json").write_text(
        json.dumps({"version": 1, "playlists": [{"name": "pl", "items": [item]}]})
    )
    saved.write_text(json.dumps({"version": 1, "records": [record], "volumes": {}}))
    token = tmp_path / "token"
    token.write_text("t" * 40)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {
        "HOME": str(tmp_path), "HOST_IP": "127.0.0.1", "MCP_HOST": "127.0.0.1",
        "MCP_PORT": str(port), "AUDIO_PORT": str(_pick_port()),
        "SONOS_SCAN_NETWORKS": "127.0.0.1/32", "MCP_TOKEN_FILE": str(token),
        "MCP_STATE_DIR": str(state), "SPEECH_DIR": str(tmp_path / "speech"),
    }
    output = tmp_path / "server.log"

    def serving() -> bool:
        assert server.poll() is None, output.read_text()
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return json.loads(saved.read_text())["records"][0]["attempts"] == 1
        except OSError:
            return False

    with output.open("w") as log:
        server = subprocess.Popen(
            [sys.executable, "-c", _SERVER], env=env, stdout=log, stderr=log
        )
        try:
            deadline = time.monotonic() + 30
            while not serving():
                assert time.monotonic() < deadline, output.read_text()
                threading.Event().wait(0.05)
            server.send_signal(signal.SIGTERM)
            server.wait(30)
        finally:
            server.kill()
            server.wait(30)

    (after,) = json.loads(saved.read_text())["records"]
    assert after["paused"] is False and after["current"] == "a"
    assert "Traceback" not in output.read_text(), output.read_text()
