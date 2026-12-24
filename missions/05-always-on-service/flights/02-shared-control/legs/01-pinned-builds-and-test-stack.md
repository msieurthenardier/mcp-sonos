# Leg: pinned-builds-and-test-stack

**Status**: completed
**Flight**: [Shared Control](../flight.md)

## Objective
Make every image build install the same locked packages, bring the development venv to those versions, and let a second stack run beside the live one on its own ports.

## Context
- DD-11 and DD-12 are binding. This leg completes [squawk 0011](../../../../../squawks/0011-unpinned-image-dependencies.md).
- **The live stack (Compose project `mcp-sonos`) is in use.** Never build, restart, stop or recreate it. Every `up`, `build`, `down` or `exec` here names `-p mcp-sonos-test`. Reading the live stack (`pip freeze`, `ps`) is fine.
- **Speakers are off limits**, except the read-only `list_speakers`. The test stack must have a seed address, because an unseeded scan can disturb playback on this host.

## Acceptance Criteria
- [x] `requirements.lock` and `requirements-dev.lock` are committed, hashed, and state the command that regenerates them. Every package in both the live image and the lock has the live image's version. Verify: compare with the live container's `pip freeze`.
- [x] The image installs only from `requirements.lock` with `--require-hashes`, then the package without resolving anything or using build isolation. The dependency layer is reused after a change to `mcp_sonos/` only. Verify: build, compare `pip freeze` with the lock, touch a source file, build again.
- [x] Changing `pyproject.toml` dependencies without regenerating the lock is caught. Verify: a unit test that each runtime dependency is in the lock at a version its range allows.
- [x] With neither port variable set, the rendered `docker compose config` is unchanged from `main`. With `SERVICE_HTTPS_PORT=8444` and `SERVICE_AUDIO_PORT=8766` it publishes only those, and `AUDIO_PORT` in the container is 8766. Verify: diff the rendered configs.
- [x] `.env.test` is gitignored, and `.env.test.example` documents it, including the seed address. Verify: `git check-ignore .env.test`.
- [x] The test stack comes up healthy beside the live one. Through `https://HOST_IP:8444/mcp`, a FastMCP client trusting the test stack's own root certificate lists the tools and the five speakers, a wrong token gets 401, and TLS 1.2 is refused. `http://HOST_IP:8766/` answers 404. Verify: run it.
- [x] The live stack was not touched: same container IDs and start times before and after. Verify: `docker inspect`.
- [x] The venv matches `requirements-dev.lock` with the package installed editable, and the full unit suite passes in it.
- [x] README covers the test stack, the port variables, and updating the lock files. CLAUDE.md's setup commands and deployment section, and `.env.example`, match. Squawk 0011 has its corrective action and verification filled in and status `completed`; leave Sign-Off for the Flight Director.

## Implementation Guidance
- `.dockerignore` is an allow-list. Admit the lock file.
- Compile for Python 3.12 with `--universal`, so other CPU types and macOS keep working. Hatchling must be in the runtime lock for `--no-build-isolation`; do not add it to the package's own dependencies.
- Before changing `.venv`, check that no running process uses it. If one does, stop and report.
- Create the local `.env.test` from `.env`, plus the ports and `SONOS_IPS`. One speaker's address is in `/tmp/kitchen-ip-1000`. Never print either env file or the token. Export the test certificate to `certs/` under its own name; do not overwrite `certs/root.crt`.
- `MEDIA_DIR` in `.env.test` keeps pointing at the real folder; it is mounted read-only.
- Leave the test stack's volumes in place at the end, but stop it with `down` (never `-v`). Later legs reuse it.
- Run `pip-audit` on the runtime lock and report findings. Do not change versions because of them without asking.
- Docs use generic addresses, never this LAN's.

---

## Post-Completion
Completion steps are Flight Control protocol, driven by the execution workflow.
