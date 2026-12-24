# Behavior Test: Restart Recovery

**Slug**: `restart-recovery`
**Status**: active
**Created**: 2026-12-23
**Last Run**: 2026-12-24-05-16-04 (selected checkpoints, pass)

## Intent
Verifies that playlists survive a crash, a restart and a network drop, and that music
carries on only where it should. Unit tests use fakes, which cannot show how a real
speaker behaves when its audio source vanishes and returns.

## Preconditions
- The test stack runs on ports 8444 and 8766 (*active check*: containers of project `mcp-sonos-test` are healthy), with a music folder holding an album of 4 or more songs, each over 3 minutes and in FLAC, so that a speaker cannot buffer a whole song.
- Nothing uses the live service on the speakers under test.
- Groups and volumes of all speakers are saved with `targeting_smoke.py save-state`.
- The token never appears in evidence.

## Observables Required
- http (tool results from a FastMCP HTTP client)
- speaker state (transport state, media URI, position, volume, group, via SoCo from the host venv, independent of the service)
- shell (`docker inspect` for restart count and health, files in the test volumes)

## Steps

Set every speaker to volume 10 first. Poll the speakers under test every 0.5 s.
Start every stop, cut and crash with at least 2 minutes of the song left, unless the
step says otherwise. "Crash" means sending signal 9 to the service process from a shell
inside its container (find it through `/proc`; the image has no `ps`).
"Cut" means `docker network disconnect` of the `sonos` test container; "restore" is
the matching `connect`, with its service alias.

| # | Actions | Expected Results |
|---|---------|------------------|
| 1 | Build a playlist of a spoken item, two songs, a spoken item, and a song. Play it on Kitchen. When the first song has played for 30 s, crash the service. | The container restarts unaided (restart count rises by 1) and is healthy within 60 s. Kitchen never leaves `PLAYING`, and its position never jumps back. |
| 2 | Call `playlist_get` and `playlist_status`. Seek to 10 s before the song's end via SoCo and wait. | The items and their order are unchanged. The status shows the playlist running on the right item. The current item ends without repeating any part. The next item then plays once, and so does the one after it. |
| 3 | During a song, stop the `sonos` container for 90 s, then start it. | Kitchen falls silent, then plays the same song again within 60 s of the start, from no later than where it stopped and at most 15 s before where it was when the container stopped. |
| 4 | Call `playlist_stop`, and crash the service as soon as the call returns. Watch for 60 s after it is healthy. | Kitchen stays stopped. The playlist still exists. |
| 5 | Play again, call `pause`, crash the service, wait until healthy, watch for 20 s, then call `resume`. | Kitchen stays paused until `resume`, then continues within 5 s of where it was, and the playlist goes on to the next item. |
| 6 | Play again. Stop the container, start other audio on Kitchen via SoCo, start the container. Watch for 60 s. | The other audio plays on, untouched. |
| 7 | Play again. During a song, cut the network for 20 s, then restore it. | The same song is playing within 30 s of the restore. No item is skipped, and the playlist goes on to the next item at its end. |
| 8 | During a song, cut the network for 40 s, then restore it. Watch for 60 s. | The same song is playing at the end of the watch, and no item was skipped. Kitchen may fall silent for a moment after the restore. |
| 9 | Play the longest song. When it has played for 12 s, cut the network. 5 s later seek Kitchen to 1:30 via SoCo, so that it needs data it cannot get. Restore the network 90 s after the cut. | Kitchen falls silent, then plays the same song again within 30 s of the restore, from a position within 15 s of where it was at the cut. |
| 10 | During a song, call `say` with about 10 s of speech and `volume` 14. Cut the network 3 s into the speech, for 20 s, then restore it. | Within 30 s the same song plays at volume 10. |
| 11 | Repeat step 10, crashing the service instead of cutting the network. | Within 60 s the same song plays at volume 10. |
| 12 | During a song, stop the container for 60 s, start it, and call `say` as soon as it is healthy. | The speech plays once, in full. Then the same song plays at volume 10. |
| 13 | Send the service process signal 19 (STOP). After Docker reports the container unhealthy (within 3 minutes), send signal 18 (CONT). | The container becomes healthy again without a restart, and the same song is playing within 30 s. |
| 14 | During a song, stop the container for 5 minutes 30 seconds, then start it. Watch for 60 s. | Kitchen stays silent. The playlist still exists. |
| 15 | Delete the test playlists, stop everything, and run `restore-state`. | Groups and volumes match the saved state. |

The speaker plays on from its own buffer (about 50 s) after the service is gone. The
service cannot see that, so row 3 measures from the stop, and hearing that part again is
accepted. During a cut, Docker's port relay can hold megabytes more, so rows 7 and 8 may
pass without a silence; row 9 forces one. Take the service log as evidence of each cut.

## Out of Scope
- Audibility and sound quality.
- Restarting Docker Desktop or the PC.
- The watchdog's exit (unit tests): a suspended process cannot run it.
- Disk limits, and `stop` or `pause` during a drop (unit tests).
