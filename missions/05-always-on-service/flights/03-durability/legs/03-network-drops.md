# Leg: network-drops

**Status**: completed
**Flight**: [Durability](../flight.md)

## Objective
A speaker that cannot be reached for under 5 minutes costs no song and no playlist: its music is held as `recovering`, and continues by the rules of DD-4 and DD-5 when the speaker answers.

## Context
- DD-4 and DD-5 are binding, including "Calls that arrive during recovery". Saved records, startup and volumes after a restart are leg 4, which starts sessions already in recovery: keep the recovery step usable by a session that never saw its speaker, given a position, an outage start and a paused or playing intent.
- Probed: a speaker plays about 50 s on its buffer, then reports `STOPPED`, status `OK`, position 0, still naming the song. It may do so several seconds after contact is back.

## Acceptance Criteria

*Failure classes*
- [x] `_reach.py` is a leaf that says whether an exception means unreachable: connection errors and timeouts from `requests` and the socket layer, no route, `NoSpeakersFound`, also when wrapped by our own errors. An HTTP or UPnP error answered by the speaker is not. Verify: table test with real exception objects.
- [x] A tool call to an unreachable speaker fails at once with a message naming the speaker and saying it cannot be reached.

*The playlist worker*
- [x] An unreachable read or command, or more than 5 s without a good reading outside deliberate holds, puts the music in recovery. No song is skipped, whatever the command was: start, skip, back or stop.
- [x] Every row of the DD-4 table that can occur without a restart has a test, `TRANSITIONING` included. A command that timed out but worked is not sent twice.
- [x] Position: continues from the last good reading; moves on only if at most `STOPPED_EARLY_SECONDS` were left there; with an unknown duration, never moves on.
- [x] Within 60 s after a gap, one `STOPPED` with more than `STOPPED_EARLY_SECONDS` left and a healthy status is played on from the position last read. A second one ends the playlist as today, and so does one with no gap before it. A natural end in the window moves on. A new item or a skip closes the window.
- [x] After 5 minutes without a good reading a playing session ends with a logged reason; a paused one after 24 hours. Retries come after 1, 2, then every 5 s. The control lock is free between tries, and stopping the playlist ends the wait at once.

*Calls during recovery, each tested both before and after the speaker answers*
- [x] `stop` ends the music. If the stop could not be sent, the call raises and nothing comes back later.
- [x] `pause` that could not be sent raises, but stays in force: the speaker is paused when it answers, and a worker reading `PLAYING` just after the failure does not undo it. A pause the speaker *refused* is undone, as today.
- [x] `resume` withdraws an unsent pause and lets recovery play on. It sends nothing itself.
- [x] `next` and `previous` raise while the speaker is unreachable and leave the position in the playlist unchanged; otherwise they act once the hold is gone.
- [x] New music replaces recovering music. `playlist_delete` ends it.
- [x] `say` neither ends recovering music nor counts as someone else's audio afterwards; the music continues after the speech.
- [x] A grouping call leaves recovering music alone, and recovery then judges it by the groups it finds.
- [x] `playlist_status` answers without the speaker, with `recovering: true`.

*Announcements*
- [x] If music cannot be noted before speech because the speaker is unreachable, `say` raises and the music goes to recovery.
- [x] If music cannot be given back, the announcement ends and leaves the line at once, and the music goes to recovery with the position noted before the speech. This holds for playlists, native queues, streams and clips. A second `say` on those speakers is not delayed.
- [x] A volume that could not be put back is restored by recovery, unless someone changed it.
- [x] A failed read during the speech does not end the wait for it.
- [x] `pause` or `stop` arriving while give-back fails wins.

*Rules*
- [x] No waiting, retrying or topology discovery under the control lock. Verify: the existing lock-checking fakes, with drops.
- [x] CLAUDE.md describes recovery and its place among holds. README's known limits and the agent prompt say what a drop looks like to an agent.

## Decisions from the design check

*Registry*
- Each hold has a kind: `speech`, `group` or `recover`. New: a `recovering` property; `recover(a)`, one fixed token, False if already recovering or ended, so there is one owner, and no rise in `interruptions`; `recovered(a)`, which releases it only when no other hold is left; `resume_held(a)`, which sets the state underneath to playing and withdraws an unsent pause; and the `unsent_pause` flag, set by `halt` in the same control-lock hold as `recover`.
- Recovery waits while a speech or grouping hold is present. It is entered from `_wait_while_paused` and from `_watch_item`.

*Finding an unreachable speaker*
- The last known name-to-speaker mapping is kept and used when discovery no longer finds a name, for calls on speakers with live music. The session stores its speaker object, and `_session_for` also matches by activity membership.
- `_forget_departed` uses a raw read and keeps the members if it fails.
- Error messages use the requested name: `player_name` can itself fail. One wrapper on the public methods turns unreachable failures into the clear message.

*Classification*
- Check `requests.HTTPError` first (it is an `OSError`). Of plain `OSError`, only network errors count. `urllib` errors (voice download, page fetch) never do. Follow `__cause__`, not `__context__`.

*What each place does when the speaker is unreachable* (anything else stays as today)

| Place | Response |
|---|---|
| `_worker` lookup by name | Gone; use the stored speaker |
| `_start_item` (both calls), `_worker_stop`, reads in `_watch_item`, the re-read while paused | Recover |
| `_quiet` | Raise at once, no second attempt |
| `halt` | `stop`: raise. `pause`: mark unsent, recover, raise |
| `status` without a session | Raise |
| `_note_position`, `_queue_position` | Recover, then raise |
| `_give_back`, per music | Recover before the speech hold is released; never hand on |
| `_restore_volume` | Keep the value noted |
| `_wait_until_stopped` | Keep waiting |
| `_start_stream` | Raise at once, not "may be incompatible" |
| `_restart_stream`, `_finish_clip` | Recover, keeping the step still to do |
| `seek_quietly` in recovery or replay | Recover, keeping the position |
| `_observe`, `_reconcile`, `_heir`, `_watch_clip`, `_stop_speech`, `_ungroup_everyone` | As today |

*Behavior*
- **Queues, streams and clips**: when `recover` returns True for one, one short-lived helper thread takes it. It sends an unsent pause, or repeats the step stored on the activity. For a clip it only releases the hold; the clip watcher still does the finish, so nothing is done twice.
- **`next` and `previous`** make one raw read before changing anything, and raise if it fails. A skip waiting for a hold must survive the clearing of `skip_event`, and applies after the takeover check instead of a replay.
- **Under speech**: `_note_position` returns recovering music unread; `_give_back` skips its return but still restores volumes; `_regrouping` skips it. A `pause` during speech ends recovering music, as it ends any music held under speech.
- **Position and duration** live on the session, are also updated from `PAUSED` readings, and become `resume_at` for a paused follow.
- **Unknown duration inside the 60 s window**: one `STOPPED` replays once.
- **A gap** is measured from the last good reading, restarted after a hold, `displaced`, a pause between songs, and each item start. The clock is injected.
- **Item gone during recovery**: move on to the next playable one.
- **Volumes** still to restore live on the music activity. If only a follower is unreachable, its old volume stays noted for the next announcement; no thread waits for it.
- Accepted: new music that fails because the speaker is unreachable leaves the recovering music in place.

## Implementation Guidance
- The worker cannot act through its own hold today: `_wait_while_paused` spins on `HELD`, `_is_current` refuses while held, and `_worker` resolves by name. DD-4 says how recovery acts.
- `coordinator_of` and `group_member_uids_of` answer "alone" when a read fails. Recovery needs raw reads.
- `ActivityRegistry.pause` ends speech-held music that was playing, and `unpause` ignores held music. Check both against the criteria above before relying on them.
- `_restore_volume` forgets the old volume before writing it.
- Several paths catch `Exception` and end the music (`_note_position`, `_put_back` through `_give_back`, `_still_ours`, the clip watcher, `_worker`'s start). Go through every one and decide by class.
- Extend the fake speaker with a drop switch covering reads and commands, plus "the command worked but the answer was lost". Use a fake clock; no test may sleep through a real retry.
- Keep one recovery function for playlists. Queues, streams and clips share its check and differ only in the last step.

---

## Post-Completion
Completion steps are Flight Control protocol, driven by the execution workflow.
