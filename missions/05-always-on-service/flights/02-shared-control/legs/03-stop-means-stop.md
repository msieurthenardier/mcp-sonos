# Leg: stop-means-stop

**Status**: completed
**Flight**: [Shared Control](../flight.md)

## Objective
Track what the service is playing as activities, so the newest request wins and stop, pause, next, previous and resume act on them and report the truth.

## Context
- DD-3, DD-8 and DD-9 are binding, with DD-4's rows for `stop`, `pause`, `next`, `previous`, `resume` and music. Non-blocking playback, the announcement line, and playlists returning after an announcement are leg 4.
- **Probe result (DD-9)**: the premise holds (Patio, 2026-12-23, firmware as in Sortie 02). Once stopped, position reads `0:00:00` and transport status `OK` either way, so use the last polled `PLAYING` position. Natural ends: last seen 3:01 of 3:02 (FLAC) and 0:12 of 0:12 (WAV). Stops: 0:06 of 3:02 and 0:04 of 0:12. A seek on a host without range support also looks like a stop.
- **From leg 2**: extend `_is_current(session)` for activities. These can still override newer requests today: a settling `play_stream`, the queue return after `play_url`/`say`, `say(["all"])`'s final ungroup, and a playlist keyed on another speaker of the same group.
- In this leg `say` counts as a newer request: it replaces a playlist or a starting stream, as today. `next`, `previous` and `resume` during it return DD-4's error. `interrupted` is already reported.
- Speakers and both Compose stacks are off limits. Verified with fakes.

## Acceptance Criteria
- [x] `_activity.py` is a pure leaf (no SoCo, no sleeping) holding activities, states, arrival numbers and the currency check, with unit tests for every state change in DD-3, `held` included.
- [x] The latest `stop` and `pause` are remembered per speaker even with no activity, so they also cancel the return to a queue that was started elsewhere.
- [x] Two overlapping music requests, forced into every order that matters, end in one request's exact group and audio; the loser returns `replaced: true`. Verify: event-driven thread tests.
- [x] `stop` during a worker playlist ends it, by either tool and naming any group member. A stop that arrives while a playlist is starting wins; music requested after the stop plays.
- [x] A paused playlist never advances, including when the pause lands between two songs.
- [x] `stop` or `pause` during a blocking `play_url` or `say` prevents the queue from coming back. `_say_all` does not ungroup after a stop or newer request.
- [x] `stop` and `pause` raise when the speaker keeps playing, and succeed when it was already stopped. `pause` on a source that refuses names `stop` as the alternative.
- [x] `next_track`, `previous_track` and `resume` act on a worker playlist when there is one. A worker skip reports that it was signaled, not that it succeeded.
- [x] Stopping a bystander, or changing groups, ends or updates activities as DD-3 says. A playlist whose coordinator is stopped as a bystander does not start its next song.
- [x] A song stopped outside the service ends the playlist; a song that ends, or a file the speaker refuses, moves on. Treat it as stopped only if it was seen playing, its duration is known, and more than 5 s remained; a paused song that is then stopped counts too. A song stopped in its last 5 s moves on: document that.
- [x] Existing tests pass, adapted where behavior was replaced. CLAUDE.md, README, tool descriptions and the agent prompt match.

---

## Post-Completion
Completion steps are Flight Control protocol, driven by the execution workflow.
