# Leg: play-now

**Status**: completed
**Flight**: [Shared Control](../flight.md)

## Objective
Make `play_url` and `play_file` return once playing, return to queues in the background, and keep music going correctly when groups change.

## Context
- DD-3 and DD-5 are binding, with DD-7's rule for when a native queue counts. This leg completes [squawk 0012](../../../../../squawks/0012-announcement-resumes-followers-stale-queue.md).
- `say` stays blocking and keeps leg 3's rules; the announcement line and giving back are leg 5.
- Hardware facts, probed 2026-12-23 on Patio and Lounge:
  - When a playing coordinator leaves its group, it stops, and the remaining members keep playing the same URI under a new coordinator. DD-3's "still coordinates" is therefore not enough: see the re-homing criterion.
  - A plain-HTTP stream accepts `pause` (`PAUSED_PLAYBACK`), but `play()` afterwards ends in `STOPPED`. The same stream as `x-rincon-mp3radio://` accepts `pause` and goes to `STOPPED`. Streams report duration `0:00:00`.
  - Followers report `PLAYING` and `x-rincon:<coordinator>` whatever the group does; a speaker on its own queue has `CurrentURI` `x-rincon-queue:<own UID>#0`.
- Speakers and both Compose stacks are off limits. Verified with fakes, extended to model the facts above.

## Acceptance Criteria
- [x] `play_url` and `play_file` return once the speaker plays, with the outcomes DD-5 lists for refused, short, slow and replaced clips. The control lock is not held while they wait. No tool call waits for a clip or stream to end.
- [x] The return to a native queue happens in the background, only for a speaker that coordinated its group and was on its own queue. An announcement on a follower with an old queue starts nothing (squawk 0012).
- [x] `resume` on a paused stream loads it again instead of sending a bare play.
- [x] When a grouping call takes the coordinator out of a playing group, its activity moves to the remaining members' new coordinator if that speaker plays the same URI; the playlist goes on there with the next songs. Otherwise the activity ends.
- [x] `dissolve_all_groups`, `partymode` and `["all"]` detach followers before coordinators, so the music stays with the speaker that had it.
- [x] After a regroup in the Sonos app, `stop` on a speaker that left does not end what its old group is playing.
- [x] Two identical texts synthesized at once both succeed.
- [x] Existing tests pass; those that pin blocking are adapted, with the reason in the log. README, tool descriptions, the agent prompt and CLAUDE.md match: sequences belong in a playlist, and `now_playing` tells when a song has ended. `tests/behavior/music-library-playback.md` step 8 no longer expects blocking.

## Implementation Guidance
- One watcher per clip. It must end when the clip ends, is replaced, or times out, and must not outlive its activity.
- Prune an activity's members to the live group only once its group has formed: a starting activity includes speakers not grouped yet.
- To tell where the music went, compare the track URI before the grouping call with the new coordinator's after it. This covers streams and native queues too.
- Re-homing changes the worker session's key; keep lookups by either speaker correct while it happens.
- Prefer removing code the activities make redundant over layering on it.

---

## Post-Completion
Completion steps are Flight Control protocol, driven by the execution workflow.
