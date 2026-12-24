# Squawk 0016: Two targets that follow the same speaker are never grouped

**Status**: completed
**Type**: defect
**Severity**: routine
**Reported**: 2026-12-23
**Completed**: 2026-12-23

## Report
With `detach=True`, playing on two speakers that both follow a third fails with
`GroupingError`. Example: Lounge and Patio both follow Kitchen, and the call names
Lounge and Patio. Lounge leaves the group, Patio is never moved, and the
confirmation times out. Found during Mission 05 Flight 2, leg 2; present in 1.1.0.

## Evidence
- `mcp_sonos/targeting.py:_plan_detach` — "if t in c0_original_members: continue"
  assumes the other target stays with `c0`. That holds only when `c0` coordinated
  the group. When `c0` was a follower, it leaves alone.
- `plan_target_group([GroupInfo("K", ("K","L","P"), "STOPPED")], ["L","P"], detach=True)`
  returns `unjoin=('L',)`, `join=()`, `final_members=('L','P')`.
- Likely fix: skip only when `c0` coordinated that group. One planner test.

## Corrective Action
- `mcp_sonos/targeting.py:_plan_detach`: another target is skipped as already
  with `c0` only when `c0` coordinated that group
  (`c0_is_coordinator and t in c0_original_members`). Otherwise it is unjoined
  and joined to `c0` like any other target.
- The same skip also dropped a target that coordinated the group `c0` was
  taken from; the one condition covers both.

## Verification
- `tests/test_targeting.py::test_targets_sharing_a_followers_group_are_moved_to_it`
  (two followers; follower plus their coordinator): both cases failed before
  the fix and pass after.
- A one-off simulation of every four-speaker topology and ordered target set
  (2624 plans) ended with the planned membership in every case.
- Full suite: 518 passed. Not run against hardware.

## Sign-Off
Independent Reviewer: `[HANDOFF:confirmed]` on 2026-12-23, as part of the Flight 02 review.
Commit: branch `flight/02-shared-control` (see its PR).
