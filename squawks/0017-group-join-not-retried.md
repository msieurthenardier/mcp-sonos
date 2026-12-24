# Squawk 0017: `group` does not retry a refused join

**Status**: completed
**Type**: defect
**Severity**: routine
**Reported**: 2026-12-24
**Completed**: 2026-12-24

## Report
A speaker can refuse a join shortly after a regroup (UPnP error 1001, seen once on
hardware during `say(["all"])`). Every other join is retried once after a fresh
view. The `group` tool is not, so it can fail where the others recover.
Found in the Mission 05 Flight 2 debrief, by reading.

## Evidence
- `mcp_sonos/controller.py:group` — "m.join(coord)" calls SoCo directly.
- `mcp_sonos/controller.py:_join` is the shared helper with the retry.
- Likely fix: call `_join`. One test with a fake that refuses the first join.

## Corrective Action
`group` now joins through `SonosController._join`, which retries a refused join once after a fresh view.

## Verification
`tests/test_announcements.py::test_a_refused_join_is_tried_again[group]` passes (unit; not tried on hardware).

## Sign-Off
Independent Reviewer: `[HANDOFF:confirmed]` on 2026-12-24, as part of the Mission 05 Flight 03 review.
Commit: branch `flight/03-durability` (see its PR).
