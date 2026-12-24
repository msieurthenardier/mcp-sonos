# Flight: Durability

**Status**: completed
**Mission**: [Always-On Sonos Service](../../mission.md)

## Contributing to Criteria
- [x] The service comes back unattended after a crash or a container-engine restart, and reports whether it is healthy
- [x] After a restart, saved playlists (voice items included) are intact, and one that was playing is playing again, without duplicating or interrupting playback that continued on the speakers or that someone else has since started
- [x] Disk use by generated speech and staged files is bounded, and eviction never breaks a saved playlist

Not in this flight: the second-computer check. The operator will test that in daily use
and report problems (2026-12-23), so the first mission criterion stays open.

Also fixes squawks [0017](../../../../squawks/0017-group-join-not-retried.md) and
[0018](../../../../squawks/0018-user-name-in-old-leg-file.md). Target release: **1.3.0**.

---

## Pre-Flight

### Objective
Playlists survive restarts and updates. A playlist that was playing carries on after
a restart or a network drop of under 5 minutes, and nothing a person stopped, paused
or replaced comes back. Speech files stay within a size limit. The service restarts
itself when a vital part dies.

### Open Questions
- [x] Where does an interrupted song resume? → Where it left off (operator, 2026-12-23; replaces the mission's "start of the track")
- [x] How long to wait for an unreachable speaker? → 5 minutes (operator)
- [x] Replace option on `playlist_create`? → No. Agents can read, clear and delete playlists (operator). The error names those tools
- [x] How is recovery tested? → By killing the service inside its container; Docker Desktop is not restarted (operator)
- [x] Second computer? HAT? → Neither (operator)
- [x] What does a speaker do when the service vanishes mid-song? → Probed, see below

**Probes (2026-12-23, real speakers, a 19 MB FLAC, one run each):**

| Audio host gone for | What the speaker did |
|---|---|
| about 4 s, same URL back | Never stopped, and played on past its buffer |
| about 40 s | Stopped about 48 s after the loss, although the host had been back for 9 s |
| for good | Stopped about 50 s after the loss |

A speaker that runs dry reports `STOPPED`, transport status `OK`, position `0:00:00`,
and still names the song. That is indistinguishable from a person pressing stop. How
long the buffer lasts will vary with the file.

Containers: a process killed inside its container is restarted by `unless-stopped`.
`docker kill` counts as a deliberate stop and is not. `docker network disconnect` cuts
a container off in both directions, and `connect` restores it, published port included.

### Design Decisions

**DD-1 Saved state**: a new leaf module, `_store.py`, keeps two versioned JSON files in the folder named by `MCP_STATE_DIR`: `playlists.json` and `playing.json`. Compose sets it to a new `state` volume. Unset means memory only, as today, with a log line.
- **One writer thread** does all file work: temporary file in the same folder, flush to disk, rename. It notes the change number first, then copies the state, then writes. Every state change in the activity registry raises the number and wakes the writer (a counter only, no waiting), so endings by `say` or a bystander stop are written promptly too. A tool that must be sure waits until a write covering its change is done. An old snapshot can therefore never bring back something deleted.
- Callers wait only after releasing every lock. A tool that changes a playlist, or starts, stops, pauses, resumes or regroups music, returns after the write. If the write fails, the call still succeeds, with `saved: false` and the reason.
- An unreadable or newer-version file is renamed aside, logged, and the service starts without it. Entries in `playing.json` that name an unknown playlist or item are dropped or skipped.
- Freshness: memory is the source of truth while running; files are read once, at startup.
- Trade-off: every change rewrites a whole file, at most a few MB under DD-6's limits.

**DD-2 What an item saves**: an id, kind, title, tags, and its source: text plus speech file name, library path for a song, URL for anything external. A URL on our own audio host is recognized when added and saved as what it points to. Hosted URLs are rebuilt from the current address at load.
- Scheduling inside the worker stays by object identity. Ids serve only the saved play order.
- **Song URLs become stable**: the random id in `/m/<id>` becomes HMAC-SHA256 over the resolved path, cut to 128 bits, keyed with a random 32-byte secret in the state folder (mode 0600). Without this, a speaker that reconnects after a restart gets a 404 and the song dies. URLs stay unguessable, but no longer change at each restart. HMAC is symmetric, so no post-quantum concern.
- **Order at startup**: `SonosController.__init__` loads the state and registers its songs, then opens the audio port, then the tools are served. `MusicLibrary` gains a lookup from library path to file that needs neither the index nor the file, and still checks containment.
- A song whose file is gone stays in the playlist, shown as `available: false`, and is skipped when played.
- Missing speech is synthesized again under its saved file name, in the background after startup or just before it plays, never under the control lock. Changing `PIPER_VOICE` does not redo saved speech.

**DD-3 What is saved about playback**: one record per worker session: speaker UID and name, playlist name, play order as item ids, index, shuffle, the song last sent (source, URL, and the duration the speaker reported), position, `alive_at` (wall clock), an unsent pause (DD-5), and during speech the announcement's URL and the volumes (DD-8).
- **The writer reads each session's activity as it writes**: an ended one is left out, and one paused underneath any hold is saved as paused. So every way of ending music is covered, whichever code ended it, and a moved playlist is saved under its new speaker.
- Position and `alive_at` change only on a good reading of our own song, not during speech or a gap. They are written every 5 s, to `playing.json` only.
- Shutdown needs no step of its own: it ends no activity, and the saved position is at most about 5 s old. A test guards this.
- Native queues and radio are not saved. They live on the speaker and play on by themselves. Single songs and announcements are not resumed (operator).
- Trade-off: after a restart the service no longer knows it started a radio stream, so `resume` on radio paused before the restart may be refused. The error says to play it again.

**DD-4 Recovering music**: one mechanism for a restart and for a network drop. The music's activity gets a hold, `recovering`, of the non-speech kind the registry already has. While it is held nothing else sends for it. The playlist's own worker does the recovering.
- **How the worker acts through its own hold**: recovery is a separate step inside its wait. Under one hold of the control lock it checks that the activity has not ended, releases only its own token, then sends if `_is_current` allows, or goes straight to watching the song. A send that fails puts the hold back. It uses the saved speaker, not a lookup by name.
- **Calls that arrive during recovery**:
  - `resume` records that the music should play, clears an unsent pause, refreshes `alive_at` and sends nothing. This needs a new registry operation, since `unpause` ignores held music.
  - `next` and `previous` raise if the speaker cannot be reached. Otherwise the skip waits until the hold is released.
  - `say` keeps the music held without reading the speaker: `_note_position` must not judge recovering music as taken over. Recovery goes on after the speech.
  - A grouping call leaves the music alone, and recovery judges it by the groups it finds.
  - `playlist_status` answers from the saved name when the speaker is not known yet.
- **At startup**, sessions, activities (arrival number 0) and holds are created from the records before any tool is served. `stop`, `pause`, new music, grouping calls, announcements and playlist deletion therefore find this music like any other, and end, pause or hold it by the existing rules. If an announcement comes first, recovery waits for it.
- A speaker that is not known yet is looked up by UID, with rediscovery on the DD-5 schedule. `stop` and `pause` that name such a speaker match the saved name, so they work before it is found.
- **When the speaker answers**, the worker reads it outside the control lock, then reads once more and acts under one hold of it, after checking that its activity is still current. Any speech file on our own audio host counts as our speech. It uses raw reads: `coordinator_of` and `group_member_uids_of` hide failures and must not be used here.

| Record | The speaker | Action |
|---|---|---|
| any | `TRANSITIONING` | Read again, for up to 15 s, then treat as `PLAYING` |
| any | on the previous song while the next is pending | Send the next (or, if paused, wait) |
| playing | on our song, `PLAYING` | Follow it. Send nothing |
| playing | on our song, paused | Follow it as paused |
| playing | on our song or our speech, `STOPPED`, outage under 5 min | Play on, by the position rules |
| playing | same, outage of 5 min or more | End the session. The playlist stays saved |
| any | on our speech, `PLAYING` | Wait for it to end, then read again |
| paused | on our song, `PLAYING` | Unsent pause: pause it. Otherwise someone resumed it: follow it as playing |
| paused | on our song or our speech, not `PLAYING` | Follow it as paused at the saved position. `resume` continues it |
| any | on anything else, or following another speaker | End the session |

- The outage runs from `alive_at` to the moment the speaker answers. A clock that ran backwards counts as too long. A paused record waits up to 24 hours for its speaker.
- **Position rules**: play the same song from the last known position. Only if at most `STOPPED_EARLY_SECONDS` were left there, play the next item. A song that finished unseen during the gap is therefore partly heard again. (Amended in leg 3: tracking whether the audio host had sent the whole song was dropped. Clients cannot be told apart and buffered is not delivered, so it could skip unheard music.)
- **A command that never arrived**: the session knows the song last started and the one wanted next. A speaker still on the first while the second is pending gets the second.
- **A speaker can still run dry after contact returns** (probed: 8 s later). So for 60 s after a gap or a follow, one `STOPPED` on our song counts as running dry and is played on from the position last read. The replay does not open a new window. The rule needs more than `STOPPED_EARLY_SECONDS` left and a healthy status, so a natural end is still an end, and a new item or a skip closes the window.
- A gap is more than 5 s without a good reading, so a suspended process counts too. Time held for speech or grouping is not a gap.
- Trade-offs: a speaker plays up to about 50 s from its buffer unseen, so up to that much can be heard again after a gap that silenced it. Repeating is better than skipping. A person who presses stop during the outage or that 60 s window hears it start again once (accepted in the mission for restarts).
- Accepted: if a crash falls inside an announcement to several speakers, and the playlist's speaker is left following another, the playlist does not return. Groups are not rebuilt.
- **Crash loop guard**: a record recovered three times without the service then living for 60 s is dropped.
- If the song that was playing has been removed from its playlist, nothing resumes after a restart.

**DD-5 One meaning of "unreachable"**: a leaf module, `_reach.py`, sorts every failure from a speaker.

| Class | Signs | Response |
|---|---|---|
| Unreachable | Connection errors, timeouts, no route, no speakers found | Hold as `recovering`, retry |
| Refused | The speaker answered with an error (UPnP or HTTP) | As today |
| Taken over | The speaker answered and is on something else | Give up |

- **Worker**: an unreachable read or command starts DD-4 recovery. It retries after 1, 2, then every 5 s, until 5 minutes after the last good reading, then ends the playlist and logs why. A paused playlist waits 24 hours instead. Today a failed command skips the song, a failed lookup ends the playlist, and failed reads are retried forever.
- A command that timed out may have worked. Recovery reads the speaker first, so nothing is sent twice.
- **Announcements**: if the speaker is unreachable when music is noted before speech or given back after it, the announcement ends, leaves the line, and hands its music to recovery with the noted position. It does not loop. Playlists recover in their worker; a queue, stream or clip in one short-lived thread that makes the same check and then does the one remaining step. A failed read while waiting for speech to end is not the end of it.
- A volume that could not be put back stays noted, and recovery restores it.
- **Tool calls do not wait**: they fail with a message saying the speaker cannot be reached. A `stop` still ends the music inside the service, so at most the current song plays out. A `pause` stays in force, marked unsent, and the worker sends it when the speaker answers. `halt` itself sets the mark and the hold, so a worker whose next read succeeds cannot undo the pause. Today a failed `pause` is undone; that stays only for a refusal.
- Never wait or retry while holding the control lock.

**DD-6 Limits**: speech files move to their own `speech` volume, set by `SPEECH_DIR` and separate from the state folder, which the audio host must never serve.
- `SPEECH_CACHE_MB`, default 500 (about 3 hours of speech). Over it, the least recently used files go, checked at startup and after each synthesis. Files used by a saved playlist or a playback record, or used in the last hour, are kept.
- **Saved playlists can fill at most that limit**: adding speech beyond it is an error that says so. That makes the bound real: the limit, plus one hour of announcements.
- A cache hit refreshes the file's time. Finding, refreshing and deleting share one cache lock.
- Leftover `.part` files are removed at startup.
- At most 200 playlists, 2,000 items in each and 20,000 in all. Going over is an error naming the limit.
- Songs are served from where they are, so there are no staged files left to bound.

**DD-7 Health and self-recovery**: Docker restarts a process that exits, not one marked unhealthy, so the service must exit when it is broken.
- `/healthz` returns 503 with a short reason when the audio host does not answer a local request within 3 s, or one outermost hold of the control lock has lasted over 10 minutes. The probe neither blocks the event loop nor uses the tools' threads. A failing disk is reported but does not count as broken.
- A watchdog thread requests `/healthz` every 15 s with a 5 s timeout, which also catches a blocked event loop. After 4 failures in a row it logs every thread's stack and calls `os._exit`. It starts counting after the first answer of any kind.
- An unreachable speaker is never unhealthy: a network drop must not restart the service. Ten minutes leaves room for about 60 stacked 10 s timeouts in one call, and for loading a very long native queue.
- Not detected: a stuck discovery, or every tool thread being busy. Both have timeouts of their own.
- Restart after a container-engine restart relies on Docker's documented `unless-stopped` behavior and is not tested here. Docker Desktop is set to start at sign-in (checked 2026-12-23).

**DD-8 Restart during an announcement**: before the first command, the record is given the music's position, the announcement's URL and, for each speaker whose volume changes, the volume before and during. The write is requested but not awaited, since the control lock is held: a crash within those few milliseconds loses only this note.
- On startup a volume is put back only if the speaker is still at the speech level. A new announcement before that takes the noted volume as the original.

**DD-9 Test apparatus**: the test stack (ports 8444 and 8766) with its own volumes.
- Act: MCP calls over HTTPS; a signal sent inside the container to the service process; `docker network disconnect` and `connect` for a drop; SoCo from the host to act as the Sonos app.
- Observe: transport state, media URI, position, volume and groups through SoCo from the host, independent of the service; `playlist_get` and `playlist_status`; `docker inspect` for restart count and health.
- No test-only hooks. Not testable this way, so covered by unit tests: `stop` and `pause` during a drop, because the cut also separates the service from its HTTPS front.

### Upstream Items (Flight 2 debrief)
All are live in the current code; evidence is in the [flight log](flight-log.md).
- [x] One definition of unreachable → DD-5
- [x] Music that can be saved and continued → DD-2, DD-3. Only playlists, per the operator
- [x] Arrival number 0, saved stop and pause, shutdown, speech volume → DD-3, DD-4, DD-8
- [x] Limits and `.part` cleanup → DD-6
- [x] `shared-control` gaps: radio return, radio pause, a coordinator leaving → leg 5
- [x] Squawks 0017 and 0018 → leg 2
- [x] Second-computer check: dropped by the operator
- [x] Why Windows resets the WSL network: not pursued. DD-5 treats short drops as normal

### Prerequisites
- [x] Process restart, network cut and speaker behavior probed (above)
- [x] The test stack exists, its ports are free, and its volumes are separate from the live ones
- [x] Speakers may be used without asking first (operator, 2026-12-23). Restore groups and volumes afterwards
- [x] The test stack's seed address answers (check at the start of leg 5)

---

## In-Flight

### Technical Approach
Two new leaf modules (`_store.py`, `_reach.py`) carry file handling and failure
classes. Recovery is one mechanism built on the registry's existing holds: leg 3 builds
it for network drops, and leg 4 feeds it from saved records. The locking rules in
CLAUDE.md hold throughout.

### Legs

> **Note:** These are tentative suggestions, not commitments. Legs are planned and created one at a time as the flight progresses. This list will evolve based on discoveries during implementation.

- [x] `saved-playlists` - DD-1, DD-2: store, item ids, stable song URLs, startup order, volumes, the clearer "already exists" error
- [x] `limits-and-health` - DD-6, DD-7, and squawks 0017 and 0018
- [x] `network-drops` - DD-4, DD-5: failure classes and the recovery mechanism, tested with a fake speaker that drops reads and commands
- [x] `resume-after-restart` - DD-3, DD-8, and DD-4 at startup
- [x] `hardware-verification` - DD-9: both behavior tests on real speakers, fixes, version 1.3.0

Each leg carries its own tests and its README, `.env.example`, CLAUDE.md and
agent-prompt updates. They run in order. Five legs, because the Flight 2 debrief found
state-machine legs too large.

---

## Post-Flight

### Verification
- The unit suite passes. It covers every row of the DD-4 and DD-5 tables, and each call that can arrive during recovery, before and after the speaker is found.
- `/mission-control:behavior-test restart-recovery` passes.
- `/mission-control:behavior-test shared-control` passes, with its three new steps.
- Updating the live service is a separate step that needs the operator's go-ahead. Its current playlists exist only in memory and must be rebuilt that one last time.
