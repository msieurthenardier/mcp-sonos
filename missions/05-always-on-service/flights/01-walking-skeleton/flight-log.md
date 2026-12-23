# Flight Log: Walking Skeleton

**Flight**: [Walking Skeleton](flight.md)

## Leg Progress

### https-service-container
**Status**: landed
**Started**: 2026-12-22
**Completed**: 2026-12-22T11:17-06:00
**Changed**: stdio replaced by stateless Streamable HTTP with a required bearer token and `/healthz`; image, Compose stack with Caddy TLS 1.3, tests, setup and migration docs; version 0.7.0.
**Files**: new `mcp_sonos/_startup.py`, `tests/test_http_server.py`, `Dockerfile`, `.dockerignore`, `compose.yaml`, `caddy/Caddyfile`, `media/.gitkeep`; edited `mcp_sonos/server.py`, `mcp_sonos/__init__.py`, `mcp_sonos/playlists.py` (docstring only), `tests/test_version.py`, `.gitignore`, `.env.example`, `README.md`, `CLAUDE.md`; this log and the leg's status.
**Verified**:
- Token refusals (unset, empty variable, missing, directory, unreadable, empty, short, short after strip, non-ASCII), controller not constructed, no token content in errors, real-app tool listing, 401 cases, `/healthz`: `tests/test_http_server.py`. With the version, voice-item and session-fallback tests, 64 passed. The full suite was not run.
- `grep -rni stdio mcp_sonos/` matches nothing.
- `docker compose config`: fails naming `HOST_IP` when unset; publishes 8443 and 8765; service `user: "1000"`; no token content; `/media` and secrets read-only; fixed values present; unset optional variables are absent from the container environment; values in an env file are passed through.
- Image: `/app` holds only `README.md`, `mcp_sonos`, `pyproject.toml`; no `.git`, `.env`, `.mcp.json`, `secrets/` or exported certificate; runtime user wrote to `/data/voices`.
- In-container `synthesize` as uid 1000 downloaded the default voice and wrote a 22050 Hz WAV. No speaker involved.
- Stack up (project `sonos-leg1`): FastMCP client from the host venv with the exported root listed 35 tools and the five speakers without errors; no token and wrong token 401 (curl); `/healthz`, `/` and `/.well-known/oauth-protected-resource` 404; untrusting client and curl failed verification.
- Audio port answered 404; `--tls-max 1.2` failed with a protocol-version alert while the same request without it connected.
- `up -d --force-recreate` kept the same root certificate fingerprint; the client worked again.
- Token had zero matches in the stack logs.
- Cleanup: `sonos-leg1` containers, network, volumes and image removed; throwaway token, exported certificates and the then-empty `secrets/` and `certs/` removed. The server on port 8000 was left running. No speaker was played, grouped, or changed.
- Not verified: Claude Code against the endpoint (leg 2), access from a second device, the trust-store and token-rotation commands in README, and speakers fetching audio (leg 2).
**Review fixes**: the token must be printable ASCII without spaces (`_startup.py`, two new refusal cases); removed the `/healthz` registered-once test, which could not fail for its stated reason; the subprocess test now only checks the module entry point's failing exit (the `unset` case keeps the message and no-controller checks); README drops the async-wrapping roadmap item and adds the Caddy restart on update, the Docker Engine 25 minimum, and the `ufw` caveat; CLAUDE.md token rule updated. `tests/test_http_server.py` and `tests/test_version.py` rerun and pass. No containers started.

### live-cutover
**Status**: completed
**Started**: 2026-12-22
**Completed**: 2026-12-23
**Changed**: the stack runs on the operator's PC under its normal project name, and this project's Claude Code connection uses the HTTPS endpoint. No code changed.
**Verified**:
- Behavior test `https-service-endpoint`: 10 of 10 required steps passed ([run log](../../../../tests/behavior/https-service-endpoint/runs/2026-12-22-20-12-10.md)). The operator confirmed hearing the announcement on Kitchen, not Patio.
- Claude Code 2.1.355 connects with `NODE_EXTRA_CA_CERTS` and a header that expands `${SONOS_MCP_TOKEN}`, and fails without the CA. The operator started a new session and saw all five speakers.
- `.mcp.json`, `.env`, `secrets/` and `certs/` are gitignored.
- Not verified: access from a second device (step 11), so the "client on the LAN" criterion stays open in the flight and the mission. The DHCP reservation is set per the operator but untested across a PC restart.

---

## Decisions
- A non-ASCII token file is refused at startup: an HTTP header cannot carry it reliably, so it would only produce unexplained 401s.
- `.dockerignore` is an allow-list, so nothing outside the package build reaches the image.

## Anomalies
- Announcing on Kitchen, a follower in a stopped group, started an old track from Kitchen's own queue. Stopped and regrouped by hand; logged as squawk 0012.
- A stopped group's followers report `PLAYING` with an `x-rincon:` URI, so a follower's own transport state says nothing about whether it is audible.
- The image resolves dependencies at build time (no lock file). It installed FastMCP 4.2.11; the host venv and unit tests use 4.1.0. The live checks above ran against 4.2.11.
- README previously said a `.env` file is read when running from source. Nothing loads it; the text now says so.
- An unauthenticated `GET /mcp` answers 405, not 401 (stateless mode routes before auth). `POST` answers 401.

---

## Flight Director Notes
- `https-service-container` tiered **high-risk**: security surface (authentication, TLS, published ports) and a breaking interface change (stdio removed). The Developer reviews the design first.
- Before leg 1, the gitignored `.mcp.json` was pinned to `uvx` at commit `89b35b1` and confirmed connected, so the rollback path does not depend on this working tree.
- Flight review ran after leg 01, because leg 02 is interactive. Confirmed with no blocking issues; seven non-blocking findings were fixed and re-checked. Full suite: 234 passed.
- Unpinned image dependencies logged as squawk 0011 and deferred to Flight 02 planning. The suite passed on both FastMCP 4.1.0 and 4.2.11.
- Squawk 0012 predates this flight and was left open rather than fixed here. It belongs with the pause, stop and resume work in Flight 02.
- Landed with the second-device check open: the leg marks it optional, and the mission criterion stays unchecked until it is done.
- Rollback: pin `.mcp.json` to `uvx` at commit `89b35b1` again and run `docker compose down`, keeping volumes.
- After landing, the operator connected a Windows client on the same PC. Windows times out on `HOST_IP` under mirrored networking, which leg 02 never tested. Fixed by adding `localhost` to the Caddy site and a README note; reviewed with no blocking issues. Verified over HTTPS: 401 without a token from Windows using its own certificate store, and `list_speakers` through both addresses from WSL.
- The operator's phone reached the endpoint (certificate warning shown), so it is reachable from another device. An authenticated client on a second device is still untested.
