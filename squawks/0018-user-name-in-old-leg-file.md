# Squawk 0018: An old leg file contains a machine user name

**Status**: open
**Type**: servicing
**Severity**: routine
**Reported**: 2026-12-24
**Completed**: —

## Report
A scratch path in a Sortie 01 leg file includes the author's machine user name,
against the project rule that artifacts carry no operator identity.

## Evidence
- `sorties/01-dj-voice-segments/legs/02-hardware-dj-run.md`, Implementation
  Guidance, step 3: the log path under `/tmp`.
- Likely fix: replace the path with `<scratch directory>/dj-smoke-{n}.log`.

## Corrective Action

## Verification

## Sign-Off
