# Leg: live-cutover

**Status**: completed
**Flight**: [Walking Skeleton](../flight.md)

## Objective
Run the stack on the operator's PC, prove it on the real speakers, and move this project's Claude Code connection from pinned stdio to the HTTPS endpoint.

## Context
- Interactive leg: the Flight Director runs it with the operator. Code changes, if any are needed, go to a Developer.
- `.mcp.json` is pinned to the last stdio commit. That entry is the rollback.
- The operator must agree before anything audible plays.

## Acceptance Criteria
- [x] The stack runs under its normal project name with a newly generated token and the PC's LAN IP, following only the README. Any gap in the README is fixed — verify: service healthy, ports 8443 and 8765 published
- [x] The voice model is on the stack's voices volume — verify: one in-container synthesis
- [x] `/mission-control:behavior-test https-service-endpoint` passes, with the operator confirming the announcement was audible
- [x] Claude Code accepts the private certificate — verify: a second, temporary server entry shows Connected while the stdio entry stays in place
- [x] `.mcp.json` uses the endpoint, and a new Claude Code session lists the five speakers through it — verify: operator starts a session
- [x] No token or certificate appears in `git status` or in any committed file
- [ ] *(Optional, needs a second LAN device)* Step 11 of the behavior test passes. Otherwise the mission's "client on the LAN" criterion stays open.

## Implementation Guidance
- Order matters: stack, voice, behavior test, certificate check, then the switch. Any failure before the switch leaves the current setup untouched.
- `NODE_EXTRA_CA_CERTS` is read when Claude Code starts, so the running session cannot prove it. Use a separate `claude` process started with the variable set.
- Keep the token out of `.mcp.json` by referencing an environment variable, if Claude Code expands it in headers. Confirm that rather than assume it.
- Rollback: restore the pinned stdio entry and run `docker compose down`, keeping volumes.

---

## Post-Completion
Completion steps — status transitions, flight-log update, checking off in the parent flight, and commit — are Flight Control protocol, driven by the execution workflow. Not repeated here.
