# Squawk 0025: CLAUDE.md setup does not mention the Python limit

**Status**: open
**Type**: servicing
**Severity**: routine
**Reported**: 2026-12-25
**Completed**: —

## Report
Since 1.4.0 the package needs Python 3.10 to 3.13. The one-time setup in CLAUDE.md does not
say so, and fails on a machine whose `python3` is 3.14. The README is correct.

## Evidence
- `CLAUDE.md`, Commands — `python3 -m venv .venv`, with no version.
- `pyproject.toml` — `requires-python = ">=3.10,<3.14"`, because of `kokoro-onnx`.
- From the [Sortie 03 debrief](../sorties/03-voice-library/flight-debrief.md).

## Corrective Action
—

## Verification
—

## Sign-Off
—
