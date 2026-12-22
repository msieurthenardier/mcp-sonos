# Leg: https-service-container

**Status**: completed
**Flight**: [Walking Skeleton](../flight.md)

## Objective
Replace the stdio server with an authenticated HTTP server, packaged as a Compose stack that serves it over HTTPS, with tests, docs, and version 0.7.0.

## Context
- The flight's Design Decisions are binding. They hold the probed Docker Desktop and Caddy details; read them all first.
- The operator's `.mcp.json` is already pinned to the last stdio commit. Do not touch it.
- A stdio server from that pin may be running and holding port 8000. Do not stop it.
- Bring the stack up with a throwaway token and `HOST_IP=192.168.86.37` for checking, under Compose project name `sonos-leg1`. Afterwards remove that project's containers, network, and volumes, and nothing else. Delete the throwaway token and any certificate you exported. Never overwrite a token file that already exists. Other containers on this machine are not yours.
- **Speakers are off limits in this leg.** Read-only discovery through `list_speakers` is allowed. Do not play, group, change volume, or reboot. The live test is leg 2.

## Acceptance Criteria
- [x] With `MCP_TOKEN_FILE` unset, empty, unreadable, or naming a file whose stripped content is under 32 characters, startup exits non-zero with an error naming `MCP_TOKEN_FILE`, before `SonosController` is constructed. The error never contains token content. Verify: unit tests.
- [x] Over the real HTTP app, a valid token lists all tools; a missing, wrong, or non-ASCII token gets 401; `/healthz` answers 200 without a token and reveals no speaker, version, or configuration data. Verify: unit tests.
- [x] No stdio path or transport switch remains in `mcp_sonos/`. Verify: `grep -rni stdio mcp_sonos/` finds nothing that describes current behavior.
- [x] `docker compose config` fails with a clear message when `HOST_IP` is unset. The rendered config publishes only 8443 and 8765, runs the service as a non-root user, has no token content, mounts `/media` and the secrets folder read-only, and sets the fixed values listed in the guidance. Unset optional variables stay unset in the container, not empty. Verify: run it.
- [x] The image builds, contains none of `.git`, `.env`, `.mcp.json`, `secrets/`, or exported certificates, and can write to the voices volume as its runtime user. Verify: inspect a container.
- [x] Inside the container, as its runtime user, `mcp_sonos.tts.synthesize` downloads the default voice and produces a WAV. No speaker is involved. Verify: run it once.
- [x] With the stack up, a FastMCP client from the host venv, trusting the exported root certificate, connects to `https://192.168.86.37:8443/mcp`, lists tools, and gets the five speakers from `list_speakers`. No token and a wrong token get 401. `/healthz` and `/.well-known/oauth-protected-resource` get 404. An untrusting client fails verification. Verify: run it.
- [x] `http://192.168.86.37:8765/` reaches the audio host from the PC (404, listing stays disabled). TLS 1.2 is refused: `curl --cacert <root.crt> --tls-max 1.2` fails while the same command without `--tls-max` succeeds. Verify: curl.
- [x] Recreating the stack without deleting volumes keeps the same root certificate. Verify: compare fingerprints.
- [x] Version is 0.7.0 and `tests/test_version.py` agrees. All affected tests pass.
- [x] README covers: prerequisites, creating the token, starting the stack, exporting and trusting the certificate, connecting Claude Code (including `NODE_EXTRA_CA_CERTS`), connecting from another device, token rotation, running from source, the optional media folder, migrating from `uvx` stdio (including pinning commit `89b35b1` to stay on it), and the known limits listed in the flight. `.env.example` and CLAUDE.md match the new behavior, and neither CLAUDE.md nor code comments (`playlists.py:has_active_session`) still say the transport serializes calls. CLAUDE.md states that the `_learned_seed_ips` invariant is unprotected until Flight 2.

## Implementation Guidance
- Put token loading and the verifier in one leaf module, following `_urls.py`. `mcp.auth` can be assigned after construction, because `http_app` reads it at call time.
- `mcp` is module-global and other tests use it, so tests that set `mcp.auth` must restore it. App tests need the lifespan running.
- Register `/healthz` once. Repeated `register_tools` calls in tests must not stack duplicate routes.
- Pass optional variables in Compose's valueless form (`- VAR`). `VAR: ${VAR:-}` sets empty strings, and `controller.py` and `_extract.py` crash on those at import.
- Fixed in Compose, never passed through: `MCP_HOST`, `MCP_PORT`, `AUDIO_PORT=8765`, `PIPER_DATA_DIR`, `MCP_TOKEN_FILE`, and `AUDIO_MEDIA_ROOT=/media`. A host-side `MEDIA_DIR` (default `./media`, kept with `.gitkeep`) is the mount source.
- Exported certificates go in `certs/`. Ignore the contents of `certs/` and `secrets/` in git and Docker. Do not let `.dockerignore` drop `README.md`, which the package build needs. README creates `secrets/` first, or Docker creates it owned by root, and makes the token file owner-only.
- `HOST_IP` drives Caddy's site address and `default_sni`; pass it as an environment variable instead of generating a Caddyfile.
- Compose waits for service health before starting Caddy, and both use `restart: unless-stopped`.
- The slim base has no curl, so the health check should use Python.
- Pin base images to at least a minor version.
- Claude Code reads `NODE_EXTRA_CA_CERTS` from the environment it starts in. Document that. Whether Claude Code accepts the CA is unproven until leg 2, so do not claim it was tested.
- Docs use generic example addresses, never this LAN's. No personal names or home paths.

---

## Post-Completion
Completion steps — status transitions, flight-log update, checking off in the parent flight, and commit — are Flight Control protocol, driven by the execution workflow. Not repeated here.
