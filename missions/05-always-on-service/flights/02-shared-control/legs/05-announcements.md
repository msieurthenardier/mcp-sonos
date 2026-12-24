# Leg: announcements

**Status**: completed
**Flight**: [Shared Control](../flight.md)

## Objective
Run announcements in line on their own threads, and give the speakers back to what they were playing. Release as 1.2.0.

## Context
- DD-3, DD-4, DD-6 and DD-7 are binding.
- Hardware facts are in [leg 4](04-play-now.md).
- Speakers and both Compose stacks are off limits. Verified with fakes.
- Settled in the design check:
  - An announcement takes a new arrival number when its turn starts, so it is newer than the music it interrupts.
  - A music call that takes the control lock while speech is playing ends the speech (DD-4), whatever their arrival order. Only a starter caught in an unlocked wait, such as a settling stream, is held.
  - The activity's URI is checked when the turn starts. When giving back, "no longer matches" means the speaker is on neither the speech nor the activity's URI.
  - Each hold has its own token, and an activity stays held until all are released. Grouping calls hold activities too, so one arriving during speech must not free the announcement's hold.
  - Music that takes the lock during speech must end the announcement even when the music's arrival number is lower; `start()` only ends older ones today.
  - A song or clip from `play_url`/`play_file` comes back like a playlist does, and so does its pending queue return. Its watcher must not take the speech for a takeover.
  - A grouping call that ends an announcement is not a stop: the held music comes back if its speaker still coordinates after the regroup, and ends otherwise.

## Acceptance Criteria
**Line**
- [x] Overlapping announcements run in arrival order, others in parallel, and `["all"]` is not starved. Overlap includes bystanders and is rechecked when the turn starts.
- [x] `say` returns when its speech ends, or after 60 s with `finished: false` while the speech goes on. Speech longer than 30 s is not cut off. The ninth simultaneous announcement fails at once. An exception, a stop, or newer music during the speech always frees the line.
- [x] A waiting announcement survives a stop and newer music. When its turn comes it interrupts that music, then gives it back. This replaces leg 3's interim rule.

**Giving back**
- [x] After an announcement, a playlist, song or stream the service started, and a native queue started anywhere, continue on their speaker: same item, position within 2 s of the snapshot, playlist order and shuffle intact. If a seek fails, from the start.
- [x] Nothing comes back after `stop`, `pause` during the speech, newer music, a deleted playlist, a speaker that no longer coordinates, or a URI that no longer matches. What was paused before stays paused, and `resume` continues it at its position.
- [x] A grouping call during speech ends the speech, and the music then follows the rule above.
- [x] After `["all"]`, every speaker that was playing as a coordinator continues, alone.

**Release**
- [x] Version 1.2.0. README, tool descriptions, the agent prompt, CLAUDE.md and `.env.example` match: precedence, sequences belong in a playlist, `now_playing` tells when a song has ended, speakers split off by `detach` stay silent, last-5-seconds limit.
- [x] Existing tests pass; those that pin blocking are adapted, with the reason in the log.

## Implementation Guidance
- `_say_all` and the claim rule for `say` still cancel music. The announcement's own plan must hold its targets' activities; a bystander's activity still ends.
- Take the position under the control lock, just before the first command that disturbs the speaker.
- Release a hold in `finally`, after the giving back has been decided, so a worker cannot act in between.
- `_say_turn`, `_claim_say` and the cancel of MUSIC after `request.start` are the interim rule to remove. The worker has no replay-with-seek path yet.
- A worker continuing after a hold must not mistake the finished speech for its own song stopping (DD-9).

---

## Post-Completion
Completion steps are Flight Control protocol, driven by the execution workflow.
