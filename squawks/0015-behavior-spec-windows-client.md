# Squawk 0015: HTTPS behavior test has no Windows client step and is still `draft`

**Status**: completed
**Type**: servicing
**Severity**: routine
**Reported**: 2026-12-23
**Completed**: 2026-12-23

## Report
Every client step in `https-service-endpoint` runs from WSL. It passed while a
Windows client on the same PC could not connect. The `localhost` address added
to fix that has no step. The spec also still says `draft` after a passing run.

## Evidence
- `tests/behavior/https-service-endpoint.md` — "Client steps run on the PC";
  "**Status**: draft".
- [Flight debrief](../missions/05-always-on-service/flights/01-walking-skeleton/flight-debrief.md),
  "A real client failed after landing".

## Corrective Action
Added the Windows client step and marked the spec active.
Files touched:
- `tests/behavior/https-service-endpoint.md`: status `draft` -> `active`; new
  required step 10 (Windows client on `localhost`); restore-volume and log search
  moved from 10 to 11, so the search covers the Windows traffic; the optional
  second-device step is now 12 and says to POST; Intent, Preconditions and Observables updated to
  match.
- Past run logs and the leg are unchanged. The 2026-12-22 run used the old
  numbering, where step 10 was restore-volume and log search and step 11 was the
  optional second-device step, and it did not cover a Windows client.

## Verification
- Read the diff: steps run 1-12, and the step references in the spec match.
  No Python changes, so no test run.
- The spec was not run for this change. The coordinator reports running the new
  step's requests successfully on 2026-12-23.

## Sign-Off
Independent Reviewer: `[HANDOFF:confirmed]` on 2026-12-23, after one
fix: steps 10 and 12 now say to POST, because a plain request gets 405.
Commit: branch `flight/01-walking-skeleton-debrief` (see its PR).
