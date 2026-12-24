# Flight Log: Durability

**Flight**: [Durability](flight.md)

## Reconnaissance Report
Source: [Flight 2 debrief](../02-shared-control/flight-debrief.md), action items. Checked 2026-12-23.

| Item | Classification | Evidence | Recommendation |
|---|---|---|---|
| Definition of "unreachable" | confirmed-live | `playlists.py:_worker` skips the song on any command error and ends on a failed lookup; `_watch_item` retries failed reads forever; `controller.py:_give_back` ends the music on any error | DD-5 |
| Music in a form that can be saved | confirmed-live | `playlists.py:PlaybackSession.scheduled_ids` holds `id()` values; `audio_host.py:register` makes a random id at each start | DD-2, DD-3 |
| Arrival number 0, saved stop and pause, shutdown, speech volume | confirmed-live | Nothing is written to disk; `controller.py:_restore_volume` runs only in the process that spoke | DD-3, DD-4, DD-8 |
| Speech cache limit, `.part` cleanup, playlist limits | confirmed-live | `tts.py:synthesize` only adds files; `playlists.py:create` has no limit | DD-6 |
| Second-computer check | needs-human-recheck | Cannot be verified from the repo | Dropped by the operator |
| `shared-control` gaps | confirmed-live | No step covers radio or a coordinator leaving | Leg 5 |
| WSL network resets | needs-human-recheck | Cannot be verified from the repo | Not pursued; DD-5 tolerates them |
| Squawk 0017 | confirmed-live | `controller.py:group` joins directly, without `_join` | Leg 2 |
| Squawk 0018 | confirmed-live | Status `open` | Leg 2 |

## Leg Progress

### Leg 1 `saved-playlists` (landed)

**Outcome**: playlists are saved in `MCP_STATE_DIR` by one writer thread (`mcp_sonos/_store.py`), loaded and their songs registered before the audio port opens, with stable song URLs, item ids, `available: false`, speech made again, and `saved: false` on a failed or slow write. Compose has `state` and `speech` volumes.

**Deviations**
- The refusal of a state folder inside the speech folder is in `SonosController.__init__` (a `StartupError`, raised before anything is created in the state folder), not in `AudioHost`.
- Existing tests that added URLs naming no file on our own audio host, to force the worker engine, now create the file, since such URLs are refused.
- A placeholder URL is replaced by the real one if the file turns out to be reachable again.

**Verification** (`tests/test_saved_state.py` unless noted)
| Criterion | How |
|---|---|
| Round trip, address change, own-host URLs | every-kind round trip through `SonosController`; remove/clear/delete; unknown own URL refused |
| Waits for the write; `saved: false` | failing, blocked and stuck writes; every changing tool through an MCP client |
| One writer, no lock held | change arriving during a write; control lock held while both waits finish |
| Bad files | corrupt, newer, unreadable, wrong shape set aside; bad entries copied aside; nothing written when preserving fails |
| No or unusable state folder | unset (one log line), folder that is a file |
| Secret and URLs | same URL twice, new one after replacing the secret, mode and length, not logged |
| Port closed while loading | real `AudioHost.start`, connect attempted during the load, `HEAD` afterwards |
| Missing song or folder; worker | missing file, link leaving the folder, renamed folder; worker passes over both ways; all unavailable ends |
| Speech | made again under a saved name; speech track that cannot be; failure skips the item, no lock held |
| State folder not served | `SPEECH_DIR` equal to and above it; `main()` exits with the message |
| Existing name | error names the four tools |
| Compose and image | `docker compose config --quiet`; `docker build -t mcp-sonos-leg-check .`, checked owner and modes of `/data/state` (700) and `/data/speech`, then removed the image |
| Docs | README, `.env.example`, CLAUDE.md, `playlists.py` docstring, `server.py` comment |

Full suite: 639 passed. Not tried against speakers or a running stack.

**Files**: `mcp_sonos/_store.py` (new), `playlists.py`, `controller.py`, `audio_host.py`, `library.py`, `tts.py`, `server.py`; `tests/test_saved_state.py` (new), `conftest.py`, `test_concurrency.py`, `test_http_server.py`, `test_playlist_library.py`, `test_playlist_targeting_controller.py`, `test_playlist_voice_items.py`; `Dockerfile`, `compose.yaml`, `.env.example`, `README.md`, `CLAUDE.md`; this log and the leg file.

### Leg 2 `limits-and-health` (landed)

**Outcome**: speech is size-limited with safe pruning (`mcp_sonos/_speech.py`), saved playlists have count and speech limits, `/healthz` reports a stuck control lock or a silent audio host and a watchdog exits on repeated failure (`mcp_sonos/_health.py`), the state folder is tidied, and squawks 0017 and 0018 have their fixes (status `in-progress`).

**Deviations**
- The watchdog's last message is written straight to stderr, not through `logging`, so nothing can block the exit.
- An empty speech file now counts as absent, also for a URL naming it (tests that created empty files write bytes).

**Verification**
| Criterion | How |
|---|---|
| Least recently used pruning, cache hit | set file times (`test_limits.py`) |
| Lock between finding and deleting, not held in synthesis | prune started while a refresh is held; fake voice checks the lock |
| Use by serving, adding a speech URL, the worker | real audio port; `_playable` on a speech track |
| Startup prune and `.part`, only when all loaded | two controllers, then a broken state file |
| Speech limit | one new file on refusal; none at the limit; shared files counted once; lowered limit; `replace` credit |
| Count limits, over-limit file, concurrent adds | every way of adding; two adds past a barrier |
| State folder | leftover temporaries, 5 newest copies by name |
| Invalid setting | several bad values |
| `/healthz` | tool limiter exhausted; dead and silent audio host; nested long hold; 503 body (`test_health.py`) |
| Watchdog | injected sleep, request and exit; a real uvicorn server with its loop blocked; `die` |
| Unreachable speakers | discovery raising is never called by the health check |
| Squawks | `group` case added to the refused-join test; name search over the tree finds nothing |
| Docs, Compose | README, `.env.example`, CLAUDE.md, tool descriptions; `docker compose config --quiet` |

Full suite: 665 passed. Not tried against speakers, a running stack or a container.

**Files**: `mcp_sonos/_speech.py`, `_health.py` (new), `_coordination.py`, `_store.py`, `playlists.py`, `controller.py`, `audio_host.py`, `tts.py`, `server.py`; `tests/test_limits.py`, `test_health.py` (new), `test_announcements.py`, `test_concurrency.py`, `test_http_server.py`; `compose.yaml`, `.env.example`, `README.md`, `CLAUDE.md`; squawks 0017 and 0018, `sorties/01-dj-voice-segments/legs/02-hardware-dj-run.md`; this log and the leg file.

### Leg 3 `network-drops` (landed)

**Outcome**: a speaker that cannot be reached has its music held as `recovering` (`mcp_sonos/_reach.py`, a `recover` hold in the registry). The playlist worker recovers its own by the DD-4 table; a queue, stream or clip gets one short-lived thread. Stop, pause, resume, skips, announcements and grouping behave as the leg lists. No contact with speakers: fake speaker and fake clock only.

**Deviations**
- For a clip the recovery thread sends the replay or the queue return itself, not only releasing the hold: with the speaker still on the speech, the clip watcher would take it for a takeover. The watcher finishes nothing once the activity has ended, and waits for the control lock before acting on "something else".
- `NoSpeakersFound` moved to `_reach.py` (still importable from `speakers`); the public wrapper lets it through unchanged.
- `seek_quietly` raises an unreachable failure.
- "New music that fails leaves the recovering music" needs a read before the new activity is registered (`_Request.start`, `PlaylistManager.play`).
- `resume` of recovering music answers `{"coordinator": <asked name>, "recovering": true}` without reading the speaker.
- With several names, the message says "one of the speakers ...".
- A native queue started elsewhere, not yet tracked, on a speaker that cannot be read before speech is left untracked; the speech itself fails.
- Existing tests: two that gated the worker's name lookup now gate the playability check, and the discovery count in one is one lower, since the worker no longer looks up names.

**Verification** (`tests/test_drops.py` unless noted)
| Criterion | How |
|---|---|
| Failure classes | `tests/test_reach.py`, real exception objects |
| Message names the speaker | reads, volume, pause, status, group |
| Worker recovers, skips nothing | start, natural advance, skip, back, stop dropped; gap with no failed read |
| DD-4 rows | playing, paused, TRANSITIONING, stopped, previous song (playing and paused), our speech, resumed from outside, something else, follower; lost answer not sent twice |
| Position and run-dry window | left at most 5 s, more, unknown duration; one and two STOPPED, natural end, skip closes it |
| Timeouts and retries | 1, 2, 5, 5; 299 and 301 s, backwards clock, paused 1 h and 24 h; no wait under the control lock; ending the activity wakes the wait |
| Calls during recovery | stop, pause (unsent and refused), resume, next/previous, new music, delete, say, group, status; before and after the speaker answers where both differ |
| Announcements | note and give-back fail for playlist, queue, stream, clip; second say not delayed; volumes (changed one left, follower's kept); failed read in the wait; pause/stop during a failing give-back |
| Lock rule | every test asserts no command without the control lock and no retry wait under it |
| Registry operations | `tests/test_activity.py` |
| Docs | CLAUDE.md "Recovery"; README known limits and agent prompt |

Full suite 762 passed; `tests/test_drops.py` 25 times in a row (72 tests), then 8 times with all 75 (one flake seen earlier led to reading the clock once in the gap check); `docker compose config --quiet` exit 0.

**Files**: `mcp_sonos/_reach.py` (new), `_activity.py`, `_coordination.py`, `controller.py`, `playlists.py`, `speakers.py`; `tests/test_drops.py` and `tests/test_reach.py` (new), `tests/_fakes.py`, `test_activity.py`, `test_concurrency.py`, `test_precedence.py`; `CLAUDE.md`, `README.md`; this log and the leg.

**For leg 4**: a session starting in recovery needs `session.speaker` (look it up in `_recover` and `_worker`, which use `session.home or session.speaker`), `session.started` set to the song last sent, `session.seen` = (position, duration) in seconds, `session.good` = `alive_at` (the clock is `time.time`), `activity.unsent_pause`, `paused=True` on `activities.start` for a paused record, and `PlaylistManager.recover(activity)` before the thread starts.

### Leg 4 `resume-after-restart` (landed)

**Outcome**: worker sessions and the volumes changed for speech are saved in `playing.json` and recovered by the next start with leg 3's recovery; only `server.main()` starts it. Version 1.3.0.

**Deviations and choices**
- The placeholder speaker, the record validators and the volume table are in a new leaf, `mcp_sonos/_resume.py`; records are built and restored in `playlists.py`.
- `resume` of a paused speaker the service knows nothing about now raises `PlaybackError` saying to play radio again, when the speaker refuses (DD-3).
- With discovery finding nobody at all, `say` and new music on restored music fail with `NoSpeakersFound` rather than `SpeakerUnreachable`.
- `say(["all"])` now reads and notes volumes before ungrouping.
- Existing tests changed: `test_http_server.py`, the fake controller and the order of `main()` gained `resume_playback`.
- `tests/test_resume.py` makes `fsync` a no-op: in a full run the real one slowed these tests.

**Verification** (`tests/test_resume.py`)
| Criterion | How |
|---|---|
| 1 record | contents test; no record after each of 11 ways of ending; paused saved as paused |
| 2 change numbers | every registry mutator reports; failed write gives `saved: false` |
| 3 position | saved after 5 s without rewriting `playlists.json`; not moved by foreign audio |
| 4 crash after stop | folder copied as `stop` returns, reachable and unreachable; song named before it is sent |
| 5, 6 before found | status, pause, resume, next, four ways of ending, three audio calls; found by UID under a new name and address; rare lookups after 5 min |
| 7 DD-4 rows | one test per row from a saved record |
| 8 ages | 299, 301, -60 s, paused 23 and 25 h; outage counted to the answer |
| 9 order | shuffle, start index, removal and append |
| 10 bad records | unknown playlist, nonsense, gone song; damage kept aside only for malformed ones |
| 11 crash loop | dropped on the fourth start; count cleared; nothing resumed if it cannot be saved |
| 12, 13 volumes | noted before the first command; put back with and without music, left if changed; waits for speech; new speech takes the noted original |
| 14 SIGTERM | real `server.main()` child on loopback, scan and SSDP replaced |
| 15 old folder | no `playing.json` |
| 16 docs | README "What survives a restart", limits, changes, agent prompt; CLAUDE.md "Saved playback" |

Full suite 836 passed (about 90 s); `tests/test_resume.py` 20 times in a row without a failure; `docker compose config --quiet` exit 0. No image built, no container or speaker touched.

**Files**: `mcp_sonos/_resume.py` (new), `_store.py`, `_activity.py`, `controller.py`, `playlists.py`, `server.py`, `__init__.py`; `tests/test_resume.py` (new), `tests/test_http_server.py`, `test_version.py`; `README.md`, `CLAUDE.md`; this log and the leg.

### Leg 5 `hardware-verification` (completed)

- **Runs**: `restart-recovery` 2026-12-24-03-40-47 (aborted for a fix), 2026-12-24-04-24-06 (15 of 15), 2026-12-24-05-16-04 (seven checkpoints repeated on the final build). `shared-control` 2026-12-24-04-58-50 (13 of 14, one inconclusive), 2026-12-24-05-16-04 (six checkpoints repeated). Logs are under `tests/behavior/`.
- **Seed address**: no separate check; every run reached all five speakers from the container.
- **Not repeated on the final build**: `restart-recovery` 3, 4, 6, 8, 11 to 14 and `shared-control` 2, 3, 5 to 7, 11 to 13. After those passed, only the connect retry was added.
- **Not tested**: a restart of the container engine or the PC (operator's choice: kill and restart the container instead).
- **After the runs**: groups and volumes restored; test stack stopped, volumes kept; the live stack was not restarted.
- **Final suite**: 902 passed.

### Review of legs 1-4: fixes

| Found | Fixed | Test |
|---|---|---|
| `resume` during recovery was lost, and a paused stream was not loaded again | Remembered until carried out: `unsent_resume` (playlists, saved in the record), a recovery step (queue, stream, clip). `pause` and `stop` withdraw it | `test_drops.py`: four kinds, with and without a later pause; a `play` or send that fails; `test_resume.py`: across a restart |
| Recovery sent a command again when only its answer was lost | Not sent if the speaker already plays it | queue, stream, clip |
| A noted position could start a later song part-way, or seek a playing speaker back | Tied to its item (`session.resume`), dropped on outside resume, new item and skip; a followed song is only sought forward | outside resume then next song; behind and ahead |
| Recovery could discover speakers under the control lock | Speakers for owed volumes are looked up before it | lock-checking discovery fake |
| Startup volume restore could undo a new `say`'s volume | Checks the entry and writes under the control lock | re-noted entry |
| A refused `pause` of held music left it paused | `ActivityRegistry.undo_pause` | playing, and with a resume pending |
| Tests left workers and state writers running; the `ctl` fixture made every `time.sleep` return at once, so workers spun (the cause of the slow `test_resume.py` and full run) | An autouse fixture in `conftest.py` ends what a test started; the fixture now replaces only the controller's `time` | checked with a thread-counting plugin: only the app's audio host is left |

Round 2, queue, clip and stream recovery (tests in `test_drops.py`, each failing without its fix):

| Found | Fixed | Test |
|---|---|---|
| With the play command arrived and its answer lost, the queue or clip stayed at the track's start and the play mode unrestored | The play mode is set and the position sought forward; also for a clip's queue return | queue, clip, queue return |
| A `resume` then `pause` during one outage marked the music displaced, so the next `resume` reloaded an old place | A dropped resume step sets no `displaced` | queue, clip |
| A `say` before recovery left the speaker on the speech, and `resume` replayed the announcement | A speaker on our speech gets the music loaded again, with or without a recovery step | queue, stream, clip |

Round 3 (tests in `test_drops.py`, each failing without its fix):

| Found | Fixed | Test |
|---|---|---|
| Recovery set the play mode and sought on playback it had not sent: a clip with its queue still noted took any return to that queue for its own, and a resume step that had sent nothing was treated as a lost answer | Only the queue return itself (`step.returns`) counts as returned; a resume step that had not reloaded is dropped | clip replay, clip resume, queue resume, each with the queue started in the app |
| After a stale first read, the second read gave only the URI, so position and duration came from the song before | The whole track is read again; if it is ours, the poll is discarded and the next one reads in order, so a song ending just then gives no position 0 | still playing, just ended |

Round 3 runs: full suite 883 passed; `test_drops.py` with `test_resume.py` 20 times (four side by side): no failure but `test_sigterm_leaves_the_music_saved_as_playing`, which fails when two runs overlap because both pick the same free audio port; it passes run alone.

After round 2: full suite 869 passed; `test_drops.py` with `test_resume.py` repeated with the later fixes (below).

Round 1: full suite 858 passed in about 48 s (before: about 90 s); `test_drops.py` and `test_resume.py` 20 times in a row without a failure. No speaker or container touched.

### Hardware findings (leg 05)

- **A finished song was played again** after a half-second network drop. A poll read the transport state first and the track second; the song ended between them, giving `PLAYING` with position 0:00:00. The next `STOPPED` reads then looked early: inside the 60 s window the song was replayed; outside it the playlist would have ended (also possible in 1.2.0).
- **Fix**: the track is read before the state in the worker's poll, `_note_position` and `_queue_position`. A foreign URI in a `PLAYING` poll is read a second time, after the state, before it counts as a takeover. `_look` is unchanged: its callers use no position.
- **Verification** (`tests/test_drops.py`, failing with the old order): the song ends between the reads, inside and outside the window, and during `say`'s position note; each moves on. Repeated on hardware: see Leg 5.
- **A replacing `playlist_play` ended silently.** The new worker's first `play_uri` was lost in a drop; the speaker came back still playing the old song, which recovery judged a takeover.
- **Fix**: the track and transport URIs are noted before the first command. A first song never sent goes to a speaker still on exactly those, in any state; anything else is a takeover as before. An unreadable note, and a session restored after a restart, are judged as before. Giving music up as taken over now logs a warning, in the worker and the helper thread.
- **Helper thread** (queue, stream, clip): no change. A lost restart step leaves the speaker on the speech or on the music it noted, both of which it already counts as its own.
- **Limit**: if the speaker is already out of reach when the note is read and still is at the send, a speaker found playing its old song is still taken as a takeover.
- **Verification** (`tests/test_drops.py`): old song playing, paused and stopped; a real takeover; the drop at the note's read, short and lasting into the send.
- After these fixes: full suite 878 passed; `test_drops.py` with `test_resume.py` 20 times in a row without a failure.
- **One stalled request made the position stale** (formal speaker run): a sub-second network blip hangs the request that hits it until the connect timeout (10 s). A song ended naturally in such a stall and its last 6 s were played again; a position saved at a stop was 11 s old.
- **Fix**: connecting is limited to 3 s, the answer keeps 10 s (`REQUEST_TIMEOUT = (3, 10)`; SoCo 0.33.2 only passes the value on to `requests`). A `STOPPED` on our song at most 20 s after the last `PLAYING` reading, with position plus elapsed time within 5 s of the end, is the natural end, in the poll and in recovery. Longer gaps and restored records are unchanged.
- **Accepted**: a person's stop near the end in such a gap counts as the end.
- **Verification** (`tests/test_drops.py`): the replayed case, inside and outside the 60 s window; a gap over 20 s; a mid-song stop; the timeouts. Repeated on hardware: see Leg 5.
- **False "cannot be reached"** (shared-control run): this host loses its connection for a fraction of a second every few minutes. `play_file` twice failed though its song played on (only a later read could not connect), and a next song was 10 s late.
- **Fix**: an action whose connection was never made is sent once more after 0.3 s (`Service.send_command`, wrapped in `_coordination.py`; `_reach.never_connected` decides). Nothing that may have arrived is repeated. An unplugged speaker costs about 6.3 s per call.
- **Time-based rules**: a retried read is about 3.3 s late. That stays under `GAP_SECONDS` for one retry, and within the 5 s tolerance of the natural-end rule when the position was read before the delay. Verification counts reads; `_sync_view` and the grouping confirmation accept a late good read.
- **Verification** (`tests/test_reach.py`, fake `requests.post` and local sockets). Repeated on hardware: see Leg 5.

## Flight Director Notes
- Design review round 1 (2026-12-23): needs rework. The recovery design (DD-3, DD-4, DD-5, DD-8) was replaced: music awaiting recovery is now a held activity that every call can see, one mechanism serves restarts and network drops, and one writer derives what it saves from the live activities. Limits became a real bound. Legs went from four to five.
- Design review round 2 (2026-12-23): approve with changes. All ten findings and the two that needed text were added to DD-1, DD-3, DD-4, DD-5 and Verification. No third round, per the reviewer.
- Leg 1 `saved-playlists`: high risk (first saved format, startup order, changed item interface), so its design is checked by the Developer first.
- Leg 2 `limits-and-health`: high risk (deletes files, and the service can end itself), so its design is checked first.
- Leg 3 `network-drops`: high risk (new state in the activity registry, changes to every path that ends music), so its design is checked first.
- Leg 3 design check: 18 findings, 16 accepted. The other two concerned tracking whether a song was sent in full; that idea was dropped instead (DD-4 amended), since it could skip unheard music, and hearing a part twice is the agreed preference.
- Leg 4 `resume-after-restart`: high risk (saved format, startup order, music that starts by itself), so its design is checked first.
- Leg 4 design check: 19 findings, all answered. Two were solved more simply than proposed: one kind of flushed write instead of two, and a record whose song was removed from its playlist is dropped instead of rebuilt.
- Review rounds 2 and 3 (2026-12-24): each confirmed the earlier fixes and found small new gaps in the recovery of queues, clips and streams; all fixed. Round 3 ended with nothing open.
- Leg 5 `hardware-verification`: a trial run by the Flight Director before the formal runs, to find defects cheaply. It found two, the formal runs three more (a stalled request, a false error, a late next song), with two causes. Each fix was reviewed on its own as a small diff. That is beyond three rounds, but each was a new finding, not a repeat.
- `restart-recovery` row 3 now measures from the container's stop, not from the speaker's silence: the first formal run failed it by 1 s, because the service cannot see what the speaker plays from its buffer. Hearing up to about a minute again after a long outage is the accepted cost of never skipping music.
- Accepted from the last review: the one connect retry can also run inside a topology poll, so an unplugged speaker can hold the topology lock for about 6 s (10 s before this flight).
- Squawks 0019 and 0020 logged from this leg.
