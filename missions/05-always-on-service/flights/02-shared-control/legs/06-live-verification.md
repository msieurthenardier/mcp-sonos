# Leg: live-verification

**Status**: completed
**Flight**: [Shared Control](../flight.md)

## Objective
Prove the release on real speakers through the real endpoint, from two clients and a second computer, then update the live service.

## Context
- Interactive. The operator agreed to speaker sessions on any speaker without being asked each time, and has a second computer.
- The test stack and the live stack do not know about each other: the live one stays idle on the speakers under test.
- Updating the live service clears its playlists.

## Acceptance Criteria
- [x] `/mission-control:behavior-test shared-control` passes on the test stack at 1.2.0.
- [x] `/mission-control:behavior-test music-library-playback` passes on the test stack at 1.2.0.
- [x] The live stack is updated with the operator's go-ahead, is healthy at 1.2.0, and lists five speakers over HTTPS. The token and root certificate are unchanged.
- [ ] *(Deferred to Flight 3 by the operator, 2026-12-24; not done)* From the second computer, an MCP client with the root certificate in its own trust store connects to `https://HOST_IP:8443/mcp`, lists the speakers, and changes one speaker's volume, seen through SoCo. A request without the token gets 401.
- [x] Squawks 0012 and 0016 are signed off.

---

## Post-Completion
Completion steps are Flight Control protocol, driven by the execution workflow.
