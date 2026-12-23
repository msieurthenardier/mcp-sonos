# Squawk 0014: README omits that strict Windows clients reject the private certificate

**Status**: completed
**Type**: servicing
**Severity**: routine
**Reported**: 2026-12-23
**Completed**: 2026-12-23

## Report
Some Windows programs refuse a certificate whose revocation status they cannot
check. The service's private authority publishes no revocation information, so
they fail even with the root trusted. The README's Windows note does not say so.

## Evidence
- 2026-12-23, root trusted in the Windows user store: `curl.exe` to
  `https://localhost:8443/mcp` failed with `CRYPT_E_NO_REVOCATION_CHECK
  (0x80092012)`. With `--ssl-revoke-best-effort` it got the expected 401.
- `README.md`, step 4 — "The exception is a client running in Windows".

## Corrective Action
Added two sentences to the Windows note: why strict clients reject the
certificate, and to relax only the revocation check.
Files touched:
- `README.md`: step 4, Windows note.

## Verification
- The diff adds only those two sentences. No Python changes, so no test run.
- The behavior itself rests on the 2026-12-23 observation in Evidence; it was
  not rerun for this change.

## Sign-Off
Independent Reviewer: `[HANDOFF:confirmed]` on 2026-12-23, with no issues.
Commit: branch `flight/01-walking-skeleton-debrief` (see its PR).
