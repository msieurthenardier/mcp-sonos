# Squawk 0018: An old leg file contains a machine user name

**Status**: completed
**Type**: servicing
**Severity**: routine
**Reported**: 2026-12-24
**Completed**: 2026-12-24

## Report
A scratch path in a Sortie 01 leg file includes the author's machine user name,
against the project rule that artifacts carry no operator identity.

## Evidence
- `sorties/01-dj-voice-segments/legs/02-hardware-dj-run.md`, Implementation
  Guidance, step 3: the log path under `/tmp`.
- Likely fix: replace the path with `<scratch directory>/dj-smoke-{n}.log`.

## Corrective Action
Replaced the path in Implementation Guidance step 3 with `<scratch directory>/dj-smoke-{n}.log`. Git history still holds the old text.

## Verification
A search of the tracked and untracked files for the machine user name finds nothing.

## Sign-Off
Independent Reviewer: `[HANDOFF:confirmed]` on 2026-12-24, as part of the Mission 05 Flight 03 review.
Commit: branch `flight/03-durability` (see its PR).
