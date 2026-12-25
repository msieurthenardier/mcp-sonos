# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

An MCP server (FastMCP) that exposes a Sonos household for local LAN
control via SoCo's UPnP. It runs as an always-on service: Streamable HTTP
with a required bearer token, packaged with Caddy (HTTPS) in Docker
Compose. There is no stdio transport. Tools span discovery, transport, volume,
grouping, TTS announcements and their voices, maintenance (reboot), live-radio streaming
(`play_stream`), web-page playlist extraction (`playlist_from_page`), a music
library over read-only folders, and saved playlists. Designed to be
driven by an agentic system, not a human CLI.

## Commands

```bash
# One-time setup (and after a lock file changes): the image's locked versions
python3 -m venv .venv
uv pip sync --python .venv/bin/python requirements-dev.lock
uv pip install --python .venv/bin/python --no-deps -e .

# Run the MCP server from source (plain HTTP on 127.0.0.1:9100/mcp; a token
# file is required; .env is not read)
AUDIO_PORT=8766 MCP_TOKEN_FILE=secrets/token .venv/bin/python -m mcp_sonos.server

# Run the service (needs HOST_IP in .env and secrets/token; see README)
docker compose up -d --build
docker compose config                     # sanity check on compose changes

# Test stack beside the live one (.env.test from .env.test.example). The live
# stack may be in use: always give -p and --env-file
docker compose -p mcp-sonos-test --env-file .env.test up -d --build

# Regenerate the lock files after a dependency change (README "Updating the lock files")
uv pip compile pyproject.toml requirements-build.in --universal --python-version 3.12 --generate-hashes -o requirements.lock
uv pip compile pyproject.toml requirements-build.in --extra dev --universal --python-version 3.12 --generate-hashes -c requirements.lock -o requirements-dev.lock

# Hardware-free unit suite (tests/) — run this first, on every change
.venv/bin/python -m pytest -q

# Smoke tests against real hardware (in-process FastMCP Client; same
# code path the agent uses, no network transport in the middle). Need a reachable
# Sonos household on the LAN. Discovery is zero-config (seeds -> bounded
# scan -> SSDP), so no env var is required; set SONOS_IPS=ip1,ip2,... first
# if this host's default scan/SSDP can't reach the household.
# Pin the audio port: the firewall rule may not allow the unpinned choice
# (first free from 8000). 8766 is also the test stack's: one at a time.
export AUDIO_PORT=8766
.venv/bin/python smoke_test.py            # basic tools: say, list, etc.
.venv/bin/python playlist_smoke.py        # playlists: natural end, skip, stop
.venv/bin/python playlist_smoke.py dj     # DJ voice segments only (SMOKE_SPEAKER, optional SMOKE_VOLUME)
.venv/bin/python queue_smoke.py           # native-queue engine: play, next, stop
.venv/bin/python reap_smoke.py --load     # reap-survival phase 1: loads queue + exits (= the reap)
.venv/bin/python reap_smoke.py --control  # reap-survival phase 2: fresh process drives the live queue
.venv/bin/python discovery_smoke.py --runs 1  # discovery pipeline: list_speakers xN + refresh_speakers
.venv/bin/python targeting_smoke.py topology  # target-set behavior-test apparatus (see --help for every subcommand)

# Build wheel (sanity check on packaging changes)
.venv/bin/pip install build
.venv/bin/python -m build --wheel
```

The pytest unit suite (`tests/`, hardware-free) is the primary regression
net; smoke scripts above are the hardware-only secondary check, for
behavior that only shows up against real speakers. No linter is
configured.

## Architecture

Two layers, deliberately.

**`mcp_sonos/server.py`** is a thin wrapper. Each `@mcp.tool` function
does input validation via Pydantic `Annotated[..., Field(...)]`, then
delegates to `controller`. **Never put business logic in `server.py`** —
the controller is testable standalone (no MCP, no transport) and any new
behavior belongs there. `server.py` also owns the process wiring: the
unauthenticated `/healthz` route (asks `controller.health` through the
module's `health_provider`, which `main()` sets; registered once at import),
the watchdog (started by `main()` only) and `main()`, which loads the token and bind address through
`_startup.py` **before** building the controller, attaches the verifier to
`mcp.auth`, and runs stateless Streamable HTTP. `mcp` is module-global, so
tests that set `mcp.auth` or register tools on it must restore it.

**`mcp_sonos/controller.py`** owns the `SonosController` — singleton
per process. Owns:
- Cached speaker list (30 s TTL, refreshed lazily by `_speakers_fresh`)
- The audio HTTP host (started at init, lives for the process)
- The speech folder (`cache_dir`; `SPEECH_DIR`)
- The `Store` (`_store.py`, `MCP_STATE_DIR`)
- The `MusicLibrary` (music folder settings and index, `library.py`)
- The `PlaylistManager`

The controller doesn't own every process-wide cache, though.
**`mcp_sonos/speakers.py`** has its own: module-level `_learned_seed_ips`,
the IPs from the last successful `discover_speakers()` call, replaced
wholesale on each success and left untouched when a call raises
`NoSpeakersFound` (test-only reset via `_reset_learned_seeds()`). Its
safety rests on one discovery running at a time, which the discovery lock
below guarantees.

### Locks

Synchronous tools run on worker threads, so calls overlap. Shared pieces
live in **`mcp_sonos/_coordination.py`** (a cycle-free leaf; it imports only
`_reach`).

- **Control lock** (`ControlLock`, one per `SonosController`, re-entrant,
  injected into `PlaylistManager`). Every regroup, every transport command
  (`play`, `play_uri`, `play_from_queue`, `stop`, `pause`, `next`,
  `previous`, `seek`, `play_mode`, queue edits), and every topology read
  used to decide one happens under it, the playlist worker and
  `_start_clip`, `_finish_clip` and the clip watcher included. Volume, mute, reboot and read-only queries
  do not take it. **Never under it**: discovery (so no `_resolve`,
  `_speakers_fresh` or `resolve_coordinator`), speech synthesis,
  `_wait_until_stopped`, `play_url`'s and `play_stream`'s confirm and settle
  waits, or a
  thread join. Resolve names and take the speaker list first
  (`_resolve_targets`), then lock. The grouping confirmation and view-resync
  polls (0.1 s steps, capped) are under it.
- **Topology lock** (`topology_lock`, one per process, leaf). SoCo's
  `ZoneGroupState.poll` and `clear_cache` are wrapped in it at class level,
  so every poll is serialized, discovery and `@only_on_master` checks
  included. SoCo 0.33.2 locks its own set updates; the wrap closes the gap
  between clearing the cache, polling, and reading. Hold it around that
  sequence and copy plain values out. Never hold it across a command, a
  transport read, or a sleep.
- **Discovery lock** (`SonosController._discovery_lock`): one discovery at a
  time. While one runs because the 30 s list merely expired, others get the
  previous list; after an invalidation they wait. Invalidation raises a
  generation number, so a discovery that started earlier cannot mark its
  list fresh.
- **Order**: control, then one leaf (topology, `PlaylistManager._lock`, the
  speech lock, or the activity registry's lock),
  never two leaves at once. `uid` and `player_name` reads can poll, so
  capture them before taking `PlaylistManager._lock`.

SoCo's request timeout is lowered from 20 s to 3 s to connect and 10 s for the
answer (`requests`' tuple): an unplugged speaker adds one timeout per call to
it, and callers wait for each other. A network blip hangs a connect until that
timeout.

A connection that was never made (`_reach.never_connected`: connect timeout,
refused, no route) is tried once more after 0.3 s, for every UPnP action,
commands included, since nothing was sent: `_coordination` wraps
`Service.send_command` at class level. A read timeout, a reset or any answer is
never repeated. An unplugged speaker so costs about 6.3 s per call, under the
control lock too (as a longer timeout would).

Three helpers in `_coordination.py` (imported into `controller.py` under these
names) are non-obvious but load-bearing:
- `_coordinator_of(speaker)` — returns the speaker itself if SoCo
  reports `coordinator=None` (transient post-group-dissolve state).
- `_group_members_of(speaker)` — same guard for group enumeration, by name.
- `_group_member_uids_of(speaker)` — same guard, by UID (used by the
  target-group planner/executor, which addresses speakers by UID).
Every method that touches `speaker.group.coordinator` or
`speaker.group.members` must go through one of these, otherwise rapid
grouping changes will produce `AttributeError: NoneType ...` crashes.

### Saved playback

**`mcp_sonos/_store.py`** writes `playlists.json` and `playing.json` with one
writer thread; `changed(name)` is safe under any lock, `wait()` needs none.
Every registry change and every change to a worker session raises it, and each
tool that changes what plays waits for the write (`@saves`, or `respond`).

`playing.json` holds one record per live worker session, and the volumes
speech changed (`_resume.Volumes`, one table for the whole service).
`__init__` restores records as sessions whose activity is `recovering`
(`restore_playing`), with a `_resume.Placeholder` standing in for the speaker;
only `server.main()` calls `resume_playback()`, which starts the workers, so a
controller built by a script or test sends nothing by itself. Recovery is the
same code as for a network drop. `good` is monotonic; `alive_at` is wall
clock, for the record.

### Activities: the newest request wins

**`mcp_sonos/_activity.py`** (a pure leaf: no SoCo, no sleeping; own leaf
lock) records per speaker UID what the service is playing. One
`ActivityRegistry` per `SonosController`, shared with `PlaylistManager`.

- **Arrival numbers.** Every controlling call takes one on entry (before
  resolving, fetching a page or synthesizing). `stop`, `pause` and starters
  *claim* their speakers with it, per kind.
- **Starters** (`play_url`, `play_stream`, `playlist_play`) hold a
  `_Request`: it registers the activity **before the first command** and
  `check()`s under the control lock before each command, raising `_Replaced`
  once a newer claim touches its speakers or its activity ended. Music calls
  then return `replaced: true`, or `after_announcement: true` if speech took
  the speakers while they were starting. A new command in a starter needs a
  `check()` before it.
- **Activities** have two layers, `MUSIC` and `ANNOUNCEMENT` (which sits on
  top), and states `playing`, `held`, `paused`, `ended`; every change raises
  `version`. Holds are by token (an announcement, a grouping call): held
  until all are released. New music ends an announcement whatever their
  arrival order. An ended activity says why (`end_reason`) and sets `done`.
- **Background actions** (worker song start and skip, queue return, giving
  music back after speech) check under the control lock that their
  activity is current. A worker reads the speaker outside the lock, so it
  discards a read whose activity changed meanwhile.
- **Our own side effects**: for a music call `_execute_plan` ends activities
  on what it stops or bystands (an announcement holds or ends them itself); `_regrouping` (around `group`, `ungroup`, `partymode`,
  `dissolve_all_groups`) ends announcements it touches and any activity whose
  speaker no longer coordinates, and updates the others' members.
- **Clips** (`play_url`): `_start_clip` registers, notes the queue to hand
  back (in the activity's data, so a second clip inherits it) and plays under
  one hold of the lock; `_finish_clip` hands it back. `play_url` confirms the
  speaker plays (`_confirm_clip`, DD-5), then leaves one `clip-watcher` thread
  per clip, which ends with the clip, its activity or the timeout and does
  nothing while held or paused.
- **Queue return**: only for a coordinator on its own queue (`CurrentURI`
  `x-rincon-queue:<own UID>#0`; followers report `PLAYING` whatever the group
  does). A `pause` cancels it.

### Recovery: a speaker that cannot be reached

**`mcp_sonos/_reach.py`** (leaf) is the one meaning of "unreachable":
connection errors, timeouts, no route, `NoSpeakersFound`, also behind our own
errors (`raise ... from`). A UPnP or HTTP answer is a refusal. Every `except`
around a speaker call that would end or skip music must ask `unreachable()`
first. Public methods taking a name carry `@names_speaker`.

- **The hold.** Unreachable music gets the `recover` hold
  (`ActivityRegistry.recover`): one per activity, so one owner; holds have the
  kinds `speech`, `group`, `recover`. Recovery waits while another kind is
  there. `PlaylistManager.recover` starts it: the playlist worker takes its
  own (`_recover`, entered from `_wait_while_paused`, reached from
  `_watch_item`); a queue, stream or clip gets one short-lived thread
  (`_recover_other`) that sends an unsent pause or `activity.step`, the
  command still to send.
- **A first song never sent** goes to a speaker still on exactly what it was
  on at the start (`session.before`): the command was lost, not overridden.
- **What it does** when the speaker answers: raw reads (`coordinator_of` and
  `group_member_uids_of` hide failures), outside the control lock and again
  under it, then follow the song, play on, send the song that never arrived,
  or end (something else, or a follower). `_act` is the table.
- **Position**: the last one read. A poll reads the track before the transport
  state, so that `PLAYING` vouches for the position (the other order gave
  position 0 for a song ending between the reads, and it was played again). Only with at most
  `STOPPED_EARLY_SECONDS` left does the playlist move on; a song that would
  have got there since it was last read playing, at most `ENDED_GAP_SECONDS`
  (20 s, less than the speaker's buffer) ago, ended by itself (`_ran_out`, in
  the poll and in `_act`; not for a restored record). For 60 s after a
  gap, one healthy `STOPPED` is the speaker's buffer running out and is played
  on once.
- **A gap** is over 5 s without a good reading, so a suspended host counts.
  Tries come after 1, 2, then every 5 s; given up after 5 minutes (paused: 24
  hours). Recovery itself never waits or retries under the control lock (the one
  connect retry inside a call is part of that call's timeout).
- **Calls meanwhile**: `stop` ends the music even if it cannot be sent; an
  unsent `pause` stays in force (`unsent_pause`). A `resume` withdraws it and
  is remembered until carried out, through further drops (a playlist:
  `unsent_resume`, also saved; a queue, stream or clip: `activity.step`); a
  later `pause` or `stop` withdraws it. Before a step is sent, recovery checks
  the speaker is not already playing it (only the answer was lost); then only
  a queue's play mode and a forward seek follow, and nothing after a resume
  that had not reloaded. A `resume` on a speaker left
  on our speech loads the music again. A noted
  song position (`session.resume`) belongs to one item. `next`/`previous`
  raise; new music replaces it (`_Request.start` and
  `play` read first, so a failed call leaves it); `say` and grouping leave it.
- **Announcements** that cannot note or give back music hand it to recovery
  (`_lose`) and leave the line. Volumes still owed stay in
  `playlists.volumes`.

### Announcements

`say` checks its `voice`, synthesizes, resolves names, joins `AnnouncementLine` (`_line.py`, a
pure leaf: overlapping tickets run in arrival order, `None` is `["all"]`, 8 at
most) and waits up to `SAY_WAIT_SECONDS` for its own thread (`_announce`).
A ticket covers every speaker a plan would touch, bystanders included, and is
widened at turn start. Never wait for the line under the control lock.

- **Turn start** (one hold of the lock): plan, take a new arrival number,
  `_hold_music` (note position, then hold, for coordinators that will speak;
  end bystanders' music; track a native queue started elsewhere), start the
  `ANNOUNCEMENT` activity, group and play.
- **The wait** is the clip's length plus `SPEECH_GRACE_SECONDS`, off the lock;
  the activity's `done` wakes it.
- **`_give_back`**: returns music if the announcement ended by itself or by a
  grouping call, the speaker still coordinates and is on the speech or the
  music. Streams restart outside the lock. Holds are released last, so a
  worker never sees a half-restored speaker.
- **In line**: when another announcement waiting in line covers a held
  activity's speaker, `_hand_on` leaves it, still held, with its noted
  position and pre-speech volume on that ticket (`heir`); the last one gives
  it back. A queue started elsewhere is registered with arrival number 0, so
  a pending `stop` still beats it.
- `say(["all"])` and `partymode` wait until every speaker is alone in its own
  view, join them one by one and confirm (`_form_party`).
- A grouping call that ends an announcement also stops the speech. A failed
  `["all"]` broadcast ungroups what it grouped before giving music back.
- Paused music is marked `displaced`: `resume` loads it again, and the worker
  ignores what the speaker reports until then.

**Grouping calls** (`_regrouping`) hold the music they touch, then keep it,
move it, or end it. Hardware fact: a playing coordinator that leaves its
group stops, and the others play the same URI under a new coordinator, so
the activity moves there (same track URI), the worker session is re-keyed
(`rehome`), and a pending queue return is dropped. `dissolve_all_groups`,
`partymode` and `["all"]` detach followers first (`_followers_first`).
`Activity.formed` marks a group that exists: only then does `stop`/`pause`
drop a speaker that left in the Sonos app.

**A paused stream** cannot be un-paused (hardware): `resume` loads it again.

**Stop and pause are verified** (`PlaylistManager.halt`, the one path for
`stop`, `pause` and `playlist_stop`): cancel older activities without the
control lock, take it, cancel again, return `replaced: true` if newer audio
owns the group, send, and read the coordinator for about 3 s; resync and
retry once, then raise `PlaybackError`. `PlaylistManager.resume`/`skip` are
likewise shared, and raise `AnnouncementPlaying` during speech.

**`mcp_sonos/targeting.py`** (Flight 2) is the pure, I/O-free planner
behind every audio tool's target-set grouping (`play_url`, `play_file`,
`play_stream`, `say`). It's a cycle-free leaf module, like `_urls.py` — never imports `soco`, never sleeps, never mutates
anything. `plan_target_group(topology, targets, *, detach)` takes a
`GroupInfo` topology snapshot (coordinator UID + member UIDs + the
coordinator's transport state, one entry per group) and an ordered list
of target UIDs, and returns a `TargetPlan`: which coordinators to stop,
in what order to unjoin and join, which UIDs end up as bystanders, and
the plan's `final_members` (the expected membership to confirm against —
for `detach=False` this can be a superset of the targets, since merged
groups pull in their other members too). The planner enforces, by
construction and by an internal simulate-and-check pass
(`_check_join_invariant`), that no `join` in the plan ever targets a UID
that still coordinates other members at that point in the sequence — see
the invariant below.

`SonosController` owns the I/O half, split in two:
- `_resolve_targets(names)` — resolves names via `_resolve` (dedupes by
  UID, keeping the first occurrence) and takes the speaker list, before the
  control lock.
- `_plan_targets(targets, *, detach)` — read-only, under the lock. Clears
  SoCo's `ZoneGroupState` cache once per household (see the invariant
  below), snapshots the live topology, and calls `plan_target_group`.
  Planning and executing share one hold of the lock.
- `_execute_plan(ctx, request)` — issues the plan's stops, then unjoins, then
  joins, confirms the resulting topology by polling (never a fixed
  sleep — see the Flight 1 debrief's recommendation), and raises
  `GroupingError` (no rollback) on a mid-step exception, a confirmation
  timeout, or a bystander whose coordinator is still `PLAYING` after
  separation.

For `play_url`, grouping happens **inside** `_start_clip`'s
clip phase (the callable passed as `run_clip`), so the pre-existing
native-queue snapshot reads the chosen coordinator's `PLAYING` state
*before* stop-first runs. Splitting `_plan_targets` (before the snapshot)
from `_execute_plan` (inside it) is what makes this ordering possible —
see Flight 2's "Plan / execute split around queue resume" design
decision if you're touching this.

**Grouping invariants** (hardware-verified 2026-09-29, Flight 2):
- **Never `join()` a speaker that currently coordinates other members.**
  Verified on hardware: a coordinator-with-followers' `join()` call
  didn't even move it — coordination silently moved to a different
  speaker instead. Every `join` the executor issues is on a speaker the
  plan has already made standalone (via an earlier `unjoin`, or because
  it was never a coordinator to begin with).
- **A coordinator's `unjoin()` delegates its remaining followers to a
  firmware-chosen new coordinator** — they do NOT each become standalone.
  A follower's `unjoin()` only detaches that one speaker; its former
  group is otherwise unaffected.
- **Always clear SoCo's `ZoneGroupState` cache before a topology read
  used for grouping decisions**, not just before a forced re-discovery.
  `_plan_targets` does this unconditionally on every call (a regroup made
  moments ago — by the Sonos app, or another call — must never feed the
  planner stale topology), and the confirmation poll clears it before
  every read too (SoCo's own cache is 5s).
- **Topology views are per-speaker and eventually consistent; SoCo caches
  whichever speaker it last polled, per household, for 5s.** The last ZGS
  poll before any coordinator-only call must come from that coordinator's
  own view (`_sync_view`). Hardware-verified by Flight 2's leg 3 behavior
  test: `_confirm_bystanders_stopped` polling through a lagging bystander
  after `c0`'s own confirmation left the shared cache holding a view where
  `c0` was still a follower, so the very next `@only_on_master` call on
  `c0` (`play_uri`, `stop`) falsely raised `SoCoSlaveException`. Leg 4
  fixed this with `_sync_view` (force a fresh poll from a given speaker,
  optionally waiting up to 3s for it to report itself coordinator) and
  `_on_coordinator` (run a coordinator-only action, resync-and-retry once
  on `SoCoSlaveException`) — see the "Coordinator-view hardening" section
  below.

### Coordinator-view hardening

Both helpers run under the control lock and retry a coordinator-only command
once on `SoCoSlaveException`, raising `GroupingError` if it fails again.
Neither discovers. Pick by what the command is aimed at:

- `SonosController._on_coordinator(c0, action)` — a **fixed** coordinator
  (the one the planner chose): `play_url`, `play_stream`, `say`, the queue
  resume. It waits, via `_sync_view(c0, expect_coordinator=True)`, for that
  device to report itself coordinator.
- `_coordination.command_following(speaker, action)` — the named speaker's
  **current** coordinator: `pause`, `resume`, `stop`, `next_track`,
  `previous_track`, the playlist controls and every playlist worker command
  (the transport tools through `halt`/`resume`/`skip` above).
  It re-reads the coordinator from the speaker's own fresh view, so it also
  follows a speaker that really moved, and returns the coordinator used.
- `_sync_view(speaker, *, expect_coordinator=False, read=None)` clears SoCo's
  ZGS cache, then reads `speaker.is_coordinator` to force a poll made TO
  `speaker` itself. `read(speaker)` is taken under the same hold of the
  topology lock. With `expect_coordinator=True` it re-polls every 0.1 s up to
  3 s, sleeping without the lock.
- `_execute_plan` syncs each planned `stop()`'s coordinator immediately
  before calling it, and ends — unconditionally, even on the fast path — by
  syncing `c0` and reading `group_members` from it. `_grouping_error`
  deliberately does not: a `GroupingError` aborts the caller.

A refusal other than a stale view is reported: `resume`, `next_track`,
`previous_track` and the playlist skips raise it, `ungroup` and
`dissolve_all_groups` raise a `GroupingError` naming the speakers that
failed. `pause` and `stop` verify their effect (see "Stop and pause are
verified"). A refused `join` is retried once after a fresh view (`_join`).

**`mcp_sonos/_startup.py`** — cycle-free leaf module: reads the token from
`MCP_TOKEN_FILE` (refusing unset, unreadable, anything but printable non-space ASCII, or under 32
characters, without ever echoing content), `BearerTokenVerifier`
(constant-time comparison), and `MCP_HOST`/`MCP_PORT`.

**Deployment** (`Dockerfile`, `compose.yaml`, `caddy/Caddyfile`): bridge
networking; only 8443 (Caddy, TLS 1.3, proxies `/mcp` only) and 8765 (audio
host) are published (`SERVICE_HTTPS_PORT` / `SERVICE_AUDIO_PORT` move them for
a test stack; the container's `AUDIO_PORT` follows the latter). The image
installs from the hashed `requirements.lock` with `--require-hashes`, then the
package with `--no-deps --no-build-isolation`. `.dockerignore` is an allow-list: a new file the image
needs must be added there. Optional variables are passed through in
Compose's name-only form (`- VAR`); `${VAR:-}` would set empty strings, which
crash `int()`/`float()` parsing at import. Mount folders, not single files.
`HOST_IP` is mandatory (speaker URLs, scan network, certificate address).

**`mcp_sonos/audio_host.py`** — persistent threaded HTTP server. Sonos
plays HTTP URIs, not local paths, so we host audio on a port in
8000-8999 (`PORT_RANGE`; don't widen it). The Windows Firewall rule guarding
inbound traffic into WSL2 should open only the ports in use (README "WSL2
specifics"), so a run from source or a smoke script needs `AUDIO_PORT=8766`. Two URL kinds share one response path (single
`Range` requests, `HEAD`, explicit content types, 60 s socket timeout,
HTTP/1.0, silent disconnects): `/<name>` is the speech folder (each request counts as use), and
`/m/<random id>.<ext>` is a file registered with `AudioHost.register(path)`,
served from where it is, never copied. The id is an HMAC of the resolved path
keyed with the store's secret, so it survives a restart (deleting
`<state>/secret` revokes song URLs; without a state folder the key is per
process). `identify(url)` says what a URL on this host names. A registered
file must still resolve inside a music folder on every request (the check,
`MusicLibrary.contains`, is injected). The registry has its own lock, shared
by tool and request threads.

**`mcp_sonos/_tags.py`** — leaf, standard library only. `read_tags(path)`
reads tags and duration of MP3, FLAC, WAV, M4A, and OGG by content. Files
are untrusted: lengths are checked, sizes and loops bounded, pictures
skipped; it never raises, returning what it read plus an `error` note.

**`mcp_sonos/library.py`** — the music folders. The only copy of folder
settings (`parse_roots`, from `AUDIO_MEDIA_ROOT`, an `os.pathsep` list;
`MEDIA_DIR*` only name the Compose mounts `/media`, `/media2`...),
containment (`locate`/`contains`), `AUDIO_EXTENSIONS`, and `MusicLibrary`,
the in-memory index owned by `SonosController`. `__init__` never scans;
`server.main()` calls `library.start()`. **Freshness**: a scan also starts
on a browsing call when the last one finished over 60 s ago, and on
`folders(refresh=True)`; a call waits up to 10 s, then answers from the last
complete index with `scanning: true` (before the first one completes, with
partial results and a `note`). `album()` (used when adding) needs a complete
index (`LibraryScanning` otherwise), rescans once for an unknown id, and
refuses an album with a vanished song; `get_albums()` does the same for a
batch with one wait and one rescan, and its errors carry `album_id`. `song()` never waits: it reads an
unindexed or changed file directly. **Locking**: one `Condition` guards the
scan counters, the published snapshot, and the running scan's results; no
file I/O happens under it. One scan at a time, eight daemon reader threads,
each completed scan publishing a new immutable snapshot.

**`mcp_sonos/playlists.py`** — named playlists with a two-engine playback
system.

### Saved state

**`mcp_sonos/_store.py`** is a leaf: versioned JSON files in `MCP_STATE_DIR`
(unset: nothing is written) and the URL secret. One writer thread does all
file writing: it notes the change number, calls each file's snapshot function
(given to `add`), writes a temporary file, flushes and renames it.
`changed()` only raises the number and is safe under any lock; `wait()`
(10 s at most) is called with no lock held. A bad or newer file is renamed
aside, and a partly loaded one copied aside; if that fails, nothing is written.

- Order in `SonosController.__init__`: the audio host is built (port chosen),
  `playlists.restore()` loads and registers, then `audio.start()`. The port
  is never open while songs are unregistered.
- A changing tool returns `playlists.respond(...)`, which waits for the write
  and adds `saved: false` / `save_error`. New mutating methods must call
  `self._changed()`.
- `PlaylistItem.saved()` keeps no hosted URL: a song is its library path
  (`file`), speech its file name (`speech`); `_host_item` rebuilds the URL, or
  a `/m/missing-<id>` placeholder. `id` is `compare=False`.
- Availability (`_available`, `_playable`) reads files and may synthesize, so
  never under the control lock or `_lock`. `describe` adds `available: false`;
  the worker passes over such items in the direction of travel. Missing speech
  is made again by the worker before a start and by `restore_speech()`, which
  `server.main()` starts.
- The speech folder is served to the LAN: startup refuses a state folder that
  is it or inside it.

### Limits and the speech folder

**`mcp_sonos/_speech.py`** (leaf) owns deletion from the speech folder, under
one per-process lock. `use(path)` is "it is there, so it counts as used now";
`tts.synthesize`'s cache hit, `identify`, the worker (`_playable`) and the
audio host call it. Never delete speech any other way, and never hold the lock
during synthesis. `prune` takes the protected names from a function (saved
playlists' `speech_names()`; anything else that must keep a file belongs
there), called before the lock, and deletes only `tts_*.wav` unused for an
hour. The controller synthesizes through `_synthesize`, which prunes.
`server.main()` calls `clean_speech_at_startup()` (`.part` files; a prune only
if `store.intact`).

`PlaylistManager` limits counts (`MAX_PLAYLISTS`, `MAX_PLAYLIST_ITEMS`,
`MAX_TOTAL_ITEMS`) and saved speech bytes. Each is checked before synthesis
and again in the hold of `_lock` that changes the list (`_check_commit`), from
`_speech_sizes`, measured outside the lock. Only a change that raises a
quantity over its limit is refused; loading never is. A new way of adding must
go through `_build_within_limits` and `_check_commit`.

### Health

**`mcp_sonos/_health.py`** (leaf). `controller.health()` fails on a control
lock held over 10 minutes (`ControlLock.held_since`) or an audio host that does
not answer; it asks no speaker and uses no thread, so busy tools never look
broken. `watch` asks `/healthz` every 15 s and calls `os._exit` after 4
failures in a row, counting from the first answer.

### Two-engine architecture

`playlist_play` routes to one of two engines based on URL classification:

- **Native Sonos queue** (`engine: "native_queue"`) — used when ALL
  playlist URLs are external (not served by this MCP process's audio
  HTTP server). Items are bulk-loaded into the hardware queue via
  `add_multiple_to_queue`. The speaker handles track advancement;
  playback survives a server restart. Control tools
  (`playlist_status`, `playlist_next`, `playlist_previous`,
  `playlist_stop`) drive the live coordinator directly after a reap
  (post-reap identity: tools act on whatever the coordinator is
  currently playing).
- **Worker thread** (`engine: "worker"`) — used when any URL matches
  the MCP audio server's `host_ip:audio_port`, or when `host_ip`/
  `audio_port` are not set (conservative fallback). An in-process
  background thread drives `play_uri` for each track, so the playlist
  advances only while the process runs. With a state folder, `server.main()`
  picks it up again after a restart (see "Saved playback").

Routing rule: `any_mcp_hosted(urls, host_ip, audio_port)` returns
`True` → worker engine; all-external (or coordinates unknown) →
native-queue engine (or worker fallback if coordinates unknown).

### Item kinds, voice items, and library items

A `PlaylistItem` is a *track* (`url`) or a *voice* item (`text`);
`to_dict()` reports `kind` ("track"/"voice") and, for voice, `text` and
`voice` (the voice id it was made in).

**Voices.** A spoken item's voice is its own `voice`, else the playlist's
(set only by `create`), else the default, resolved in `_normalize_item`
(before anything is synthesized) by the injected `resolve_voice`, and saved
with the item, so a later `PIPER_VOICE` does not change it. Missing speech is
made again in that voice (`ensure_speech`); a file that is there plays
whatever became of the voice. Saved: `voice` on a spoken item and, when set,
on a playlist (still version 1). An item without it was saved before 1.4.0. A
non-string playlist `voice` is dropped and the file copied aside; an unknown
id is kept, and refuses only new segments without a voice of their own.
`_voices.resolve` judges a caller's voice by `check` and a saved playlist's by
`canonical`, so a saved `piper:` voice stays usable. `say` resolves its
`voice` before it synthesizes or joins the line.

An add request names exactly one of `url`, `text`, `file` (a library path),
or `album` (an `album_id`; expands in place into one track per song, each a
new object, `title` not allowed). Songs are ordinary tracks with optional
`artist`, `album`, `duration`, and `file`, left out of `to_dict()` when empty
so other items' responses are unchanged. `_append` runs, all outside
`self._lock`: shape validation of every item, then `_resolve_songs`
(`library.song` per file, one `library.get_albums` for all albums, so a batch
shares one wait and one rescan; cap `MAX_SONGS_PER_ADD` = 500), then speech
synthesis, then `register_file` for each song. Any failure leaves the
playlist unchanged and names `items[i]`. Library songs have MCP-hosted URLs,
so they run on the worker engine. A
voice item is synthesized at add time (outside `self._lock`, via the
injected `synthesize_voice`, the same engine -> TTS cache -> audio-host-URL
pipeline `say` uses) and stores the hosted URL, so routing needs no
special case: a playlist with any voice item hits `any_mcp_hosted` and
runs on the **worker engine** (advances only while the process runs, see
"Saved playback"; a native-queue playlist never picks up a later voice
append). `MAX_VOICE_TEXT_CHARS`
(1000) is a hard error, never truncation. Default voice title is
`"DJ: " + text[:40]`. `add_many` validates every item before synthesizing
any, so a bad item leaves the playlist unchanged. `PlaylistItem` is a
value-equality dataclass: **use identity (`is`/`id()`), never `==`/`in`,
when comparing items in the worker.**

### Live append (worker engine)

The worker schedules item *objects*, not indices: `PlaybackSession.order`
(object refs, shuffled if requested) plus `scheduled_ids` (`id()` of every
item ever placed in `order`), built together with the session inside the
`_lock` block that registers it. Each worker iteration takes `self._lock`
once to: extend `order` with unscheduled items when it reaches the end (or
deregister the session, guarded by `cur is session`, if there are none),
skip items no longer in `playlist.items`, and set `session.current_item`.
**That block must not call anything that takes `self._lock`**
(`_get_playlist`, `_session_for`...) — the lock is
non-reentrant. `remove`/`clear` need no session bookkeeping. An append
lands either before the final check (played once) or after the session is
gone (needs `playlist_play` again). `status()` reports `current_item` from
`session.current_item` and `current_playlist_index` (identity search,
`-1` if removed or the playlist was deleted); `current_index` stays the
play-order position. `previous` follows play order, replaying the current
item at index 0.

### PlaylistManager dependency injection

`PlaylistManager.__init__` takes these parameters:

- `resolve_coordinator(name) -> (SoCo, SoCo)` — injected so tests
  don't pull in the full `SonosController`.
- `host_ip: str` — the MCP audio server's advertised LAN IP. Used by
  `play()` to classify URLs. Empty string → worker fallback.
- `audio_port: int` — the MCP audio server's TCP port. Zero → worker
  fallback.
- `control_lock: Optional[ControlLock]` — the controller's control lock.
  A bare construction gets its own. `resolve_coordinator` may discover, so
  it is only ever called outside it.
- `synthesize_voice: Optional[Callable[[str, Optional[str]], str]]` — text and
  voice id -> hosted URL for voice items. `SonosController` wires it to
  `_synthesize_voice_url`. `None` → adding a voice item raises
  `PlaylistError`.
- `resolve_voice: Optional[Callable[[Optional[str], Optional[str]], str]]` —
  `(chosen, inherited)` -> voice id (`_voices.resolve`). `None` → a given
  voice is refused and `synthesize_voice` gets `None`.
- `ensure_speech(name, text, voice)` — make saved speech again.
- `activities: Optional[ActivityRegistry]` — the controller's registry. A
  bare construction gets its own.
- `sleep: Callable[[float], None]` — the wait between verification reads;
  tests replace it.
- `clock` (monotonic, for intervals) and `wall` (for the saved `alive_at`).
- `volumes: Optional[Volumes]` and `find_speaker: (uid) -> SoCo | None` — the
  noted speech volumes, and the lookup for a restored speaker.
- `library: Optional[MusicLibrary]` and
  `register_file: Optional[Callable[[Path], str]]` — resolve `file`/`album`
  items and give songs hosted URLs (`AudioHost.register`). Without both,
  adding one raises `PlaylistError`.

### Engine discriminator

`playlist_play` (via both `_play_via_queue` and `_play_via_worker`)
returns `engine: "native_queue"` or `engine: "worker"` in its result
dict. Callers (including the agent) should read this key to know which
control path is active after a reap.

### QUEUE_PARENT_ID

```python
QUEUE_PARENT_ID = "A:TRACKS"
```

Used as the `parent_id` for all `DidlMusicTrack` items injected via
`add_multiple_to_queue`. **Must NOT be `"-1"`** — Leg 1 hardware
testing (Flight 1) confirmed that `parent_id="-1"` causes the Sonos
firmware to discard the title field; any other value preserves it.
`"A:TRACKS"` is the conventional music-library container.

### Caveats (behavior that surprises)

- **`status().title` is present but unreliable for queued items.**
  The firmware may return the URI stem, a blank string, or the
  correct title depending on firmware version and how the item was
  injected. Do not assert on `title` in tests or agent logic — prefer
  `artist` and `album`, which are more reliably populated.
- **`say(["all"])` leaves all speakers ungrouped after the clip.**
  `_speak_everywhere` dissolves all groups, forms party mode and plays the
  clip; `_give_back` dissolves again. No group reconstruction occurs; each
  speaker that was leading music continues it alone. This is
  state-destructive: any custom groupings before the call are gone.
  The agent must re-group speakers explicitly if needed. `detach` is
  ignored for `["all"]` — the broadcast is already whole-house, and
  `"all"` mixed with other names raises `ValueError` (only `say`
  accepts the sentinel at all; the other three audio tools reject it).
- **`detach` (default `True`) reshapes group topology as a side effect
  of every audio-sending tool, not just `say`.** By default, `play_url`,
  `play_file`, `play_stream`, `say`, `playlist_play`, and
  `playlist_from_page` (when given `speakers`) detach their target
  speakers from whatever they were grouped with, group them together, and
  stop (and leave stopped) any bystander that was grouped with a target
  but isn't itself one. Groups containing no target are never touched.
  `detach=False` opts into the old per-group behavior instead — nothing
  is stopped, and if the targets span more than one group, those groups
  are merged (pulling in their other, non-target members too, which is
  the deliberate point of the literal "each target's existing group
  plays as-is" contract). See `targeting.py`'s module docstring and the
  Flight 2 design decisions for the full algorithm.
- **`playlist_from_page(speakers=[])` is rejected, not treated as
  omitted.** Only `speakers=None` (the default — i.e. the parameter left
  out) means "just build the playlist." An explicit empty list reaches
  `playlist_play` -> `_plan_targets`, which raises the same
  `ValueError` every other target-set tool raises for zero targets. The
  playlist is still built before that error surfaces (creation happens
  unconditionally; only the optional play step can fail this way).
- **A skip with a worker session is only signaled**; the response says
  `signaled`, not that the track changed. With no session, `next`/`previous`
  command the coordinator and raise if it refuses.
- **A song stopped from outside** (Sonos app, a button) ends the playlist;
  one that finishes, or a file the speaker refuses, moves on. Stopped means:
  seen playing, duration known, healthy transport status, and more than 5 s
  left (`STOPPED_EARLY_SECONDS`). **A song stopped in its last 5 s moves
  on**, and a damaged file that ends early ends the playlist.
- **A paused playlist never advances.** `resume` sends a bare play, or
  replays the song if the speaker no longer holds it.
- **`say` gives music back; other audio replaces it.** A clip cut off
  returns `replaced: true` (`play_url`) or `interrupted: true` (`say`).
  `say`'s `volume` is undone only where music comes back (DD-7).
- **`play_url` and `play_file` return once the speaker plays.** A second one
  cuts the first off (sequences belong in a playlist); `now_playing` tells
  when a clip has ended.

### Session keying (worker engine)

Sessions are keyed by the originally-named speaker's UID, NOT the
coordinator's UID. Every command goes to the speaker's current group
coordinator (`command_following`), so the playlist follows the speaker
through grouping changes; the session keeps the speaker object, so it needs
no lookup by name. Keying by coordinator UID breaks the moment someone
groups the speaker (the lookup goes to a different key) — this was
the first design and it crashed immediately during multi-test runs.
If you refactor, preserve the speaker-UID keying invariant.

**Target sets (Flight 2).** `SonosController.playlist_play(speakers, ...)`
forms the target group first (`_plan_targets` / `_execute_plan`, same as
`play_url`/`say`), then calls `PlaylistManager.play(c0.player_name, ...)`
— `c0`, the chosen coordinator, is the "named speaker" the session gets
keyed on. The group forms once, at start, and is **not** re-imposed
mid-playlist; if someone regroups by hand afterwards, the playlist follows
`c0`, same as always.

Because the agent may now name **any member** of that group in a
control-tool call, not just `c0`, `next_track`/`previous_track`/`stop`/
`status` look up the session via `PlaylistManager._session_for(speaker,
coord)`: try the named speaker's own UID first, then fall back to the UID
of that speaker's *current* coordinator. One helper backs all four call
sites. **Accepted limitation**: the fallback only recovers a session when
the named speaker's current coordinator is still `c0` — if `c0` is later
made a follower of a different coordinator outside this MCP (the `group`
tool, the Sonos app), a control-tool call naming a member of that new
group misses the session. In practice the worker's own URI-mismatch
takeover detection usually ends such a session within one poll anyway —
same best-effort class as the grouping-changes caveat below.

A replaced worker is not joined (a join under the control lock would
deadlock). Instead, before each command it checks, under the control lock,
that its session is still the registered one, not stopped, and its activity
neither ended, held nor paused.

Worker signals: `stop_event`, `skip_event`, `back_event`, `resume_event` are
`threading.Event`s; the session's activity is checked alongside them. Worker polls them at 4 Hz inside its inner wait
loop. External takeover (a different URI playing) is detected by
comparing `current_track_info().uri` to the item URL — when they
diverge during a `PLAYING` state, the worker exits cleanly. This is how the
worker notices someone outside the service taking over; our own calls end its
activity instead.

**`mcp_sonos/_voices.py`** (leaf: no `soco`, no engine) is the voice
catalog: the 28 English Kokoro voices (`kokoro:<name>`, with the model
author's grade) and the 904 `libritts_r` speakers (`libritts:<speaker>`, the
dataset's id), read once at import from `libritts_speakers.json`,
`[speaker id, gender]` **in the model's index order** (a test pins that order
by a hash taken from the pinned `.onnx.json`). Their `description` comes
from `libritts_descriptions.json`, adapted from LibriTTS-P (CC BY 4.0,
credited in the README): speaker id to `[words all three annotators chose,
words two chose]`, each rarest first; 7 speakers have none. With a `query`,
`search` puts `libritts` voices with more of its words in the first list
ahead. The `list_voices` description names all the words (a test compares it
with the data). It also resolves
`PIPER_VOICE` (`default_voice`: a catalog id, a Piper name, `piper:<name>`;
unset is `libritts:3922`; judged by form only), parses `FAVORITE_VOICES`
(once, at controller start) and pages `list_voices` (`search`, which never
raises for a bad default). Two ways to check an id: `check` is for what a
caller may choose (catalog, or the default when that is `piper:`), and
`canonical` is for synthesis, which also remakes speech saved in any `piper:`
voice. Do not name anything `voices/`: `.gitignore` excludes it.

**`mcp_sonos/tts.py`** — `synthesize(text, cache_dir, voice=<id>)` is the one
way speech is made (Piper or Kokoro; `voice=None` is the default). A file
there under `name` is returned before the voice is looked at, so a bad
default or an unknown id never silences saved audio. Cache key:
`sha1(SOUND_VERSION|voice id|length_scale|text)`; raise `SOUND_VERSION` when
an engine starts sounding different. Output is mono 16-bit WAV, 22050 Hz
(Piper) or 24000 Hz (Kokoro). Models download on first use to
`PIPER_DATA_DIR`; `PINNED_HASHES` is by file name, the `.json` included. A
failure is a `DownloadError` with no cause, so `_reach.unreachable()` never
takes it for a speaker. Engines load lazily (`kokoro_onnx` is imported only
then) and stay loaded, Piper's per model. Locks: per model file (check and
download), Piper loading, and one around all Kokoro synthesis (its voice file
fails when two threads read it); none is held across a download but the
file's own, none is `_speech.lock`, and none is taken under the control lock.
Kokoro gets whole sentences in groups of about 300 characters with 0.25 s
between them. Unit tests cannot download: `conftest.py` makes `tts.urlopen`
raise and empties `PIPER_DATA_DIR`.

## Operating constraints (these will bite you)

- **MCP host must be on the same LAN as the speakers.** Multicast SSDP
  and the bounded subnet scan don't traverse routers, Sonos can't reach
  hosts outside its broadcast domain, and the audio HTTP server needs to
  be reachable from each speaker.
- **Discovery is zero-config: configured seeds (optional) -> learned seeds
  -> bounded scan -> SSDP, each stage running only if the previous found
  nothing** (`speakers.py`, Flight 1). `SONOS_IPS` seeds are a way *in*,
  not an exhaustive allow-list — the first live seed's `visible_zones`
  expands to the whole household, so unlisted speakers are still found.
  **Learned seeds** are the IPs from the last successful discovery in this
  process, tried automatically before ever scanning again — this is why
  steady-state discovery normally never scans. The bounded scan
  (`SONOS_SCAN_NETWORKS` overrides it) only runs cold or when every known
  IP has gone quiet, and is deliberately rate-limited
  (`SCAN_MAX_THREADS`): a full-speed scan was found to disrupt in-flight
  connections to the real speakers for a few seconds afterward on some
  hosts (observed under WSL2 mirrored networking), so it isn't an env var
  — it's a fixed safety margin, not something to tune per deployment.
  SSDP is the last resort, kept for hosts whose speakers sit outside the
  scanned network. When every stage comes up empty, discovery raises
  `NoSpeakersFound` (a `RuntimeError`) naming what was tried (including
  any learned seeds) and what env var to set — never an empty list.
- **SSDP does not work from the Compose stack** (bridge networking);
  discovery uses seeds or the `HOST_IP`-derived scan. Requests arrive from
  the Docker gateway, so source addresses identify nothing.
- **WSL2 needs both mirrored networking AND a Windows Firewall
  inbound rule** (TCP 8443 and 8765 from your LAN CIDR; 8766 too for
  development). See README's "WSL2 specifics" section for the exact
  PowerShell. Without the rule, speakers will go `TRANSITIONING → STOPPED` with zero HTTP
  hits on the audio server — silent failure.
- **Sonos transport commands only work on the coordinator.** SoCo
  raises `SoCoSlaveException` if you call `play_uri` on a follower.
  The controller's `_resolve_coordinator` handles this; the agent
  doesn't need to track it.

## Stream format reality (Sonos-side, not ours)

- **Plain HTTP MP3 is the safe path.** Always.
- **No HLS.** Sonos cannot play `.m3u8`. Period. (Future work in the
  roadmap is an ffmpeg-based transcoding proxy.)
- **AAC is hit-or-miss.** Mostly works as `audio/aacp` over HTTP;
  often fails over HTTPS with chunked encoding.
- **HTTPS is fragile.** Some firmware/cert combinations work, others
  don't. Use HTTP when you have the choice.
- **Sonos firmware ≥85.0** has a per-household UPnP toggle in
  Security Settings. Defaults on; if a user disables it, this MCP
  can't reach that household.

## When extending

- New playback feature → add method to `SonosController`, then a thin
  `@mcp.tool` in `server.py` that calls it. The tool function
  signature is the contract with the agent — annotate inputs with
  `Annotated[..., Field(description=...)]` so the agent gets useful
  parameter descriptions.
- Anything that touches groups must use `_coordinator_of` and
  `_group_members_of` (or `_group_member_uids_of` for UID-based reads).
  Don't bypass them. Anything that *changes* group topology must go
  through `targeting.py`'s planner plus `_plan_targets`/`_execute_plan` —
  never call `.join()`/`.unjoin()` ad hoc against a speaker that might
  currently coordinate others (see the grouping invariants above).
- **Any new command to a speaker takes the control lock**, and uses
  `_on_coordinator` or `command_following` if it is coordinator-only (see
  "Locks"). Add it to `test_every_command_is_sent_under_the_control_lock` in
  `tests/test_concurrency.py`.
- **Anything that starts or halts audio** takes an arrival number and goes
  through the activity registry (see "Activities").
- **Any new forced-refresh path must route through `SonosController._invalidate_speakers()`,
  not just reset `_speakers_ts`.** SoCo caches each household's
  `ZoneGroupState` for 5s process-wide (`POLLING_CACHE_TIMEOUT`,
  `soco/zonegroupstate.py`), underneath our own 30s TTL. Zeroing only
  `_speakers_ts` can still return stale topology if the re-discovery lands
  within that 5s window. `_invalidate_speakers()` clears both layers;
  every existing forced path (`refresh()`, the `_resolve()` name-miss
  retry, `reboot()`) already goes through it. Plain 30s TTL
  expiry deliberately does NOT call it — that path is already past the 5s
  window, so clearing would be wasted work.
- New env vars → document in README's Configuration table AND
  `.env.example`, and add to `compose.yaml`'s `environment` list.
- POC scripts in `poc/` are historical; they use Piper via a thin
  re-export wrapper. They still run but aren't the primary surface.
- README's Roadmap section is the punch list for what to harden next.
- **Cross-cutting input validation (defense-in-depth)** → single validator
  module, imported at every enforcement surface. Example:
  `mcp_sonos/_urls.py::validate_http_url` is imported by `server.py`
  (Pydantic `AfterValidator` at the tool boundary), `controller.py`
  (defensive check in `play_url`), and `playlists.py` (in `add` and
  `add_many`, converted to `PlaylistError`). Same policy enforced at every
  entry surface; agents reading the schema see a clean MCP error, direct
  callers see a `ValueError`/`PlaylistError`. Future candidates for this
  pattern: speaker-name normalization, `AUDIO_PORT` range, playlist-name
  validation.
- **Cross-cutting behavior** → same single-shared-module pattern, for logic
  rather than validation. Example: `mcp_sonos/_coordination.py` (`controller.py`
  imports `playlists.py`, so the locks and `command_following` couldn't live
  in either without a circular import).
- **Env vars that can be invalid (paths, ports, etc.)** → parse eagerly at
  `SonosController.__init__`, validate lazily at first use. Example:
  `AUDIO_MEDIA_ROOT` is parsed once into `library.roots`; a missing folder
  only affects scans and `play_file`, which names the env var in its error.
  A misconfigured path doesn't crash the server — the remaining tools keep
  working. Note: this trades startup-fast-fail for graceful degradation;
  pick accordingly per new env var.
- **The audio host serves only the TTS cache and registered files.** It
  binds `0.0.0.0` unauthenticated on the LAN (firewall-scoped, accepted
  threat model): never add listing, or a path that reaches a music folder
  without `register()`.

## Versioning

Single source of truth: `mcp_sonos/__init__.py` → `__version__`.
**Change the version here and nowhere else.**

- `pyproject.toml` derives the package version from it via hatchling dynamic version
  (`dynamic = ["version"]` under `[project]` + `[tool.hatch.version] path =
  "mcp_sonos/__init__.py"`). Do NOT add a static `version =` back to `pyproject.toml`.
- `mcp_sonos/server.py` passes `version=__version__` into `FastMCP(...)` so the MCP
  `initialize` handshake advertises the project version (not FastMCP's framework version
  — a regression that previously made the server report `"3.3.1"`; FastMCP is now 4.x).
- `tests/test_version.py` guards the wiring (`mcp.version == __version__`, not the FastMCP framework version)
  — forgetting to wire a bump fails the suite.

**When to bump**: semver — major for breaking changes to how the server is run,
configured or called (tools included), minor for new capability, patch for fixes.
Example: replacing stdio with the container service took it to `1.0.0`.

## Important context

- **Repo is public**, no auth needed to clone or `uvx` install.
- **Agent system prompt** is in README under "System prompt for your
  agent" — keep it in sync when adding/removing tools or behaviors.
- **The user runs from WSL2 with mirrored networking** (LAN
  192.168.1.0/24, host 192.168.1.50, 5 Connect:Amp speakers at
  .51/.52/.53/.54/.55 in the example). The Windows Firewall rule
  "WSL-Sonos-Audio" is already in place on their machine.

## Flight Operations

This project uses [Flight Control](https://github.com/msieurthenardier/mission-control) via the `mission-control` Claude Code plugin. Skills are invoked as `/mission-control:<skill>` from this project's root.

**Before any mission/flight/leg/squawk work, read these files in order:**
1. `.flightops/README.md` — What the flightops directory contains
2. `.flightops/FLIGHT_OPERATIONS.md` — **The workflow you MUST follow**
3. `.flightops/ARTIFACTS.md` — Where all artifacts are stored
4. `.flightops/agent-crews/` — Project crew definitions for each phase (read the relevant crew file)

**Flight Director role.** This session — the one the human talks to — is the Flight Director: it runs the Flight Control skills, plans directly, and orchestrates spawned crew, and never edits source itself. Spawned agents are crew, never the Flight Director. When a human says a leg is ready to implement, invoke `/mission-control:agentic-workflow`. Do not read the leg spec, plan execution steps, or execute commands directly — the skill orchestrates separate Developer and Reviewer agents and emits `[HANDOFF:...]` and `[COMPLETE:...]` signals. Planning skills (`/mission-control:mission`, `/mission-control:flight`, debriefs, `/mission-control:routine-maintenance`) produce artifacts only and never modify source files.

**Spawned agents** (Developer, Reviewer, Architect, Executor, Validator) do not have the Skill tool. Everything they need is in `.flightops/`; they must not try to load plugin skills.

**Methodology drift.** A SessionStart notice from the plugin means this project is behind the installed plugin version. Recommend `/mission-control:preflight-check` or `/mission-control:init-project` to bring it current; never apply migrations by hand.
