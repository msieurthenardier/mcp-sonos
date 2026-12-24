# Squawk 0012: Announcing on a grouped follower starts that speaker's old queue

**Status**: completed
**Type**: defect
**Severity**: routine
**Reported**: 2026-12-22
**Completed**: 2026-12-23

## Report
`say` on a speaker that follows another coordinator can start music nobody
was playing. A follower reports `PLAYING` even when its group is stopped, and
`_with_queue_resume` takes that as "its own queue was playing". Once the
speaker is detached for the clip, the resume plays its leftover queue.
`play_url` and `play_file` use the same path.

## Evidence
- `mcp_sonos/controller.py:SonosController._with_queue_resume` — "if
  queue_size > 0 and state == "PLAYING" and playlist_pos > 0": nothing checks
  that `coord` was a coordinator, or that it was playing from its own queue.
- 2026-12-22, real hardware: Kitchen followed Fireplace Room (`STOPPED`) with
  URI `x-rincon:...` and state `PLAYING`. After `say(["Kitchen"])` the clip
  played, then Kitchen began an old MP3 from its own queue. See the
  [run log](../tests/behavior/https-service-endpoint/runs/2026-12-22-20-12-10.md), checkpoint 7.
- `controller.py` is unchanged in Mission 05, so this predates the service.
- Likely fix: take the snapshot only if the speaker coordinates its group
  before the clip. One unit test with a follower that has a leftover queue.

## Corrective Action
- `mcp_sonos/controller.py:SonosController._queue_position` (used by
  `say`, `play_url` and `play_file`): a queue is noted for return only if the
  chosen speaker coordinates its group and its `CurrentURI` is
  `x-rincon-queue:<own UID>#0`, besides the earlier queue, state and position
  checks. A follower reports `x-rincon:<coordinator>`.
- This also keeps a leftover queue from starting on a coordinator that was
  playing a stream or a file.

## Verification
- `tests/test_play_now.py::test_an_announcement_on_a_follower_starts_no_old_queue`
  (`say` and `play_url`) and
  `test_a_leftover_queue_under_other_music_does_not_start`.
- Full suite: 546 passed. Not run against hardware.

## Sign-Off
Independent Reviewer: `[HANDOFF:confirmed]` on 2026-12-23, as part of the Flight 02 review.
Commit: branch `flight/02-shared-control` (see its PR).
