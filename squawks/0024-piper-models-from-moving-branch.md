# Squawk 0024: Piper models are fetched from a moving branch

**Status**: open
**Type**: servicing
**Severity**: routine
**Reported**: 2026-12-25
**Completed**: —

## Report
Piper models are downloaded from Hugging Face's `main` branch, but the default ones are
checked against fixed hashes. If upstream replaces such a file, a fresh install refuses it
and cannot speak in the default voice. Installs that have the models are not affected.

## Evidence
- `mcp_sonos/tts.py:HF_BASE` — `.../rhasspy/piper-voices/resolve/main`; the hashes are in
  `PINNED_HASHES` in the same file.
- Likely fix: put a commit id in place of `main`, one whose files match `PINNED_HASHES`.
  The same address serves unpinned `PIPER_VOICE` names, so voices added upstream later
  would need the commit id raised; say so beside the constant.
- From the [Sortie 03 debrief](../sorties/03-voice-library/flight-debrief.md).

## Corrective Action
—

## Verification
—

## Sign-Off
—
