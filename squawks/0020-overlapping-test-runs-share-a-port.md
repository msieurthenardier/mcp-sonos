# Squawk 0020: Overlapping test runs can pick the same audio port

**Status**: open
**Type**: defect
**Severity**: routine
**Reported**: 2026-12-24
**Completed**: —

## Report
Two test runs at the same time on one machine can fail with "Address already in use".
A single run passes, also when its files are split into parallel groups.

## Evidence
- `tests/test_resume.py::test_sigterm_leaves_the_music_saved_as_playing` starts a server
  process on a free port it looked up before; two runs can find the same one. It failed in
  15 of 20 runs of the same two files, four side by side.
- Likely fix: retry with another port when the process reports the port as taken.

## Corrective Action
—

## Verification
—

## Sign-Off
—
