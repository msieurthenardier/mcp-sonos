"""`_activity.py`: arrival numbers, every DD-3 state change, the currency
check."""

from __future__ import annotations

import ast
from pathlib import Path

from mcp_sonos import _activity
from mcp_sonos._activity import (
    ANNOUNCEMENT,
    ENDED,
    HALT,
    HELD,
    MUSIC,
    MUSIC_REQUEST,
    PAUSED,
    PLAYING,
    TAKEN,
    HALTED,
    REGROUPED,
    ActivityRegistry,
)


def music(reg, owner="K", members=("K",), seq=None, **kwargs):
    return reg.start("worker", owner, members, seq or reg.next_seq(), **kwargs)


def test_module_is_a_pure_leaf():
    tree = ast.parse(Path(_activity.__file__).read_text())
    imported = {
        node.module if isinstance(node, ast.ImportFrom) else alias.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in node.names
    }
    assert imported == {"__future__", "itertools", "threading", "dataclasses", "typing"}


def test_arrival_numbers_and_the_currency_check():
    reg = ActivityRegistry()
    first, second = reg.next_seq(), reg.next_seq()
    assert first < second
    reg.claim(["K"], second, HALT)
    assert reg.superseded(["K", "L"], first)
    assert not reg.superseded(["L"], first)
    assert not reg.superseded(["K"], second)  # its own claim
    assert not reg.superseded(["K"], first, (MUSIC_REQUEST,))
    reg.claim(["K"], first, HALT)  # an older claim never lowers a newer one
    assert reg.superseded(["K"], first)


def test_start_ends_older_activities_that_share_a_speaker():
    reg = ActivityRegistry()
    old = music(reg, "K", ["K", "L"])
    apart = music(reg, "P", ["P"])
    new = music(reg, "L", ["L"])
    assert (old.state, apart.state, new.state) == (ENDED, PLAYING, PLAYING)
    assert reg.on("K") is None and reg.on("L") is new


def test_start_leaves_a_newer_activity_alone():
    reg = ActivityRegistry()
    early = reg.next_seq()
    newer = music(reg, "K")
    music(reg, "K", seq=early)
    assert newer.state == PLAYING and reg.newer_than("K", early)
    assert not reg.newer_than("K", newer.seq)


def test_announcement_sits_on_top_and_new_music_ends_it():
    reg = ActivityRegistry()
    underneath = music(reg)
    speech = music(reg, layer=ANNOUNCEMENT)
    assert underneath.state == PLAYING and speech.state == PLAYING
    assert reg.on("K") is underneath and reg.on("K", ANNOUNCEMENT) is speech
    music(reg)
    assert speech.ended and underneath.ended


def test_cancel_ends_only_older_activities():
    reg = ActivityRegistry()
    old = music(reg, "K", ["K", "L"])
    seq = reg.next_seq()
    newer = music(reg, "P")
    reg.cancel(["L", "P"], seq)
    assert old.ended and not newer.ended


def test_pause_and_unpause():
    reg = ActivityRegistry()
    activity = music(reg)
    assert reg.pause(["K"], reg.next_seq()) == [activity]
    assert activity.state == PAUSED
    stale = activity.version - 1
    assert not reg.unpause(activity, stale)
    assert reg.unpause(activity, activity.version) and activity.state == PLAYING
    assert not reg.unpause(activity)
    newer_than_pause = music(reg, "P")
    assert reg.pause(["P"], newer_than_pause.seq) == []


def test_pause_ends_an_announcement_and_pauses_what_is_under_it():
    reg = ActivityRegistry()
    underneath = music(reg)
    speech = music(reg, layer=ANNOUNCEMENT)
    reg.hold(underneath, "group")
    reg.pause(["K"], reg.next_seq())
    assert speech.ended and speech.end_reason == HALTED and underneath.state == HELD
    reg.release(underneath, "group")
    assert underneath.state == PAUSED and underneath.no_return


def test_pause_during_speech_ends_the_music_it_holds_unless_already_paused():
    reg = ActivityRegistry()
    playing_one, paused_one = music(reg, "K"), music(reg, "P")
    reg.pause(["P"], reg.next_seq())
    for activity in (playing_one, paused_one):
        reg.hold(activity, "speech", speech=True)
    reg.pause(["K", "P"], reg.next_seq())
    assert playing_one.ended
    assert paused_one.state == HELD and paused_one.paused_underneath


def test_hold_and_release_restore_what_was_there():
    reg = ActivityRegistry()
    activity = music(reg)
    reg.hold(activity, "a")
    assert activity.state == HELD
    reg.release(activity, "a")
    assert activity.state == PLAYING
    reg.pause(["K"], reg.next_seq())
    reg.hold(activity, "a")
    reg.release(activity, "a")
    assert activity.state == PAUSED
    reg.hold(activity, "a")
    reg.end(activity)
    reg.release(activity, "a")
    reg.hold(activity, "a")
    assert activity.state == ENDED and activity.done.is_set()


def test_an_activity_stays_held_until_every_hold_is_released():
    reg = ActivityRegistry()
    activity = music(reg)
    reg.hold(activity, "speech", speech=True)
    reg.hold(activity, "group")
    assert activity.interruptions == 1 and activity.speech_held
    reg.release(activity, "group")
    reg.release(activity, "group")  # releasing twice frees nothing more
    assert activity.state == HELD
    reg.release(activity, "speech")
    assert activity.state == PLAYING and not activity.speech_held


def test_new_music_ends_an_announcement_whatever_the_arrival_order():
    reg = ActivityRegistry()
    early = reg.next_seq()
    speech = music(reg, layer=ANNOUNCEMENT)
    music(reg, seq=early)
    assert speech.ended and speech.end_reason == TAKEN


def test_why_an_activity_ended_is_kept():
    reg = ActivityRegistry()
    speech = music(reg, layer=ANNOUNCEMENT)
    reg.cancel(["K"], reg.next_seq(), ANNOUNCEMENT, reason=REGROUPED)
    reg.cancel(["K"], reg.next_seq())
    assert speech.end_reason == REGROUPED


def test_every_state_change_raises_the_version():
    reg = ActivityRegistry()
    activity = music(reg)
    seen = [activity.version]
    for change in (
        lambda: reg.pause(["K"], reg.next_seq()),
        lambda: reg.unpause(activity),
        lambda: reg.hold(activity, "a"),
        lambda: reg.release(activity, "a"),
        lambda: reg.end(activity),
    ):
        change()
        seen.append(activity.version)
    assert seen == sorted(set(seen))


def test_members():
    reg = ActivityRegistry()
    activity = music(reg, "K", ["K", "L"])
    assert reg.members_with("L") == {"K", "L"}
    assert reg.members_with("P") == {"P"}
    reg.set_members(activity, ["P"])
    assert activity.members == {"K", "P"}  # the owner always belongs
    assert reg.live(MUSIC) == [activity] and reg.live(ANNOUNCEMENT) == []


def test_one_recovery_hold_and_it_waits_for_the_others():
    registry = ActivityRegistry()
    music = registry.start("stream", "a", ["a"], registry.next_seq())
    registry.hold(music, "say", speech=True)
    interruptions = music.interruptions

    assert registry.recover(music)
    assert not registry.recover(music)
    assert music.recovering and not music.only_recovering
    assert music.interruptions == interruptions
    assert not registry.recovered(music)

    registry.release(music, "say")
    assert music.state == HELD and music.only_recovering
    assert registry.recovered(music)
    assert music.state == PLAYING and not music.recovering


def test_resume_of_held_music_withdraws_an_unsent_pause():
    registry = ActivityRegistry()
    music = registry.start("stream", "a", ["a"], registry.next_seq())
    registry.pause(["a"], registry.next_seq())
    registry.recover(music)
    music.unsent_pause = True

    registry.resume_held(music)

    assert not music.unsent_pause and not music.paused_underneath
    assert music.state == HELD


def test_an_ended_activity_cannot_be_recovered():
    registry = ActivityRegistry()
    music = registry.start("stream", "a", ["a"], registry.next_seq())
    registry.end(music)

    assert not registry.recover(music)
    assert not music.recovering
