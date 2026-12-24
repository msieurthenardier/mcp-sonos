# Leg: hardware-verification

**Status**: completed
**Flight**: [Durability](../flight.md)

## Objective
Both behavior tests pass on real speakers against the test stack, after the flight's code review.

## Context
- The Flight Director runs this leg; code fixes go to the flight's Developer. The live stack is not touched.
- The speakers may be used without asking (operator, 2026-12-23), at volume 10 to 14. Groups and volumes are restored afterwards.
- A Docker network cut also separates the service from its HTTPS front, so no call can be made during one.

## Acceptance Criteria
- [x] The test stack runs this branch, is healthy, has its own state and speech volumes, and its seed address answers.
- [x] `/mission-control:behavior-test restart-recovery` passes.
- [x] `/mission-control:behavior-test shared-control` passes, steps 11 to 13 included.
- [x] Every fix made here has a unit test, and the full suite passes afterwards.
- [x] Speakers are back at their saved groups and volumes, the test stack is stopped with its volumes kept, and the live stack was not restarted (compare its start time).

---

## Post-Completion
Completion steps are Flight Control protocol, driven by the execution workflow.
