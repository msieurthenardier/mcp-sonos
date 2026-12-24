# Leg: resume-after-restart

**Status**: completed
**Flight**: [Durability](../flight.md)

## Objective
A playlist that was playing or paused when the service went away is under the service's control again after it starts, and plays on where DD-4 says it should.

## Context
- DD-3, DD-8 and the startup part of DD-4 are binding. The recovery itself is leg 3: `PlaylistManager.recover(activity)` before the worker thread starts, with the session's `speaker`, `started`, `seen`, `good` (= `alive_at`, wall clock) and `unsent_pause` set. `_recover` and `_worker` still need a place to look a speaker up by UID.
- `Store.changed()` makes the writer rewrite and flush every file. Registry changes do not raise the change number yet.
- Speech named by a record must be protected by `speech_names`, and records must be loaded before `clean_speech_at_startup()`. `store.intact` covers any file loaded through the store.

## Acceptance Criteria

*The record*
- [x] `playing.json` holds one record per live worker session with the fields of DD-3. The writer builds it from the live session and activity at write time: ended ones are absent, ones paused under any hold are `paused`. Verify: tests for each way music ends (stop, takeover by every kind of music, bystander of a plan or of `say`, regroup, finished, deleted, stopped outside).
- [x] Every registry state change raises the change number, from under any lock, without waiting. Tools that start, stop, pause, resume, skip or regroup music return after a covering write, or with `saved: false`.
- [x] Position and `alive_at` are written about every 5 s while a playlist plays, without rewriting `playlists.json`. They change only on good readings of our own song.
- [x] A crash directly after `stop` returns never brings the music back. Verify: a new controller on a copy of the folder taken the moment the call returns.

*Starting again*
- [x] Sessions, activities (arrival number 0) and `recover` holds exist before the audio port opens and before any tool is served. `stop`, `pause`, `resume`, `say`, new music, `playlist_delete` and `playlist_status` work on them before any speaker is found, by the saved speaker name. `say` and new music fail while the speaker really cannot be reached, and leave the music in place.
- [x] The speaker is found by UID, off every lock, on DD-5's schedule. A renamed speaker or a new address does not matter.
- [x] Every row of the DD-4 table has a test that starts from a saved record. A record is followed, sent, paused or ended exactly as the table says, and nothing is ever sent to a speaker that already plays our song.
- [x] 4:59 of outage resumes and 5:01 does not, measured to the moment the speaker answers. A clock that ran backwards does not resume. A paused record waits 24 hours.
- [x] Play order, shuffle and index carry on: after the resumed song comes the item that would have come next, items removed meanwhile are passed over, and items added are picked up at the end.
- [x] A record that names an unknown playlist, a song that is gone, or nonsense values is dropped or passed over without affecting the others.
- [x] A record recovered three times without the service then living for 60 s is dropped, and the drop is saved before the fourth attempt could happen.

*Announcements*
- [x] Before the first command of a `say` with a `volume`, a write is requested (not awaited) with the music's position, the speech URL and each changed speaker's volume before and during. After a restart the volume goes back only if the speaker is still at the speech level, also when no playlist was playing.
- [x] Our own speech found playing at startup is waited out, then the music continues.

*Rules*
- [x] A normal shutdown (SIGTERM) ends no activity, and the record on disk is still `playing`. Verify: a real server process on loopback with no speakers, stopped with SIGTERM.
- [x] The first start on a folder written by leg 1 (no `playing.json`) works.
- [x] README (what survives a restart, limits), CLAUDE.md and the agent prompt match.

## Decisions from the design check

*Writing*
- **One kind of write.** `changed()` can name the file it concerns; the writer flushes only files that changed. A position write is a small flushed write of `playing.json`. No cheap variant (DD-3 amended).
- Every change to a session raises the number, not only registry changes: song chosen, song sent, order, unsent pause, re-keying after a move.
- **Before a song is sent**, the worker waits up to 1 s, with no lock held, for a write naming it, then sends in any case. Otherwise a crash just after a song change finds the speaker on a song the record does not know.
- Tools wait for the write in a `finally`, outside every lock, so a `stop` that raises because the speaker is unreachable is saved too.
- `playing.json` is first written only after every record has been restored.

*Restoring*
- **Two phases**: `__init__` creates sessions, activities and holds. `resume_playback()`, called only by `server.main()`, starts the threads. Smoke scripts and tests that build a controller never send anything.
- **A placeholder speaker** (saved UID and name; anything else raises a connection error) stands in until the real one is found, so existing paths work unchanged. The swap happens under the control lock.
- **Looking up** uses the ordinary speaker list, at most 30 s old, never invalidating it. After 5 minutes without an answer, at most once every 5 minutes. Missing from the list means unreachable.
- `stop` and `pause` also act on waiting music whose saved speaker name matches, even if that name now resolves to another speaker.
- The record holds the group's member UIDs and names, so a call naming a follower finds the music.
- `alive_at` is its own field, wall clock, set where our song is read well (a paused follow included), at a start and by `resume`. `good` goes back to the monotonic clock, so a clock step cannot end a live playlist. Restoring converts one into the other.
- **The song playing is no longer in its playlist** (removed, or replaced): the record is dropped and nothing is sent. Otherwise removed ids leave the order and only those before the current one shift the index.
- Whether a song is available is checked only when it is about to be sent: a folder mounted late must not cut off a song still playing.
- A restored session that never sent a song sends only to a `STOPPED` speaker.
- A malformed record is kept aside; an unknown playlist or an expired record is just dropped and does not mark the store as damaged.
- **Crash-loop count**: raised at restore and saved before any thread starts; if that save fails, nothing is resumed. It is cleared after 60 s. README says that three quick restarts in a row also drop it.

*Volumes*
- One controller-owned table, speaker UID to name, original and announced volume, replaces `activity.volumes` and is a section of `playing.json`. Volumes are read and noted before the first grouping or volume command.
- An entry goes when it is restored, when someone else changed the volume, and when a `say` deliberately leaves its volume. A new announcement uses the noted original.
- At startup one thread handles all noted speakers no playlist recovery covers: it waits for our speech to end, restores, and gives up after 24 h.

*The SIGTERM test*
- Runs `server.main()` in a child process whose bootstrap replaces `speakers._ssdp` and `speakers._scan` with functions that find nothing. Environment built from scratch: `HOST_IP` and `MCP_HOST` 127.0.0.1, no `SONOS_IPS`, `SONOS_SCAN_NETWORKS=127.0.0.1/32`, free ports, temporary folders, token and home, no music folder, external URLs only.

## Implementation Guidance
- The writer reads the activity after noting the change number. Reading plain attributes needs no lock, but a record must not mix two states: take what must agree in one step.
- `alive_at` is wall-clock time; intervals inside the process use the monotonic clock. Inject both.
- Native queues, streams and clips are not saved (operator).

---

## Post-Completion
Completion steps are Flight Control protocol, driven by the execution workflow.
