# Leg: one-at-a-time

**Status**: completed
**Flight**: [Shared Control](../flight.md)

## Objective
Put every regroup and transport command under one control lock, make topology and discovery safe for concurrent calls, and make transport commands survive a stale topology view. No activities, no new precedence rules.

## Context
- DD-1, DD-2 and DD-10 are binding, as amended in the flight. Activities, verified stop and pause, and what announcements do to playlists are leg 3; do not anticipate them.
- Behavior that must not get worse meanwhile: a newer `playlist_play` still replaces an older session, and `play_url` still blocks and returns to a native queue.
- Speakers and both Compose stacks are off limits. This leg is verified with fakes and one real `ZoneGroupState` object.

## Acceptance Criteria
- [x] No regroup, no transport command (`play`, `play_uri`, `play_from_queue`, `stop`, `pause`, `next`, `previous`, `seek`, `play_mode`, queue edits), and no topology read used to decide one happens outside the control lock, the playlist worker and `_with_queue_resume` included. Verify: a fake that fails the test when it is commanded without the lock.
- [x] The control lock is never held during discovery, speech synthesis, `_wait_until_stopped`, `play_stream`'s settle and confirm waits, or a thread join. Verify: the same fake, for discovery and waits.
- [x] Topology polls are serialized for all callers, discovery and `@only_on_master` checks included, and a cache clear cannot fall between a poll and the read that follows it in our helpers. Verify: thread tests on fakes, and one test on a real SoCo `ZoneGroupState`.
- [x] A transport command blocked on a slow speaker blocks neither `list_speakers`, `now_playing` nor `set_volume` on other speakers. Verify: one blocked-command test.
- [x] Overlapping calls that regroup the same speakers (`playlist_play`, `play_stream`, `play_url`, `say`, `group`, `ungroup`, `partymode`, `dissolve_all_groups`) never interleave their grouping steps. Verify: event-driven thread tests on representative pairs, no timing sleeps.
- [x] `resume`, `next_track` and `previous_track`, and their playlist versions, recover from one stale view (mission Known Issue 1) and report a failure instead of swallowing it. `stop` and `pause` recover the same way; verifying their effect is leg 3.
- [x] When a speaker has really moved to another coordinator, a playlist still follows it.
- [x] `ungroup` and `dissolve_all_groups` report the speakers that failed.
- [x] Discovery runs once at a time, serves the previous list during a plain expiry, and never marks a list fresh if it was invalidated mid-discovery. Verify: thread tests.
- [x] `playlist_from_page` swaps contents in one step and keeps the old ones on failure. A running worker sees the new items.
- [x] SoCo's request timeout is 10 s.
- [x] Existing tests pass. Any that pin replaced behavior are renamed or adapted, not deleted, with the reason in the log.
- [x] CLAUDE.md states the locks, their order and what may not happen under them, and drops the "Nothing enforces that today" warning. README and tool descriptions match where behavior changed.

## Implementation Guidance
- Serialize polls by wrapping `ZoneGroupState.poll` at class level, once, with one re-entrant leaf lock: discovery creates and polls these objects before the controller sees them. SoCo 0.33.2 already locks its own set updates and snapshots, so the gap to close is clear-then-poll-then-read. Extend the fakes so their reads poll through the same path.
- Take the speaker list and resolve names before the control lock (`_plan_targets`, the worker, `_say_all`, `partymode` and `dissolve_all_groups` discover today). If a name is missing, discover first, then lock.
- `_on_coordinator` waits for the same device to become coordinator, so it is wrong for "the speaker's current coordinator". For that, sync the named speaker's own view, re-read its coordinator, and retry once, without discovery.
- Replace the worker joins in `_play_via_worker` and `_play_via_queue` with a check, under the control lock and before each command, that the session is still the registered one. A replaced worker must never send another command.
- `SoCo.player_name` polls topology. Capture names before taking `PlaylistManager._lock`.
- `playlist_from_page` must assign `pl.items[:]` in place: the worker holds the `Playlist` object. The worker compares items by identity.
- `server.py` calls `controller.playlists.*` for playlist control. Keep `server.py` thin.
- Affected tests include `test_say_coordinator`, `test_playlist_stale_coord_retry`, `test_queue_path`, `test_discovery` and `test_queue_resume`.
- Until the project venv is updated, use `/tmp/claude-1000/s/795964466052/scratchpad/leg1/venv` with `PYTHONPATH` set to the repo root.

---

## Post-Completion
Completion steps are Flight Control protocol, driven by the execution workflow.
