# Leg: library-tools

**Status**: completed
**Flight**: [Music Library](../flight.md)

## Objective
Let an agent browse the library and build playlists from songs, albums, and DJ segments,
documented and versioned as 1.1.0.

## Context
Implements DD-5 and DD-6, which are the specification. Leg 01 supplies `MusicLibrary` and
`AudioHost.register`. The live stack is running and in use: do not rebuild, restart, or stop it.

## Acceptance Criteria
- [x] `library_folders`, `library_albums`, and `library_songs` meet DD-5, as thin wrappers over controller methods. Verify: in-process MCP client tests
- [x] `playlist_add` and `playlist_add_many` take exactly one of `url`, `text`, `file`, or `album` per DD-6. One call can mix all four in order; albums expand in disc and track order. Verify: unit tests
- [x] Any invalid item (unknown song or album, vanished file, over 500 songs, a scan still running, two sources in one item) leaves the playlist unchanged, synthesizes nothing, registers nothing, and names the item. Verify: unit tests
- [x] Responses for existing item kinds are unchanged. Verify: existing playlist tests pass unmodified
- [x] A library playlist runs on the worker engine, and songs appended during playback are played. Verify: unit test
- [x] README covers folder setup, the 1.1.0 changes, the audio host's exposure, format limits, configuration tables, and the agent system prompt, with the DJ and album pattern in one call. Statements that `play_file` copies files are gone
- [x] CLAUDE.md covers the new modules, their locks, and the index freshness rules, without stale text on `stage()` or a single media folder. The server's `instructions` mention the library
- [x] Version is 1.1.0. Verify: `tests/test_version.py`

## Implementation Guidance
- `_build_items` assumes one output per input; an album breaks that.
- The worker compares items by identity, so adding an album twice must create new objects.
- `playlist_add_many` validates URLs in `server.py` first; keep per-item error prefixes.
- Resolving songs may wait on a scan, so it must stay outside `PlaylistManager._lock`.
- No real speakers and no names, usernames, or home paths from this machine in docs or tests.
- An unknown album can take about 20 s to refuse (`MusicLibrary.album`). A batch must share one wait and one rescan, however many albums it names. Resolve each distinct album once.
- `playlist_add` returns every item in full; keep that, since existing keys may not change.
- The suite grew from about 10 s to 31 s, because each audio host test pays 0.5 s to stop its server. Share servers between tests where they are independent (module scope), dropping no check. Target: under 15 s in total.
