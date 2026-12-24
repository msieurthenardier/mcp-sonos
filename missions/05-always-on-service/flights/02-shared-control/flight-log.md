# Flight Log: Shared Control

**Flight**: [Shared Control](flight.md)

## Reconnaissance
Checked against `main` at 1.1.0, 2026-12-23.

| Item | Classification | Evidence | Recommendation |
|---|---|---|---|
| Squawk 0011, unpinned dependencies | confirmed-live | `Dockerfile` — "RUN pip install"; image has fastmcp 4.2.11 and soco 0.33.2, venv 4.1.0 and 0.31.1 | Leg 1 |
| Squawk 0012, announcement starts an old queue | confirmed-live | `controller.py:_with_queue_resume`; live, Dining Room follows a stopped group and reports `PLAYING` | Leg 4 |
| Known Issue 1, false `SoCoSlaveException` | confirmed-live | `controller.py:resume`, `next_track`, `previous_track` call the coordinator directly | Leg 2 |
| Known Issue 2, single-threaded audio host | already-satisfied | `audio_host.py` uses `ThreadingHTTPServer` | Retired by Sortie 02 |
| Test stack beside the live one | confirmed-live | `docker compose -p mcp-sonos-test config` publishes 8443 and 8765 | Leg 1 |
| Authenticated second-device check | confirmed-live | Flight 1 debrief, open criterion | Leg 6 |

Found while planning, by simulation against `PlaylistManager`: during a library playlist, `stop` stops the song and the worker starts the next; `next_track` raises; an announcement ends the playlist. All in legs 2 and 3.

## Leg Progress

### Leg 1: pinned-builds-and-test-stack — landed (2026-12-23)

(Entry written while blocked on the venv; `.venv` was updated afterwards.)

**Blocked**: PID 187974 (`.venv/bin/python -m mcp_sonos.server`, started 2026-12-22 by another Claude Code session, audio host on port 8000) runs from `.venv`. As the leg directs, `.venv` was not changed (still fastmcp 4.1.0, soco 0.31.1). To finish, once that session is closed:

```bash
uv pip sync --python .venv/bin/python requirements-dev.lock
uv pip install --python .venv/bin/python --no-deps -e .
timeout 120 .venv/bin/python -m pytest -q
```

Then tick the two open criteria, set squawk 0011 to `completed`, and set the leg to landed.

**Verified**
- Locks: all 75 third-party packages in the live `pip freeze` are in `requirements.lock` at the same version; the header states the regeneration command. No difference between the two locks' shared pins.
- Image: built with `--require-hashes`; `pip freeze` in the test container matches the lock (only the `win32` and `emscripten` entries are absent) and equals the live freeze; `pip check` clean. After a content change in `mcp_sonos/` the dependency layer was `CACHED`. A plain `touch` proves nothing (BuildKit ignores mtime), so a comment was appended and then removed.
- Drift test: on a copy of `pyproject.toml`, `soco>=0.99` and an unlocked dependency each fail `tests/test_lock_files.py`.
- Compose: rendered config identical to `main` with the port variables unset; with 8444/8766 only the two published ports, the audio target port and `AUDIO_PORT` differ.
- `.env.test`: ignored (`git check-ignore`); created from `.env` plus ports and seed.
- Test stack: healthy beside the live one; over `https://HOST_IP:8444/mcp` with its own root (`certs/test-root.crt`, differs from the live root) 38 tools and 5 speakers; wrong token 401; TLS 1.2 refused, 1.3 accepted; `:8766/` 404. The seed answers on port 1400. Stopped with `down`; volumes kept.
- Live stack: same container IDs and start times before and after. Only `list_speakers` touched speakers.
- Suite: 376 passed in a scratch venv synced from `requirements-dev.lock` with the package editable (not in `.venv`).
- `pip-audit -r requirements.lock --require-hashes --disable-pip`: no known vulnerabilities.

**Files**: `requirements.lock`, `requirements-dev.lock`, `requirements-build.in` (new, puts hatchling in the lock), `tests/test_lock_files.py` (new), `.env.test.example` (new), `Dockerfile`, `.dockerignore`, `compose.yaml`, `.gitignore`, `.env.example`, `README.md`, `CLAUDE.md`, `squawks/0011-unpinned-image-dependencies.md`, this log and the leg file. Untracked, local: `.env.test`, `certs/test-root.crt`.

### Leg 2: one-at-a-time — landed (2026-12-23)

**Done**: control, topology and discovery locks; every regroup and command under the control lock; stale-view recovery without discovery; worker joins replaced by a session check; atomic playlist replace; `ungroup`/`dissolve_all_groups` report failures; SoCo timeout 10 s.

**Verified** (fakes and one real `ZoneGroupState`; no speakers or containers; live containers unchanged), in `tests/test_concurrency.py` unless named:
- Commands under the lock: `test_every_command_is_sent_under_the_control_lock` (all 14 command kinds).
- Never under it: `test_discovery_synthesis_and_waits_happen_without_the_lock`; no thread join remains in `playlists.py`.
- Polls serialized: `test_real_zone_group_state_serializes_polls_and_cache_clears`, `test_no_cache_clear_between_a_sync_and_its_read`.
- Slow speaker: `test_blocked_command_does_not_block_reads_or_volume`.
- Overlapping regroups: `test_overlapping_regroups_never_interleave` (5 pairs, both orders).
- Stale view, refusal, moved speaker: the `test_transport_*` and `*_follows_a_speaker_that_moved` tests; replaced workers: the `test_replaced_worker_*` tests.
- Ungroup failures, discovery (3 tests), atomic replace (2 tests), timeout: tests of those names.
- Docs: CLAUDE.md "Locks"; README limits and error handling; tool descriptions in `server.py`.
- Full suite 426 passed; the 50 new tests passed 24 of 24 repeated runs. Scratch venv with `PYTHONPATH`; `.venv` untouched.

**Behavior a caller notices**
- `resume`, `next_track`, `previous_track` and the playlist skips raise when the speaker refuses. `pause` and `stop` still ignore a refusal, but raise `GroupingError` if stale-view recovery fails.
- `ungroup` and `dissolve_all_groups` raise `GroupingError` naming failed speakers (dissolve tries all first).
- `group` with an unknown member now fails before anything moves.
- `playlist_from_page` no longer leaves an empty or emptied playlist behind on failure.
- `say` recovers by resyncing, not rediscovering; a second failure is `GroupingError`, not `SoCoSlaveException`.

**Adapted tests** (replaced behavior): rediscover-and-retry became resync-and-retry (`test_say_coordinator`, `test_discovery`, `test_playlist_stale_coord_retry`, `test_queue_path`), so `NoSpeakersFound` can no longer come from a retry; "next swallows errors" now expects the error; the eviction test checks the worker is retired instead of dead. `_fakes.py` gained polling through the topology lock, a command guard, `play()`.

**Removed**: `mcp_sonos/_retry.py` and the `invalidate_speakers_cache` parameter of `PlaylistManager` (no users left).

**Files**: `mcp_sonos/_coordination.py` (new), `controller.py`, `playlists.py`, `server.py`, `_retry.py` (deleted); `tests/test_concurrency.py` (new), `_fakes.py`, `test_discovery.py`, `test_playlist_stale_coord_retry.py`, `test_queue_path.py`, `test_say_coordinator.py`; `CLAUDE.md`, `README.md`; this log and the leg file.

### Leg 3: stop-means-stop (landed, 2026-12-23)

Design check: no high-severity problem. Implemented against fakes only; no speaker or container was touched. Full suite 516 passed; `tests/test_precedence.py` and `tests/test_concurrency.py` passed 24 of 24 parallel runs after the last code change.

Verification by criterion:
1. Pure leaf and DD-3 state changes: `tests/test_activity.py` (import check, every transition incl. `held`).
2. Remembered stop/pause: claims in the registry; queue-return tests in both files, incl. a queue started elsewhere.
3. Overlaps: all ordered pairs of `play_url`/`play_stream`/`playlist_play`, newer arriving while older groups, and older reaching the lock last; every call type during a settling stream.
4. Stop on a worker playlist: both tools, coordinator and follower; stop while starting and while a page loads; later music plays.
5. Paused playlist: mid-song, between songs, delete, resume by replay.
6. Clips: stop/pause during `play_url` and `say`; `say(["all"])` final ungroup; second clip inherits the queue return.
7. Verified stop/pause: still playing raises after one retry; already stopped succeeds; refused pause names `stop`.
8. next/previous/resume: worker moves, `signaled`, error during an announcement.
9. Side effects: bystander stop, `group`, `partymode`, member updates, announcement ended by grouping.
10. DD-9: early stops end; last 5 s, unknown duration, refused file and never-seen-playing move on; paused then stopped ends.
11. Docs: CLAUDE.md, README (incl. agent prompt), tool descriptions. One existing test adapted (`test_queue_resume.py`, wait stub signature).

Decisions (medium/low points from the design check):
- An announcement is not cancelled by `stop`, but music that arrived after it and before it starts interrupts it. Running it (DD-4's "waiting announcements are not cancelled") would destroy newer music until leg 4 returns music afterwards.
- `play_url`/`say` cut off after starting also report `replaced`/`interrupted`. A call replaced before grouping has no group fields.
- A failed `pause` restores the activity's state. A failed `stop` leaves it ended.
- `playlist_from_page` takes its arrival number before fetching. `playlist_play` checks name and index before claiming, so a bad call replaces nothing.
- The pending queue return moved into the registry, so a second clip inherits the first one's (today it lost the queue).
- The worker re-reads under the control lock before taking `PLAYING` for an app resume: `pause` marks the activity before its command.
- A missing transport status counts as healthy (DD-9).

Unverified on hardware: whether ungrouping a coordinator that has followers stops it (DD-9 would then end its playlist, though DD-3 keeps the activity); real `pause` refusals on streams.

### Leg 4: play-now (landed, 2026-12-23)

Fakes only; no speaker or container was touched. Full suite 546 passed in 16 s; the four thread-test files passed 24 of 24 parallel runs.

Verification by criterion (`tests/test_play_now.py` unless named):
1. Returning once playing: plays, refused, stopped, short, slow, replaced; no waits under the lock. `play_file` passes the song's duration.
2. Background return and squawk 0012: `test_queue_resume.py`, watcher tests, follower with a leftover queue (`say` and `play_url`), leftover queue under other music.
3. Paused stream reloads, both pause outcomes; someone else's audio gets a bare play.
4. Re-homing: `ungroup` and `group`, playlist continues with its next song, stream moves, no heir ends, follower leaving changes nothing, worker held mid-regroup.
5. Followers first for all three; music stays.
6. App regroup then `stop`; a speaker not yet grouped still wins.
7. Two syntheses of one text at once.
8. Docs updated, incl. behavior test step 8.

Adapted because they pinned blocking or the old snapshot: `test_queue_resume.py` (two `play_url` tests merged into one; resume now happens at clip end; worker case uses an activity), `test_precedence.py` (`play_url` clip cases), `test_play_file.py` (stub signature), two `has_active_session` assertions (method removed). Fakes now model `CurrentURI` and a playing coordinator leaving.

Choices:
- `_with_queue_resume` became `_start_clip` and `_finish_clip`, shared by `say` and the watcher.
- A refused clip still hands the queue back.
- The watcher treats another URI playing as a takeover and gives nothing back; a pause from the Sonos app still counts as the clip ending, as before.
- A clip's pending queue return is dropped when its music moves: the queue stays with the old coordinator.
- Grouping calls wait 0.5 s before judging where playing music went.

Unverified on hardware: the URIs a speaker reports back (clip, `x-rincon-mp3radio`, queue); whether 0.5 s is enough for the new coordinator to show `PLAYING`. Not covered: a grouping call during a stream's settle does not redirect the starting commands.

### Leg 5: announcements (landed, 2026-12-23)

Design check: no high-severity problem. No speakers, containers or live stack used.

**Built**: `_line.py` (the line: tickets, overlap, 8 max, widen at turn start); `say` hands the speech to `announce/*` threads and waits 60 s; hold tokens, `end_reason`, `done`, `displaced`, `resume_at` on activities; position noted and music held before the first disturbing command; give-back for playlist, clip, stream and native queue; `["all"]` returns each coordinator's music alone. Removed the interim rule (`_claim_say`, `_say_turn`, the MUSIC cancel), `SAY_REQUEST` and the registry's queue returns (a clip's return now lives in its activity's data). Version 1.2.0; README, tool descriptions, agent prompt, CLAUDE.md.

**Medium and low points settled**
- `say` itself waits `SAY_WAIT_SECONDS`; errors before that propagate to the caller, later ones are logged.
- A `stop`/`pause` sent while an announcement waited, but taking the lock after its turn began, ends the music under it and lets the speech play.
- A worker song chosen but not yet sent is left to the worker. A clip not yet heard is replayed, not treated as finished.
- Music paused from the Sonos app before speech also stays paused. While paused music is displaced, the worker ignores what the speaker reports, so the speech URI is not a takeover.
- A starter caught settling a stream returns `after_announcement: true`; the announcement restarts the stream after releasing the control lock.
- A follower after `["all"]` gets its music back unless it is playing something else.
- A clip arriving during speech inherits the queue the speech interrupted.
- `.env.example` needed no change: no new variables.

**Adapted tests**: registry tests (hold tokens, queue returns gone); `test_concurrency` maps `announce/*` threads to their caller; `say` removed from the settling-stream and say-after-say inheritance cases (it now waits or holds); the interim-rule test now expects the music back; `say(["all"])` now expects queues resumed; one cache-clear count +1 (overlap read); version 1.2.0; a fabricated worker activity given a speaker and data.

**Verified**
- Line criteria: `tests/test_announcements.py` (order, bystander overlap, disjoint, `["all"]`, widen, ninth, `finished: false`, length + 10, failure frees the line); waiting announcement in `test_precedence.py`.
- Giving back: same file (position and seek failure, next song follows, paused and resume, each "nothing comes back" case, grouping call, stream, native queue, `["all"]`, clip, held starter).
- Release: `test_version.py`; docs read against the criterion's list.
- Full suite 573 passed in about 16 s; thread-test files 24/24 parallel runs clean (21 s).

**Not verified**: real hardware. In particular the transport state and URI right after speech, seek after `play_uri`, followers after `["all"]`, and stream restart.

**Files**: `mcp_sonos/{_line (new),_activity,_coordination,controller,playlists,server,__init__}.py`, `tests/{test_announcements (new),test_activity,test_concurrency,test_precedence,test_queue_resume,test_discovery,test_version}.py`, README.md, CLAUDE.md, leg file, this log.

**Corrections after review** (DD-7 amended): `volume` is undone on speakers whose music comes back, unless changed meanwhile; a grouping call that ends an announcement stops the speech on the coordinator that spoke; a failed `["all"]` broadcast ungroups, returns music and raises the original error. Covered by five new tests in `test_announcements.py`; full suite 579 passed.

**Known limit**: a playlist song interrupted in the instant after it was sent, before the speaker reports `TRANSITIONING`, can be skipped. No one-line condition tells it apart from a song that just finished.

**Flight review round 1** (leg 5 stays landed):
- B1: stream restarts are numbered under the control lock, and `check()` aborts on a paused activity.
- B2: a queue started elsewhere is registered with number 0; a stop/pause that was waiting while a turn started ends the speech and returns nothing (replaces the ruling above that let the speech play).
- H1: `_form_party` replaces the fixed sleeps in `say(["all"])` and `partymode`; refused joins retry once (also in `_execute_plan`). `partymode` now sends joins rather than SoCo's `partymode`, and raises `GroupingError` if speakers never settle.
- H2: held music is handed to the next waiting announcement with its position and volume; `next`/`previous`/`resume` are refused in the gap.
- Minor items from the review fixed (docs, comments, `_observe`, merged branch).
- Tests added for each; the B1, B2, H1, H2, widening, pause-before-send and bystander tests were seen to fail with their fix removed.
- Accepted: a grouping call in the gap between two announcements does not move held music (it comes back only if the speaker still coordinates), as during speech.

**Flight review round 2**: held music is handed on only if it passes `_put_back`'s ownership check (`_still_ours`; else it ends) and the heir would not stay blocked by another ticket (`heir`). Tests added for both and for the standalone wait, `check()` on a paused activity, running tickets in `_blocked` and `heir`'s speaker filter; all six fail with their fix or condition removed. Full suite 601 passed.

**Live-test fix: newest request wins**: `play_file` took its number after reading the file, so a slow mount let it beat later `playlist_play` and `stop`. It now numbers on entry (`_play_url`). Same class found in `resume` and the skips (`next_track`, `previous_track`, `playlist_next`, `playlist_previous`): a newer stop sent during the speaker lookup was not respected; they now return `replaced: true`. Checked and left: `play_url`, `play_stream`, `playlist_play`, `playlist_from_page`, `stop`, `pause` number on entry; `say` numbers at its turn by design; grouping calls number under the lock, so a turn that began meanwhile is still ended. Tests in `test_precedence.py` fail without the fix; `test_play_file.py` now records `_play_url`.

---

## Decisions

---

## Deviations

---

## Anomalies

- **Planner bug, present on `main`, not fixed** (`targeting.py:_plan_detach`): when two or more targets follow the same non-target coordinator, only the first is detached; the others are never joined to it, and the call fails with `GroupingError` at confirmation. Seen with Kitchen coordinating Lounge and Patio, targets Lounge and Patio, `detach=True`. Logged as squawk 0016 and fixed during leg 3.

---

## Flight Director Notes
- 2026-12-23: Operator declined a separate 1.1.1 for the stop problem and a listening session. Both are folded in or dropped.
- 2026-12-23: Design review approved with changes; all 12 findings accepted. The planned 1000-character limit on `say` was dropped as a regression: `say` now returns after 60 s and finishes in the background. Second review limited to the changed decisions, because DD-3 and DD-6 changed in substance.
- 2026-12-23: Second design review approved with changes; all 5 findings applied as the reviewer proposed, and the reviewer saw no need for a third.
- 2026-12-23: Operator approved the plan, including DD-4 (music cuts off an announcement) and DD-7 (groups are not rebuilt).
- 2026-12-23: Leg 1 tiered low-risk: build and configuration only, defaults unchanged, no design review.
- 2026-12-23: Leg 1 is complete except the venv update. The process holding `.venv` is the old stdio server belonging to the Flight Director's own session; stopping it needs the operator's OK.
- 2026-12-23: Leg 2 tiered high-risk (concurrency, state machine, caches): the Developer reviews the design first.
- 2026-12-23: The leg 2 design check found the leg too large and 13 other points. Split into `one-at-a-time` and `stop-means-stop`; all points accepted. The first needs neither the venv update nor the probe, so it starts now.
- 2026-12-23: Operator: "do what you need to do without asking". Read as covering the old stdio server, speaker sessions and test stacks in this flight; not merging or releasing.
- 2026-12-23: Leg 1 landed after the venv sync. Leg 3 tiered high-risk (state machine, reverses today's stop behavior): the Developer checks the design first.
- 2026-12-23: Squawk 0016 (two followers of one group) logged from leg 2. Completed on this branch as its own item, because the live test groups speakers.
- 2026-12-23: Probed leg 3's two hardware doubts on Patio and Lounge. A coordinator that leaves a group stops while the rest play on, so DD-3 was amended (the activity moves). A paused plain-HTTP stream does not survive `play()`. Both are leg 4 criteria.
- 2026-12-23: Leg 3's interim rule that newer music cancels a waiting announcement is accepted for leg 3 only; leg 4 restores DD-4.
- 2026-12-23: Leg 4 tiered high-risk: design check first.
- 2026-12-23: The design check found leg 4 too large. Split into `play-now` and `announcements`; its five medium points are settled in the two legs. Six legs exceeds the usual four: the flight's decisions are one cluster, but its concurrency work needs smaller passes than planned.
- 2026-12-23: Ran legs 2 to 4 from a copy of the tree on Patio and Lounge: 18 of 18 checks pass (playlist, re-homing, stop, app stop, pause, queue return, radio pause, two followers, 5 clashing pairs). One check first failed because it sampled the 1 to 2 s silence between songs; three traced runs and a rerun passed.
- 2026-12-23: Three additions after leg 5 landed, before review: restore the volume with the music, stop the speech when a grouping call ends it, and clean up after a failed `["all"]`.
- 2026-12-23: Ran leg 5 from a copy of the tree on real speakers: playlist, song, stream, queue and paused playlist all handled right after speech, two announcements in line, stop during speech, volume restored, squawk 0012 fixed. `say(["all"])` was refused once in 9 runs (`UPnP Error 1001` from the speaker that had just coordinated a group); the give-back after that failure worked.
- 2026-12-23: The PC lost its LAN connection for some seconds during one run (`Network is unreachable` from every speaker address). Not caused by this code as far as known; cause not found.
- 2026-12-23: Flight review round 1: two blocking races (pause undone by a stream restart; stop missed while an announcement's turn starts). Sent back together with the grouping refusal and the burst of music between two waiting announcements, both from the hardware run.
- 2026-12-23: Flight review confirmed after 3 rounds (601 tests pass). Rounds 2 and 3 covered a takeover during the first of two speeches and music held behind an unrelated speech.
- 2026-12-23: Network drops explained in part: WSL's mirrored networking removes and re-adds the LAN interface's addresses and routes now and then, for about 0.1 s each time (seen with `ip monitor`), so calls from this PC fail with `Network is unreachable` or time out. The trigger on the Windows side is not known. The worker's poll loop tolerates a failed read (seen live).
- 2026-12-23: Input for Flight 3, not fixed here (predates this flight): when a song's start command fails because the network is down, the worker skips the song (`playlists.py`, "failed to play ... skipping"), so an outage between songs can use up the rest of a playlist. It should wait and retry when the speaker is unreachable, and skip only when the speaker refuses the song.
- 2026-12-23: Behavior test `shared-control`, step 8: passed as written, but `play_file` won all 10 clashes, also when `playlist_play` was launched last. It took its arrival number only after reading the song from the slow music mount. Sent back for a fix; step 8 of the spec now requires the later call to win.
- 2026-12-24: Review round 4 confirmed the arrival number fix (607 tests pass). Both behavior tests pass on the test stack at 1.2.0: `shared-control` 11 of 11 plus the stricter step 8 (run log 2026-12-23-23-46-42) and `music-library-playback` 9 of 9 (run log 2026-12-24-00-05-14). `stop` sent 0.05 to 1.2 s after `play_file`, eight delays: never any sound after the stop.
- 2026-12-24: Live service updated to 1.2.0 under the operator's standing go-ahead for this flight. Healthy, five speakers, 401 without a token, same token and root certificate. The one playlist on it was saved before and rebuilt after, same items in the same order. The test stack is down, its volumes kept. Left: the second-computer check.
- 2026-12-24: The operator skipped the second-computer check for now. It is not done and moves to Flight 3, so the mission criterion about a LAN client stays open. Flight landed with that one criterion deferred.
