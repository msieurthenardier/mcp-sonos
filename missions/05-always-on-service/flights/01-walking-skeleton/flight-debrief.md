# Flight Debrief: Walking Skeleton

**Date**: 2026-12-23
**Flight**: [Walking Skeleton](flight.md)
**Status**: landed
**Duration**: 2026-12-22 - 2026-12-23
**Legs Completed**: 2 of 2
**Plugin version**: 2.0.0

## Outcome
Objective met. The service runs in a container on the operator's PC, serves MCP over HTTPS with a required token, and has replaced stdio. The operator uses it from Claude Code in WSL and from a Windows client.

| Criterion | Result |
|---|---|
| A LAN client connects with a token and controls the speakers | **Open.** Works from WSL and Windows on the host PC. A phone reached the endpoint, but no authenticated client on a second device has been tested |
| Missing or wrong token refused; no start without a token | Met |
| Finds the speakers; hosted audio is audible | Met, confirmed by ear on Kitchen |
| stdio gone; docs cover setup and migration | Met |

## Findings

**Worked**
- Probing the risky premises before design (speaker-to-container fetch, IP certificates, reaching the published port from WSL) meant leg 01 needed no redesign.
- Splitting a hardware-free build from an interactive cutover kept the operator's old setup working until the new one was proven. Pinning `.mcp.json` first made rollback independent of the working tree.

**Did not work**
- **A real client failed after landing.** Under WSL2 mirrored networking, Windows times out on `HOST_IP` and only reaches `localhost`, which the certificate did not cover. Planning never listed which clients would connect, and every client check ran from WSL, so the behavior test passed anyway. Fixed by adding `localhost` to the Caddy site.
- **A private CA costs more than "trust the root once".** Trust is separate for Windows, WSL, Node and each device. Windows clients that insist on revocation checking also fail, because the CA publishes no revocation information (seen with Windows `curl` at its defaults). The README does not mention that.
- **Announcing on a follower can start its old queue** (squawk 0012, predates the flight). It surfaced only because the operator asked for a repeat on a grouped speaker; the spec used an ungrouped one.

**Debt**
- The image resolves unpinned dependencies: 4.2.11 of FastMCP against 4.1.0 in the venv (squawk 0011).
- `/healthz` covers only the MCP app. A dead audio host, proxy or certificate would go unnoticed.
- No automated check covers `compose.yaml` or the Caddyfile (published ports, default 404, TLS 1.3, variable pass-through). The `localhost` address has no behavior-test step.
- `compose.yaml` fixes the project name and ports, and that stack is now live. Rebuilding it for tests interrupts real clients.

**Test metrics** (one run, 2026-12-23): 234 passed, 0 failed, 0 skipped, no flakes; 10.2 s. Sortie 01 had 213 tests in about 2.8 s.
- The new `test_http_server.py` adds about 4.9 s, of which `test_module_entry_point_exits_nonzero` takes 2.6 s. It is the only check of that exit path, so it stays.
- The other 213 tests now take about 5.3 s. Cause not isolated; the FastMCP 4 upgrade is a guess.

## Methodology Observations
- **Flight planning does not ask who the clients are.** `/mission-control:flight` (Phases 3-4) requires auditing the test apparatus and checking for port conflicts, but nothing asks for the client platforms of a networked deliverable or for a check from outside the development environment. Expected: a prompt for both. Cost: the operator hit a connection failure after landing, and a fix, review and restart followed. Plugin 2.0.0.
- **Behavior test: an operator can redirect a checkpoint, but the skill has no path for it.** In `/mission-control:behavior-test` (Phase 4), the operator asked for the audible step on another speaker. The Orchestrator ran it directly, which bends the Executor/Orchestrator separation. Expected: a rule for operator-directed variations. Cost: small, but the run mixes two speakers in one checkpoint. Plugin 2.0.0.
- **Behavior test specs have no rule for steps that destroy evidence.** Recreating containers discarded the logs a later step searched; it was caught mid-run. Expected: an authoring check in `AUTHORING.md`. Cost: a mid-run spec change. Plugin 2.0.0.
- **The debrief was recommended before merge, but the PR merged first** (`/mission-control:agentic-workflow`, Phase 3), so it needed its own branch and PR. Cost: small. Plugin 2.0.0.

## Action Items

**Flight 2 planning**
- [ ] Pin dependencies first and align the venv with the image (squawk 0011).
- [ ] Fix squawk 0012 with the resume work: resume must depend on the coordinator, never a follower's `PLAYING`. Add a behavior-test step that announces on a follower.
- [ ] Assume no caller identity: one shared token, stateless transport, NATed source addresses. Key ownership and cancellation by speaker or operation, and have callers poll rather than hold a request open.
- [ ] Decide how to run a test stack beside the live one (project name and ports as settings).
- [ ] Name each client platform in the acceptance criteria, with its address and trust method. Require an authenticated second-device check, which closes the open criterion.

**Flight 3 planning**
- [ ] Test Docker restart, Windows reboot and sleep, not just container recreation. Check the DHCP reservation then too.
- [ ] Define "healthy" from a client's side: audio host, proxy and certificate included.
- [ ] Save voice items by relative reference, because their URLs embed `HOST_IP`. Treat the certificate authority volume as data that must survive.

**Small items**
- [x] README: say that Windows clients with strict revocation checking reject the private certificate, and what to do (squawk 0014).
- [x] `https-service-endpoint` spec: add a step for a Windows client on `localhost`, and change its status from `draft` now that it has passed (squawk 0015).
