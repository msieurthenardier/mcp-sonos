# Flight: Shared Control

**Status**: completed
**Mission**: [Always-On Sonos Service](../../mission.md)

## Contributing to Criteria
- [ ] An MCP client on the LAN connects over HTTPS with a valid token, and can list and control the real speakers (second-computer check deferred to Flight 3)
- [x] With several clients connected, conflicting calls never corrupt grouping or playlist state
- [x] A stop, pause, or volume call takes effect while another client's clip or announcement is playing; a stop or pause also cancels any pending queue resume, and a stop that did not stop anything is never reported as success
- [x] No tool call depends on an HTTP request staying open for the length of a long clip or stream

Also fixes the first mission Known Issue and squawks [0011](../../../../squawks/0011-unpinned-image-dependencies.md) and [0012](../../../../squawks/0012-announcement-resumes-followers-stale-queue.md). Target release: **1.2.0**.

---

## Pre-Flight

### Objective
Make the service safe to share. Conflicting calls take turns, the newest music
request wins, stop always means stop, and playing a song returns at once.
Announcements wait their turn, then hand the speaker back to what the service was
playing, at the same position. A second stack on its own ports lets us test on real
speakers without restarting the live service.

### Open Questions
- [x] What do long-running play calls return, and how does a caller learn the clip ended? → Non-blocking playback
- [x] Should a playlist continue after an announcement? → Yes, same song and position (operator)
- [x] Who wins when two agents play music on one speaker? → The most recent request (operator)
- [x] Version? → Minor, 1.2.0 (operator)
- [x] Can a stop from the Sonos app be told apart from a song ending? → Yes, by the last polled position (probed 2026-12-23)

### Design Decisions

**DD-1 One control lock per household**: an `RLock` in `SonosController` covers every sequence that reads topology to act on it, changes grouping, or sends a transport command. It is never held while audio plays, during speech synthesis or discovery, or across `play_stream`'s settle and confirm waits. Speaker names and the speaker list are resolved before taking it, so discovery never runs under it.
- Rationale: SoCo keeps one topology cache for the whole household, so per-speaker locks would still let one call poison another's view.
- Commands inside the lock recover once from a stale view, by `_on_coordinator` for a fixed coordinator or by re-reading the named speaker's own view when following a speaker. This covers `resume`, `next`, `previous`, `pause`, `stop`, and every command the playlist worker sends. This fixes the Known Issue.
- **Topology lock**: SoCo 0.33.2 locks its own set updates, but another thread can still clear or refill the cache from a different speaker between our clear and our read. `ZoneGroupState.poll` is wrapped once, at class level, in a leaf `RLock`, which serializes every writer: our reads, discovery, name lookups, and the poll inside `@only_on_master` commands. Our readers and cache clears hold the same lock while they copy plain values out. It is never held for a command itself, so a slow command cannot block reads or volume.
- `PlaylistManager` gets the locks and the coordinator helper by injection. Lock order: control, then one of the leaves (topology, `PlaylistManager._lock`, activity registry), never two leaves at once. Nothing waits for an announcement turn or joins a thread while holding the control lock.
- Volume and mute do not take the control lock.
- Trade-off: calls for unrelated speakers wait for each other during a regroup, usually under 2 s. With healthy speakers the worst case is about 10 s (5 s and 3 s confirmation limits plus calls of about 20 ms). An unplugged speaker can add one request timeout per call to it, so SoCo's timeout is lowered from 20 s to 10 s.

**DD-2 Discovery runs once at a time**: a separate lock covers `discover_speakers`, the learned seeds and `refresh()`. When the 30 s cache has merely expired and another thread is already discovering, callers use the previous list.
- Freshness: source of truth is the household; rebuilt on expiry or `_invalidate_speakers()`. Staleness is at most 30 s plus one discovery. Invalidation raises a generation number, and a discovery that started before it cannot mark the cache fresh. After an invalidation callers wait for the new list.

**DD-3 Activities**: a new pure leaf module, `_activity.py`, records per speaker UID what this service is playing. Starting music creates an activity over the final group's members and cancels any other that shares a speaker.
- **Order of arrival**: every controlling call takes a sequence number on entry. Before each command and before registering, a starter checks under the control lock that no newer `stop`, `pause` or music request has touched its speakers. If one has, it stops there and returns `replaced: true`. `stop` cancels only what is older than itself, so it neither loses to a slow starter nor kills newer music.
- **Registered before the first command**, so an announcement can hold a slow starter such as `play_stream`. A held starter sends nothing more and returns `after_announcement: true`; the announcement's return starts it.
- **Background actions** (worker track start, return, cleanup, clip watcher) check under the control lock that their activity is current and not held, and do nothing otherwise. A worker reads the speaker outside the lock, so it re-checks the activity's version before acting on what it read; otherwise it would mistake our own speech for a takeover.
- **Our own side effects count**: an activity ends when a plan stops its speaker as a bystander, even if that speaker still coordinates. When `group`, `ungroup`, `partymode`, or `dissolve_all_groups` changes groups, an activity whose speaker no longer coordinates its group ends. One whose speaker still coordinates gets its member list updated. When a playing coordinator leaves, the music stays with the members it left behind (probed 2026-12-23), so the activity moves to their new coordinator. A grouping call ends an announcement on the speakers it touches. An announcement's own regrouping, `["all"]` included, holds its targets' activities instead, and whether they still coordinate is judged after its last regrouping.
- Rationale: there is no caller identity (one shared token, stateless transport), so ownership has to belong to speakers and operations.
- An activity carries how to continue it: worker session, native queue index, or URL, plus position. In memory only; Flight 3 decides what is saved.
- States: `playing`, `held` (an announcement is on top), `paused`, `ended`. An announcement sits on top of an activity and never replaces it. `held` always ends in the announcement's `finally`. `paused` leaves by `resume`, `next`, `previous`, `stop`, new music, or deleting the playlist; each wakes the worker.

**DD-4 Precedence**:

| New call | Music playing | Announcement playing |
|---|---|---|
| `play_*`, `playlist_play` | Replaces it | Ends it; the new music plays and nothing returns |
| `say` | Pauses it, then continues it | Waits its turn |
| `stop`, `playlist_stop` | Ends it | Ends it, and nothing returns |
| `pause` | Pauses it | Pauses it, and nothing returns |
| `next`, `previous`, `resume` | Acts on the music | Error: an announcement is playing |

- An interrupted `say` returns `interrupted: true` rather than an error.
- `stop` and new music do not cancel announcements still waiting; they are separate requests.
- Trade-off: music can cut off an announcement. Holding the music call instead would keep requests open and contradict "most recent wins".

**DD-5 Non-blocking playback**: `play_url` and `play_file` return once the speaker reports `PLAYING`. Callers poll `now_playing` for the end.
- They poll every 0.2 s for up to 6 s. Repeated `STOPPED` with an error transport status, or `STOPPED` for 2 s without ever playing, raises an error saying the speaker did not play it. A known duration under 3 s is exempt. Still `TRANSITIONING` at 6 s returns normally with that state, since slow sources do start.
- The existing return to a native queue after a clip stays, done by a background watcher that honors holds. A second clip inherits the first one's pending return. After `PLAY_URL_RESUME_TIMEOUT_SECONDS` the watcher gives up instead of interrupting. As today, a clip replaces a worker playlist.
- Trade-off: a caller that relied on blocking to play files in sequence now cuts each one short. The operator accepts this in a minor release; tool descriptions, the agent prompt and the release notes say to use a playlist for sequences.

**DD-6 Announcement line**: overlapping `say` calls run in arrival order, by numbered tickets.
- Overlap is judged on the speakers a plan would touch, bystanders included, and checked again when the turn starts. `["all"]` overlaps everything. Nothing passes an earlier overlapping ticket, so `["all"]` cannot starve and two calls cannot wait on each other.
- Each announcement runs on its own background thread, and `say` waits for it up to 60 s, waiting in line included. Longer speech keeps playing and `say` returns `finished: false`. This keeps `say` unlimited in length, as today, without holding a request open.
- At most 8 announcements exist at once across the household; the next fails immediately. Tool calls run on 40 threads, so an unlimited line could leave none for `stop`.
- The end of the clip is awaited for its own length plus 10 s, replacing the fixed 30 s that cuts off long speech today. A cancel wakes that wait at once. Tickets are released in `finally`.
- Synthesis happens before joining the line. Two identical texts at once share a `.part` file today, so synthesis writes a unique temporary file and renames it.

**DD-7 Returning after an announcement**: when its turn starts, `say` records, for each target that coordinates its group, the current activity and position. Afterwards it continues that activity on the same speaker if the activity is still current and the speaker still coordinates.
- Covers anything this service started (playlists, songs, streams) and a native queue started elsewhere. The worker is held, not ended, and replays its song with a seek; if the seek fails, from the start.
- A native queue counts only if the speaker coordinates its group and its `CurrentURI` is `x-rincon-queue:<own UID>#0`. Verified live 2026-12-23: followers report `x-rincon:<coordinator>` and `PLAYING` even when the group is stopped. This fixes squawk 0012.
- If the speaker's actual URI no longer matches the activity, someone took over outside the service, and nothing is continued.
- Anything already paused stays `paused` afterwards. The speaker then holds the speech, so `resume` reloads the song, stream or queue and seeks instead of sending a bare play.
- Pausing the announcement itself cancels the return: the activity underneath ends.
- A `volume` given to `say` applies to the speech only: each speaker whose music comes back returns to its earlier volume, unless someone changed it meanwhile.
- Groups are not rebuilt. A speaker split off by `detach=True` stays stopped, as documented today. After `["all"]`, each speaker that was playing continues alone.
- `_say_all` ungroups at the end only if its activity is still current.

**DD-8 Stop is verified**: `stop` and `playlist_stop` share one path. It cancels older activities first, without waiting for the control lock, then takes the lock, cancels again, checks no newer request owns the speakers, stops the coordinator, and reads its state for up to 3 s. If it is still playing, it retries once after a view resync, then raises. `pause` is verified the same way, and a source that cannot pause returns an error suggesting `stop`. An already stopped speaker is a success.
- `next_track`/`previous_track` move a worker playlist when there is one, like `playlist_next`. Failures are reported, not swallowed.
- `ungroup` and `dissolve_all_groups` also stop swallowing failures.

**DD-9 Stop outside the service**: a song that stops well before its end, with a healthy transport status, ends the playlist instead of starting the next song.
- Premise verified 2026-12-23 on Patio: the last polled position is within 2 s of the end when a song finishes, and far from it when stopped. More than 5 s remaining counts as a stop.
- Trade-off: a damaged file that ends early also ends the playlist.

**DD-10 Playlist replace is atomic**: `playlist_from_page` builds all items first, then swaps them in under the lock, so two clients cannot interleave and a failure leaves the old contents.

**DD-11 Locked dependencies**: hashed `requirements.lock` (image) and `requirements-dev.lock` (venv), generated by `uv pip compile`, constrained to everything the live image runs now (fastmcp 4.2.11, soco 0.33.2 and the rest of its freeze). The image installs with `--require-hashes`, then the package with `--no-deps --no-build-isolation`, with hatchling in the lock. `.dockerignore` and the `Dockerfile` must both admit the lock file.
- Base images keep their floating tags for security patches.

**DD-12 Test stack**: `compose.yaml` takes its two published ports from `SERVICE_HTTPS_PORT` and `SERVICE_AUDIO_PORT`, defaulting to 8443 and 8765. The test stack is `docker compose -p mcp-sonos-test --env-file .env.test` on 8444 and 8766.
- Rationale: both ports are inside the existing firewall rule. The project name gives it its own containers, image and volumes; probed with `docker compose config`, which today would clash on both ports.
- `AUDIO_PORT` inside the container must equal the published port, since speakers are given it, so the variable sets both sides of the mapping.
- `.env.test` holds `HOST_IP` and `MEDIA_DIR` like `.env`, so it is added to `.gitignore` first.
- Caddy should accept 8444 unchanged, since it matches sites by host. Checked in leg 1.
- It has its own certificate authority, so test clients trust its root separately.
- Limit: the two stacks do not know about each other, so the live one must be idle on the speakers under test.

**DD-13 Apparatus**: act through two FastMCP HTTP clients on the test stack. Observe through SoCo in the host venv, independent of the service: transport state, URI, position, volume, groups. Those cover every assertion in the behavior test. Audibility is not asserted.

### Prerequisites
- [x] Ports 8444 and 8766 are free (checked 2026-12-23)
- [x] `uv` is installed; venv and image both run Python 3.12
- [x] Compose separates the stacks by project name (v5.8.1)
- [x] Test speakers: all five allowed by the operator, who cannot hear Patio at present
- [x] The operator agreed to speaker sessions for the rest of the flight, without asking each time (2026-12-23)
- [ ] Second computer: on the LAN, with an MCP client or Python, trusting the root certificate (leg 6)

---

## In-Flight

### Technical Approach
Locking and activities come first, because non-blocking playback and returning after
announcements both need a reliable "is this still current?" check. Locks land before
activities, and each moves transport commands and the worker together.
`_with_queue_resume` and `_say_all` get the currency check in leg 3, before their redesign
in legs 4 and 5, so a stop is final as soon as leg 3 lands.
Concurrency is tested with real threads against `tests/_fakes.py`, using events to force
each interleaving rather than sleeps.

### Legs

> **Note:** These are tentative suggestions, not commitments. Legs are planned and created one at a time as the flight progresses. This list will evolve based on discoveries during implementation.

- [x] `pinned-builds-and-test-stack` - Lock files, configurable ports, `.env.test` example, venv aligned with the image (DD-11, DD-12)
- [x] `one-at-a-time` - Control, topology and discovery locks, every command under them, stale-view recovery, atomic replace (DD-1, DD-2, DD-10)
- [x] `stop-means-stop` - App-stop probe, activities, newest request wins, verified stop and pause, worker and existing queue resume on the new rules (DD-3, DD-8, DD-9)
- [x] `play-now` - Non-blocking playback, background queue return, music that stays with its group (DD-3, DD-5)
- [x] `announcements` - Announcement line, giving back, release docs, version 1.2.0 (DD-4, DD-6, DD-7)
- [x] `live-verification` *(interactive)* - Behavior tests on the test stack, second-computer check, then update the live service with the operator's go-ahead

---

## Post-Flight

### Completion Checklist
- [x] All legs completed
- [x] Code merged
- [x] Tests passing
- [x] Documentation updated

### Verification
- Unit suite, including the forced interleavings.
- `/mission-control:behavior-test shared-control` on the test stack.
- `/mission-control:behavior-test music-library-playback` still passes; step 8 is updated, since `play_file` no longer blocks.
- Second computer, at `https://HOST_IP:8443/mcp` with the root certificate in its own trust store: lists the speakers and changes a volume, observed through SoCo.
- Known Issue 1 and squawks 0011 and 0012 are closed with evidence.

### Out of Scope
- Saved playlists and activities (Flight 3), and playlist "replace" on `playlist_create` (declined for now).
- Rebuilding groups after an announcement, and continuing radio started outside the service.
- A limit on slow audio-host connections: accepted in Sortie 02, low risk on a home LAN.
