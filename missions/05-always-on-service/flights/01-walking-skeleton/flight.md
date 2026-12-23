# Flight: Walking Skeleton

**Status**: completed
**Mission**: [Always-On Sonos Service](../../mission.md)

## Contributing to Criteria
- [ ] An MCP client on the LAN connects over HTTPS with a valid token, and can list and control the real speakers
- [x] Requests with a missing or wrong token are refused, and the service refuses to start with no token configured
- [x] The containerized service finds the speakers, and they audibly play audio it hosts, including announcements
- [x] stdio is gone, and the docs take a user from a clean checkout to a connected client, including migration from the stdio setup

---

## Pre-Flight

### Objective
Replace the stdio server with one containerized service on the operator's PC. It
serves MCP over HTTPS with a required token, finds the real speakers, and hosts
audio they can fetch. Existing tools keep their current behavior. Safe concurrent
use and long calls belong to Flight 2; durable state and recovery to Flight 3.

### Open Questions
- [x] Can speakers fetch audio from a container here? → Bridge networking
- [x] Can clients trust a private certificate for a bare IP? → TLS
- [x] How are clients authenticated? → Token
- [x] Does Claude Code itself accept the private CA through `NODE_EXTRA_CA_CERTS`? Yes (2.1.355, leg 2). Node 22 does (probed). Checked in leg 2, before the stdio config is replaced.

### Design Decisions

**Bridge networking with published ports**: the service publishes audio port 8765 and Caddy publishes 8443. `HOST_IP` is mandatory in Compose.
- Rationale: probed 2026-12-22. An idle speaker fetched and played a silent WAV from a bridge container via `192.168.86.37:8765`, passing the existing Windows Firewall rule (TCP 8000-8999). Containers also reach all speakers on port 1400. Both ports sit inside that rule, so no firewall change is needed.
- Trade-off: requests arrive from the Docker gateway address (observed `172.17.0.1`), so source IPs cannot be used for access control or to identify a speaker. SSDP will not work, and discovery uses seeds or the scan derived from `HOST_IP`. A container cannot connect back to the PC's own LAN IP, so health checks use loopback.

**TLS in a Caddy sidecar with its internal CA**: Caddy terminates HTTPS on 8443, proxies only `/mcp` to the service over the private Compose network, and answers every other path with an explicit 404 (its default is an empty 200, which would mislead clients probing `/.well-known/*`). The service's own HTTP port is never published.
- Rationale: certificate issue and renewal are automatic, and no domain is needed. Probed from WSL: verification by IP works with curl and Node 22, and untrusted clients are rejected.
- Required details from the probe: set `default_sni` to `HOST_IP`, because clients send no server name for an IP and the handshake otherwise fails. Mount the Caddyfile's folder, not the file, because Docker Desktop loses single-file bind mounts after an edit. Persist Caddy's `/data`, or every recreate makes a new CA. Limit protocols to HTTP/1.1 and HTTP/2, since only TCP is published.
- Trade-off: each client device must trust the root certificate once.

**Post-quantum posture**: TLS 1.3 only, set explicitly in the Caddyfile. Caddy 2.11 negotiates hybrid `X25519MLKEM768` with clients that offer it (verified with OpenSSL 3.5); older clients fall back to X25519. Certificates stay ECDSA P-256, because Caddy's internal issuer and mainstream clients do not yet support ML-DSA certificates.
- Upgrade path: move the CA to ML-DSA and require hybrid key exchange when Caddy and the clients in use support them.

**Token**: one shared bearer token, read from the file named by `MCP_TOKEN_FILE` and from a gitignored `secrets/` folder mounted read-only. A folder mount avoids Docker Desktop's stale single-file mounts, which file-based Compose secrets also use.
- A small `TokenVerifier` subclass compares bytes in constant time, after stripping the file's trailing newline. FastMCP's `StaticTokenVerifier` is documented as not for production.
- A missing, empty, or under-32-character token stops startup with a clear error, before the controller is built or any port opens. The token is never logged.
- Trade-off: revoking one client means rotating the token for all. Rotation is editing the file and restarting the service. Docs generate it with `openssl rand -hex 32`.

**Streamable HTTP, stateless mode**: `main()` runs `transport="http"` with `stateless_http=True`; there is no stdio path or transport switch.
- Rationale: no tool uses MCP session state, and clients survive a service restart without a dead session.
- Bind address and port come from `MCP_HOST` (default `127.0.0.1`) and `MCP_PORT` (default `9100`, outside the audio range). Running from source therefore stays loopback-only, and still needs a token.

**Health**: an unauthenticated `/healthz` route returns liveness only, with no speaker or version data. It serves the container health check and is not proxied by Caddy. Loopback health cannot detect a wrong bind address, so leg acceptance also checks the service through Caddy. Richer health reporting is Flight 3.

**Compose environment**: sets `MCP_HOST=0.0.0.0`, `AUDIO_PORT=8765`, and `PIPER_DATA_DIR` on the voices volume, and passes through every other documented variable.
- Rationale: without the first, Caddy gets 502 while the loopback health check still passes; without the second, the audio host picks port 8000 and speakers silently fail to fetch.

**Media folder**: an optional host folder is mounted read-only for `play_file`, defaulting to an empty one in the repo. Callers pass container paths. `play_file` is not enabled in the operator's current config, so nothing regresses.

**Rollback**: before leg 1 changes any code, the operator's gitignored `.mcp.json` is repointed from the working tree to `uvx` pinned at commit `89b35b1`, the last stdio version, with its current environment kept.
- Rationale: it runs the server from this checkout today, so leg 1 would otherwise break every new Claude Code session, and a backup of the same config would point at the same changed code.

**Image**: slim Python 3.12 base, non-root user with a configurable UID (default 1000, so it can read an owner-only token file), init process enabled, `.dockerignore` excluding secrets, `.git`, and local config. Piper voices go on a named volume, whose directory the image pre-creates with that user's ownership, downloaded on first use as today.

**Accepted until later flights**: concurrent calls can still interleave (Flight 2), `play_url`/`play_file` can outlive a client's timeout (Flight 2), playlists are lost on any restart and the speech cache on container recreation (Flight 3), and a restart during `say` or `play_url` can leave speakers regrouped or a queue not resumed (Flights 2 and 3). README states these.

**Verification apparatus**: a behavior test drives the endpoint with a FastMCP HTTP client using the exported CA and the real token, as a real agent does. It observes speakers independently through SoCo from the host venv, not through the service.
- Act path: `https://HOST_IP:8443/mcp`. Read path: SoCo `get_current_transport_info` and `get_current_track_info` (URI, position). An advancing position on a URI at `HOST_IP:8765` proves the fetch. The audio host logs no requests (`audio_host.py:log_message`), so logs are not used.
- The client trusts the CA exported with `docker compose cp`. `FastMCP Client(url, auth=..., verify=<ca>)` supports this.
- Off-PC access to 8443 is inferred, not proven, unless a second device is available: 8765 was reached by a speaker under the same firewall rule. The "client on the LAN" criterion stays open in the mission until a second device connects.
- Whether sound is audible needs the operator to confirm.

### Prerequisites
- [x] Docker Desktop and Compose available (29.10.2 / v5.8.1)
- [x] Ports 8443, 8765, 9100 free on WSL; 8443 and 8765 free on Windows (2026-12-22). The stdio server's audio host auto-picks from 8000 upward, so it does not collide.
- [x] Speaker-to-container fetch, IP-based TLS, and hybrid key exchange probed
- [x] FastMCP 4.1.0 provides HTTP transport, `TokenVerifier`, and `custom_route`
- [x] WSL reaches a container's published port on the PC's own LAN IP (probed)
- [x] Containers have outbound internet access for the first voice download (about 60 MB)
- [x] `uvx`-pinned stdio server connects in Claude Code, before leg 1 starts
- [x] Operator: DHCP reservation for `192.168.86.37` (operator reports it set in the router, 2026-12-23; not yet tested across a PC restart)
- [x] Operator available for the audible check in leg 2

---

## In-Flight

### Technical Approach
Startup configuration and the verifier go in a small leaf module, like `_urls.py`.
`server.py` gains `/healthz` and the HTTP run call, and attaches the verifier to the
module-level `mcp` in `main()` (verified to work after construction); tool functions
do not change. No business logic moves into it. New
repo-root files: `Dockerfile`, `.dockerignore`, `compose.yaml`, and a `caddy/`
folder. Real tokens and exported certificates are gitignored. Hardware-free tests
exercise the real ASGI app: token accepted, missing and wrong token refused,
startup refusals, health route, and tool listing over HTTP. They restore the global
`mcp.auth` afterwards, because other tests share that instance. The in-process smoke
scripts are unaffected.

Version goes to 0.7.0. README, `.env.example`, and CLAUDE.md change with the code,
including CLAUDE.md's claim that stdio serializes calls, which FastMCP's
worker-thread dispatch already undermines.

### Legs

> **Note:** These are tentative suggestions, not commitments. Legs are planned and created one at a time as the flight progresses. This list will evolve based on discoveries during implementation.

- [x] `https-service-container` - Authenticated HTTP server replacing stdio, image, Compose stack with TLS, tests, version, setup and migration docs. Includes building the image and reaching an authenticated tool list through Caddy, without driving speakers
- [x] `live-cutover` - Run the stack on this PC, pass the behavior test with the operator listening, then switch `.mcp.json` from the pinned stdio version to the endpoint, keeping the pinned entry until Claude Code is confirmed connected

---

## Post-Flight

### Verification
- Hardware-free suite passes.
- Behavior test `https-service-endpoint` passes on the real household.
- Claude Code in WSL lists the speakers through the new endpoint.
