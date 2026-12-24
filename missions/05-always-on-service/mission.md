# Mission: Always-On Sonos Service

**Status**: completed

## Outcome
Sonos control is a standing service on the operator's PC instead of a process
each agent spawns. Any authorized agent on the LAN connects to one HTTPS
endpoint, several can use it at once, and playlists survive restarts: a
playlist that was playing when the service went down starts playing again when
it comes back.

## Context
Today every agent session spawns its own stdio server. State is per-process:
playlists vanish when the session ends, worker-engine playback dies with it,
and two sessions know nothing of each other. A single long-lived service fixes
this, but it breaks assumptions the code relies on:

- **Serialization.** Discovery (`_learned_seed_ips`), the speaker cache, SoCo's
  shared `ZoneGroupState` cache, and the plan/execute grouping sequence assume
  one tool call at a time. FastMCP already runs sync tools in worker threads, so
  that assumption is probably false even today; several clients make it matter.
- **Interruption.** A stop or pause during a clip looks like the clip ending, so
  `_with_queue_resume` restarts the earlier queue. `say(["all"])` cleanup
  likewise ungroups everything, whatever another client did meanwhile.
- **Call duration.** `play_url`/`play_file` block until the clip ends, by
  default up to 3600 s, and `say` blocks for its announcement. HTTP clients and
  proxies can time out well before an hour. Returning early moves queue resume
  and cleanup into background work, so this is designed with interruption.
- **Lifetime.** Playlists are RAM-only, the native-queue engine keeps no record
  of what it is playing, and generated speech and staged files accumulate
  forever. Stored voice-item URLs embed the service's IP and port, so they break
  if either changes.
- **Networking.** Speakers must reach the audio host directly over plain HTTP.
  The PC runs Docker Desktop under WSL2 (mirrored networking), whose containers
  sit in their own network namespace, off the LAN.

## Success Criteria
- [ ] An MCP client on the LAN connects over HTTPS with a valid token, and can list and control the real speakers *(behavior-test-backed)*. Partially met: proven from WSL and Windows on the host PC, not from another device
- [x] Requests with a missing or wrong token are refused, and the service refuses to start with no token configured
- [x] With several clients connected, conflicting calls never corrupt grouping or playlist state *(behavior-test-backed)*
- [x] A stop, pause, or volume call takes effect while another client's clip or announcement is playing; a stop or pause also cancels any pending queue resume, and a stop that did not stop anything is never reported as success *(behavior-test-backed)*
- [x] No tool call depends on an HTTP request staying open for the length of a long clip or stream
- [x] The containerized service finds the speakers, and they audibly play audio it hosts, including announcements *(behavior-test-backed)*
- [x] The service comes back unattended after a crash or a container-engine restart, and reports whether it is healthy
- [x] After a restart, saved playlists (voice items included) are intact, and one that was playing is playing again, without duplicating or interrupting playback that continued on the speakers or that someone else has since started *(behavior-test-backed)*
- [x] Disk use by generated speech and staged files is bounded, and eviction never breaks a saved playlist
- [x] stdio is gone, and the docs take a user from a clean checkout to a connected client, including migration from the stdio setup

## Stakeholders
- **Operator**: one dependable endpoint in place of per-session processes.
- **Agents**: shared, durable playlists and predictable behavior alongside other clients.
- **Existing public users**: the `uvx` stdio setup stops working, so they need a clear migration path.

## Constraints
- Runs on the operator's PC. It is unavailable while the PC sleeps or is off.
- LAN only. No public exposure and no cloud-hosted clients (claude.ai, mobile).
- HTTPS covers the MCP endpoint only. Speaker-facing audio stays plain HTTP on a LAN-reachable address within TCP 8000-8999.
- The audio host is unauthenticated, so its no-listing guard stays, and tokens, keys, and saved state never sit in its serve root.
- stdio is removed, not kept as a fallback. This is a breaking change and needs a version bump and release note.
- Secrets and certificates are never committed or baked into the image.
- The PC has a stable LAN IP (the operator will set a DHCP reservation) and the audio port is pinned.
- Playlists, voices, and generated speech live on persistent volumes. State is saved as it changes, never only on shutdown.
- `play_file` reads files on the service host, so it works only from a mounted media folder. Clients cannot upload files.
- The image is built locally. No registry publishing.
- Grouping invariants in CLAUDE.md still hold.
- Operator decisions (2026-12-22):
  - Playback resumes only after outages under 5 minutes. After longer ones, playlists stay saved but silent.
  - ~~Resume starts at the beginning of the interrupted track.~~ Changed 2026-12-23: it continues where it left off.
  - A speaker found stopped after a restart is resumed within that limit, accepting that a person may have stopped it.
  - Simultaneous announcements on the same speakers play one after the other.
  - The service may start at Windows login rather than at boot.
  - No second-computer check in a flight (2026-12-23): the operator tests that in daily use.
- Out of scope: HLS/transcoding, multiple households, web UI, per-user permissions.

## Environment Requirements
- Docker Desktop with Compose on WSL2 (mirrored networking), plus permission to adjust its settings and Windows Firewall rules
- Python 3.10+ virtualenv for the hardware-free suite
- A reachable Sonos household for behavior tests
- Ideally a second LAN device, to prove access from outside the PC

## Open Questions
- ~~Can a speaker fetch audio from a container on this PC?~~ Resolved 2026-12-22: yes. A speaker played a silent file from a bridge-network container through the existing firewall rule. Bridge mode with published ports is the chosen design; see Flight 1.
- In bridge mode the container sees only a Docker-internal address, so setup must supply the PC's LAN IP explicitly.
- How is the certificate trusted by each client? With no existing domain assumed, the default is a bundled TLS proxy with a private CA.
- ~~What do long-running play calls return, and how does a caller learn the clip ended?~~ Resolved 2026-12-23: they return once playing starts, and callers poll `now_playing`; see Flight 2.

## Known Issues
- [x] Within about 5 s of a regroup, `resume`, `next_track`, and `previous_track` can falsely raise `SoCoSlaveException`, while `pause`, `stop`, and `playlist_stop` swallow it, so a stop can silently do nothing (extends the Mission 04 debrief item, High). Fixed in Flight 2.
- [x] The audio host uses a single-threaded `HTTPServer` although documented as threaded, so one slow speaker fetch can block others. Fixed in [Sortie 02](../../sorties/02-music-library/flight.md).

## Flights

> **Note:** These are tentative suggestions, not commitments. Flights are planned and created one at a time as work progresses. This list will evolve based on discoveries during implementation.

- [x] Flight 1: [Walking skeleton](flights/01-walking-skeleton/flight.md). A containerized service offering authenticated HTTPS to a LAN client, with stdio removed
- [x] Flight 2: [Shared control](flights/02-shared-control/flight.md). Safe concurrent clients, non-blocking playback, stop/pause/resume semantics, both Known Issues
- [x] Flight 3: [Durability](flights/03-durability/flight.md). Saved playlists, resume after restart, network drops, bounded storage, unattended recovery
- [ ] Flight 4 *(optional, not flown)*: Alignment. Hands-on session connecting real clients and tuning behavior together
