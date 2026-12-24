# Behavior Test: HTTPS Service Endpoint

**Slug**: `https-service-endpoint`
**Status**: active
**Created**: 2026-12-22
**Last Run**: 2026-12-22 (pass)

## Intent
Verifies that the containerized service is reachable over trusted HTTPS, refuses
unauthorized callers, finds the real household, and hosts audio the speakers can
fetch. Unit tests cannot show Docker port publishing, certificate trust, or a real
speaker fetching from a container. Client steps run on the PC (from WSL, except
step 10 from Windows), so only the optional last step proves access from another
device.

## Preconditions
- The Compose stack is running, with `HOST_IP` set to the PC's LAN IP.
- The root certificate is exported with `docker compose cp caddy:/data/caddy/pki/authorities/local/root.crt <evidence dir>/`, and the token file is readable by the Executor. The token must never appear in evidence or the run log.
- The voice model is already on this stack's voices volume, primed by running `mcp_sonos.tts.synthesize` once in the service container, so step 7 does not include its download.
- The household is on. Patio is idle and ungrouped. *Active check*: step 1.
- The operator is present to confirm the announcement is audible.
- For step 10, the root certificate is trusted in the Windows user store. The step is skipped on a host that is not WSL2.

## Observables Required
- http (status codes and MCP results, via curl and a FastMCP HTTP client that trusts the exported certificate, and `curl.exe` with the Windows user store in step 10)
- speaker state (transport state, URI, position, volume, via SoCo from the host venv, independent of the service)
- shell (container state and logs, via Bash)

## Steps

| # | Actions | Expected Results |
|---|---------|------------------|
| 1 | Record Patio's group, transport state, URI, and volume via SoCo. Show the Compose stack's status. | Patio is standalone and not playing. The service is healthy, and only ports 8443 and 8765 are published. |
| 2 | Request the endpoint over HTTPS without trusting the root certificate, then with it. | The first fails certificate verification. The second completes the TLS handshake. |
| 3 | POST an MCP request to `/mcp` with no token, then with a wrong token. | Both return 401, with no tool or speaker data. |
| 4 | Request `/healthz` through the HTTPS endpoint. | 404. The health route is internal. |
| 5 | Connect the MCP client with the valid token. List tools, then call `list_speakers`. | The client connects. Exactly Dining Room, Fireplace Room, Kitchen, Lounge, and Patio are listed, none with an `error`. |
| 6 | Through the client, set Patio's volume to 15. Read it via SoCo. | SoCo reports 15. |
| 7 | Run one script that calls `say` on Patio through the client, with a sentence lasting at least 5 seconds, while a parallel thread polls Patio via SoCo every 0.5 s. | Patio reaches PLAYING with a URI at `HOST_IP:8765`, and its position advances. The call returns without error. The operator confirms the speech was audible. |
| 8 | Count the token's occurrences in both services' logs without printing it, because recreating discards them. Then recreate both containers with `docker compose up -d --force-recreate`. When healthy, call `list_speakers` again from the same client configuration. | The call succeeds with the same five speakers and no certificate or token change. |
| 9 | Run a one-off service container with an empty token path: `docker compose run --rm --no-deps -e MCP_TOKEN_FILE= <service>`. | It exits non-zero with an error naming the missing token setting. |
| 10 | From Windows on the same PC, use `curl.exe --ssl-revoke-best-effort` to POST an MCP request to `https://localhost:8443/mcp` with no token, then to call `list_speakers` with the token, feeding the `Authorization` header through standard input (`-H @-`) so the token is not on a command line or in evidence. | Without the token, 401. With it, 200 and the same five speakers as step 5. Certificate verification is never disabled. |
| 11 | Restore Patio's recorded volume. Search the service and proxy logs for the token without printing it. | Volume matches step 1. The token has zero matches, here and in the count from step 8. |
| 12 | *(Optional, needs a second LAN device.)* From that device, POST an MCP request to `https://HOST_IP:8443/mcp` with the root certificate trusted and no token. | 401, proving the endpoint is reachable from outside the PC. |

## Out of Scope
- Concurrent clients, stopping during playback, and long calls (Flight 2).
- Playlists surviving restarts and unattended recovery (`restart-recovery`).
