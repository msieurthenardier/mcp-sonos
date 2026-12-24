# Behavior Test: Music Library Playback

**Slug**: `music-library-playback`
**Status**: active
**Created**: 2026-12-23
**Last Run**: 2026-12-24-00-05-14

## Intent
Verifies that an album from a music folder, mixed with DJ segments, plays in order
on a real speaker with this service hosting every item. Unit tests cannot show a
speaker accepting our FLAC responses, seeking in them, or moving from song to
speech to song.

## Preconditions
- The Compose stack runs version 1.1.0 or later (*active check*: read the package version in the container), with `MEDIA_DIR` set in `.env` to a music folder holding at least one tagged album of 4 or more songs. *Active check*: step 2.
- The MCP client can connect with the token and trusted certificate. The token never appears in evidence.
- Kitchen is on, ungrouped, and idle. *Active check*: step 1.
- The operator is present to listen.

## Observables Required
- http (MCP tool results, via a FastMCP HTTP client; audio host responses, via curl)
- speaker state (transport state, URI, position, volume, via SoCo from the host venv, independent of the service)

## Steps

| # | Actions | Expected Results |
|---|---------|------------------|
| 1 | Record Kitchen's group, state, URI, and volume via SoCo. Set its volume to 15. | Kitchen is standalone and not playing. |
| 2 | Call `library_folders`, then `library_albums`. Choose an album with 4 or more songs and call `library_songs` with its `album_id`. | The scan is complete. The songs have titles, artists, and durations, and are in track order. |
| 3 | Create playlist `library-test`. In one `playlist_add_many` call add a DJ segment, the album, and a second DJ segment. Then `playlist_get`. | The items are speech, every song in track order, speech. Every URL is on `HOST_IP:8765`. |
| 4 | Start one script that polls Kitchen via SoCo every 0.5 s, then call `playlist_play` on Kitchen. Let it run 15 s into the first song. | Kitchen plays the speech, then the first song, with URIs matching the first two items. The song's position advances. The operator confirms both were audible. |
| 5 | Via SoCo, seek to 10 s before the end of the song. Keep polling until 10 s into the next song. | The position jumps to the requested point, the song ends by itself, and the second song starts. |
| 6 | Call `playlist_next` once, then `playlist_status`. Read the speaker via SoCo. | The third song is playing, and the status names its title. |
| 7 | While Kitchen plays, fetch the same song's URL with curl at a limited rate, and meanwhile fetch another item's URL normally. Send a HEAD request, and a GET for bytes 1000-1999. Request `/m/` and `/m/unknown.flac`. | The second fetch completes while the first is still running, with an audio content type. HEAD returns the size and no body, and the range returns 206 with exactly 1000 bytes. The last two return 404. Kitchen keeps playing. |
| 8 | Call `playlist_stop`. Call `play_file` on Kitchen with a library path from step 2, and after 10 s call `stop`. | `play_file` returns within a few seconds, while Kitchen plays that song from `HOST_IP:8765`. `stop` stops it. |
| 9 | Call `playlist_stop`, delete `library-test`, and restore Kitchen's volume. | Kitchen is stopped, the playlist is gone, and the volume matches step 1. |

## Out of Scope
- Tag accuracy per format and hostile files (unit tests).
- Playlists surviving restarts (Mission 05 Flight 3).
