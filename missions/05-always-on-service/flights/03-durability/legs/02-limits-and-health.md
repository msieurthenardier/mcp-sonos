# Leg: limits-and-health

**Status**: completed
**Flight**: [Durability](../flight.md)

## Objective
Disk use and playlists are bounded, the service notices when a vital part is broken and restarts itself, and squawks 0017 and 0018 are fixed.

## Context
- DD-6 and DD-7 are binding.
- Leg 1 gives items a speech file name (`speech`), `SPEECH_DIR`, and re-synthesis under a saved name. Speech is used through `synthesize`, at add time and before each worker start.
- A crash can leave `*.tmp` files in the state folder, and `*.bad-*` copies are never removed.
- Playback records (leg 4) will also protect files: take the set of protected names from a function.

## Acceptance Criteria
- [x] Over `SPEECH_CACHE_MB` (default 500), the least recently used speech files are deleted at startup and after each synthesis, except those a saved playlist uses and those used in the last hour. A cache hit counts as use. Verify: tests with set file times.
- [x] No file is deleted between being found or made and being protected: finding, refreshing and deleting share one lock, which is not held during synthesis. Verify: event-driven test.
- [x] Adding speech that would take saved playlists' speech over the limit is refused with an error naming the setting, leaves the playlist unchanged, and counts a file used twice once. `say` is never refused for this.
- [x] Only files this service made (`tts_*.wav` and its own `.part` files) are ever deleted; anything else in the folder is left alone. Leftover `.part` files go at startup only.
- [x] In the state folder, the store's own leftover temporary files are removed at startup, and only the newest 5 copies set aside for each file are kept.
- [x] More than 200 playlists, 2,000 items in one, or 20,000 in all is refused with an error naming the limit, for every way of adding. A saved file already over a limit still loads in full.
- [x] An invalid `SPEECH_CACHE_MB` does not stop the service: it logs and uses the default.
- [x] `/healthz` returns 200 `ok`, or 503 with a short reason, when the audio host does not answer within 3 s or one outermost hold of the control lock has lasted over 10 minutes. The probe neither blocks the event loop nor uses the thread pool tools run on: busy tool threads must not make the service look broken. The reason names no speaker, path or address. A failed save is logged, not a 503.
- [x] The watchdog asks `/healthz` every 15 s with a 5 s timeout, starts counting after the first HTTP answer of any kind, and after 4 failures in a row logs all thread stacks and calls `os._exit`. A success resets the count. Verify: tests with an injected clock, request and exit; one real server with a blocked event loop.
- [x] Unreachable speakers never make the service unhealthy. Verify: test.
- [x] `group` retries a refused join once through `_join` (squawk 0017), and the leg file in squawk 0018 no longer holds a user name. Both squawks have corrective action and verification filled in, status `in-progress`.
- [x] README, `.env.example`, `compose.yaml`, CLAUDE.md and tool descriptions match.

## Decisions from the design check
- **Using a speech file** is one function under the cache lock: it exists, so refresh its time. Called for a `synthesize` cache hit, for `identify`'s speech branch, before the worker plays any item with `speech`, and by the audio host for every speech request.
- **Limits before work**: item counts, and "saved speech is already at the limit", are checked before anything is synthesized. A running total stops at the first file that would go over, so a refused call leaves at most one new file.
- **Limits at the commit**: counts and bytes are checked again under `PlaylistManager._lock`, in the same hold that changes the list, with sizes read beforehand. `replace` counts as creating a playlist and gives credit for what it replaces. Tracks naming a speech file count as saved speech.
- **Already over a limit** (a lowered setting, an older file): refuse only what raises that same quantity. Songs and URLs are never refused because of speech.
- **Pruning**: protected names are read first, then the cache lock is taken, never both locks. An error in pruning is logged and fails nothing. At startup it runs after the playlists are loaded, and is skipped if a state file was set aside, blocked or only partly loaded. `server.main()` starts it and the `.part` cleanup, so scripts never delete another process's files.
- **Probe**: a plain asyncio connection to the audio port on 127.0.0.1, asking for a path that answers 404 without touching the disk, inside one 3 s limit. Python 3.10 must work.
- **Wiring**: the health route asks a module-level provider that `main()` sets; without one it answers `ok`.
- **Watchdog**: asks the address the server is bound to, or loopback for a wildcard, without proxy settings. It dumps stacks with `faulthandler` before any logging, flushes, then `os._exit(1)`.
- **Ten minutes, not five** (DD-7 amended): loading a 2,000-item native queue takes 125 calls under the lock. A longer limit is simpler than tracking progress.
- The Compose check's inner timeout becomes 4 s, between the probe's 3 s and Docker's 5 s.
- Set-aside copies are trimmed after each new one as well, ordered by the time in their name, the secret's copies included. Temporary files go before the writer starts.

## Implementation Guidance
- `ControlLock` is re-entrant: record the time at the outermost acquire and clear it at the outermost release. Reading it takes no lock.
- The probe must fetch from the audio host over local HTTP, not just look at the thread. A path that answers 404 proves it is alive.
- Start the watchdog in `server.main()` only, so that tests and scripts never run one.
- The Compose health check already treats a 503 as a failure (`urlopen` raises). Its timeout is 5 s and the probe's is 3 s: keep that order.
- Thread stacks go to the log: they hold code locations, not values.

---

## Post-Completion
Completion steps are Flight Control protocol, driven by the execution workflow.
