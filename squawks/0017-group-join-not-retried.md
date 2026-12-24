# Squawk 0017: `group` does not retry a refused join

**Status**: open
**Type**: defect
**Severity**: routine
**Reported**: 2026-12-24
**Completed**: —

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

## Verification

## Sign-Off
