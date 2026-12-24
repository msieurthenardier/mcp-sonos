# Squawk 0019: `playlist_stop` can answer `running: true`

**Status**: open
**Type**: defect
**Severity**: routine
**Reported**: 2026-12-24
**Completed**: —

## Report
`playlist_stop` can return `"stopped": true` together with `"running": true`. The music
has stopped; an agent reading `running` may think it has not.

## Evidence
- `mcp_sonos/playlists.py`, `PlaybackSession.to_dict`: `running` is whether the worker
  thread is alive, and `PlaylistManager.stop` copies it before the worker has ended.
- Also in 1.2.0. Seen in `tests/behavior/restart-recovery/runs/2026-12-24-04-24-06.md`.
- Likely fix: `stop` reports `running: false` when the stop was confirmed.

## Corrective Action
—

## Verification
—

## Sign-Off
—
