# Behavior Test: Shared Control

**Slug**: `shared-control`
**Status**: active
**Created**: 2026-12-23
**Last Run**: 2026-12-24-05-16-04 (selected checkpoints, pass)

## Intent
Verifies that two clients can use the service at once on real speakers: announcements
hand playlists back, stop means stop, and the newest music wins. Unit tests use fakes,
which cannot show real topology lag, seeking, or a speaker's own view of what it plays.

## Preconditions
- The test stack runs on ports 8444 and 8766 (*active check*: containers of project `mcp-sonos-test` are healthy), with a music folder holding an album of 4 or more songs.
- All speakers are free to use, and nothing uses the live service on them. The operator has agreed to this session.
- Groups and volumes of all speakers are saved with `targeting_smoke.py save-state`.
- The token never appears in evidence.

## Observables Required
- http (tool results from two FastMCP HTTP clients, A and B, with call durations)
- speaker state (transport state, media URI, track URI, position, volume, group, via SoCo from the host venv, independent of the service)

## Steps

Set every speaker to volume 10 first. Poll the speakers under test via SoCo every 0.5 s throughout.

| # | Actions | Expected Results |
|---|---------|------------------|
| 1 | A builds a playlist from the album and plays it on Kitchen. After 20 s, B calls `say` on Kitchen. | The speech plays, then the same song continues within 5 s of where it was. The playlist goes on to the next song at its end (seek near the end via SoCo). |
| 2 | While the playlist plays, B calls `stop` on Kitchen. Watch for 15 s. | The call reports stopped. Kitchen stays stopped, and `playlist_status` shows nothing running. |
| 3 | A plays the playlist again. B calls `next_track`, then `pause`, then `resume`. | The second song plays, pauses, and continues. |
| 4 | While it plays, B calls `say` with about 15 s of speech. 4 s into the speech, A calls `stop`. Watch for 15 s. | Speech ends within 3 s of the stop, `say` returns `interrupted: true`, and the playlist does not come back. |
| 5 | A and B call `say` on Kitchen at the same moment, with different texts. | Both play in full, one after the other. Neither call fails. |
| 6 | A calls `play_file` on Kitchen with a song. While it plays, B calls `set_volume`, then `play_file` with another song. | Each play call returns in under 8 s with its song playing. The volume changes. The second song replaces the first and keeps playing. |
| 7 | Load a queue on Lounge with a native-queue playlist, stop it, and group Lounge under Fireplace Room, which is stopped. Call `say` on Lounge. Watch for 15 s. | The speech plays on Lounge, then Lounge stays stopped. |
| 8 | Ten times: A calls `playlist_play` on Kitchen and Lounge while B calls `play_file` on Lounge and Fireplace Room, launched 100 ms apart, taking turns to go first. | The call launched last wins every round: it reports success, it plays, and the groups match its request. The other reports success or being replaced. No speaker is in a group nobody asked for. |
| 9 | Stop the song from the Sonos side, by SoCo `stop` directly on the coordinator, during a playlist. Watch for 15 s. | Kitchen stays stopped. |
| 10 | Play the playlist on Kitchen and Lounge, grouped, and a song on Patio. Then B calls `say` on `["all"]` with `volume` 12. | Every speaker plays the speech. Afterwards Kitchen continues the playlist and Patio its song, each alone, at the position and volume they had. Lounge is silent. |
| 11 | A calls `play_stream` on Kitchen with a plain HTTP MP3 radio station. After 15 s, B calls `say` on Kitchen. | The speech plays, then the same station plays again within 20 s. |
| 12 | While the station plays, B calls `pause`. Watch for 10 s, then B calls `resume`. | Kitchen is silent for the whole watch. After `resume` the same station plays within 20 s. |
| 13 | Play the playlist on Kitchen and Lounge, grouped. B calls `ungroup` on the group's coordinator. Seek near the end of the song via SoCo on the speaker still playing. | The speaker left alone goes silent. The other keeps playing the same song and goes on to the next one at its end. |
| 14 | Stop everything, delete the test playlists, and run `restore-state`. | Groups and volumes match the saved state. |

## Out of Scope
- Audibility and sound quality.
- The second-computer check (flight leg 6, done with the operator).
- Restarts and network drops (`restart-recovery`).
