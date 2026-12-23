# Leg: library-core

**Status**: completed
**Flight**: [Music Library](../flight.md)

## Objective
Serve songs in place from up to 8 read-only folders to several speakers at once, and
index those folders by tag, with `play_file` on the new path.

## Context
Implements DD-1 to DD-4, DD-7, and DD-8 of the flight, which are the specification: read
them in full. No MCP tools or playlist changes here (leg 02), but `MusicLibrary` must
offer what DD-5 and DD-6 need: folder status, paged album and song queries, and lookup of
one song by library path or one album by id, with their waiting and error rules.
The live stack is running and in use. Do not rebuild, restart, or stop it.

## Acceptance Criteria
- [x] `AudioHost` serves registered files per DD-7: ids, containment on every request, `Range`, `HEAD`, content types, 60 s socket timeout, silent disconnects, no listing. TTS URLs are unchanged but share the same response path, so they get ranges too. `stage()` is gone. Verify: `tests/test_audio_host.py`, over real sockets, including a stalled client beside a working one
- [x] `_tags.py` meets DD-2 for all five formats. Verify: `tests/test_tags.py`, including truncated, falsely sized, looping, and non-regular files, each finishing quickly. Hand-built bytes cover what `ffmpeg` cannot write (ID3v2.2, VBRI, WAV `id3 `)
- [x] Independent check: files made and tagged by `ffmpeg` in a throwaway container (MP3 with ID3v2.3 and 2.4, FLAC, M4A, OGG Vorbis and Opus, WAV; with cover art where the format allows; non-ASCII text) read the same as `ffprobe` reports, durations within 0.1 s. Verify: comparison table in the flight log
- [x] `library.py` meets DD-1, DD-3, and DD-4. Verify: `tests/test_library.py`, covering unset, empty, missing, unreadable, and duplicate-named folders; rescan after add, change, and delete; concurrent queries during a scan; a first scan still running; the 10 s wait with `scanning`; the 60 s rescan; one rescan for an unknown `album_id`; a song not yet indexed; grouping, disc folders, and compilations
- [x] `play_file` meets DD-8. Two same-named files in different folders each serve their own bytes. Verify: unit tests, including relative paths, `..` and symlink escapes, outside every root, bad extension, and no folder configured
- [x] Compose mounts eight folders read-only and passes `MEDIA_DIR*` by name. Verify: `docker compose config` with none, one, and three set, plus one run of the built image in a throwaway container. Use `-p mcp-sonos-check` and `--env-file <scratch file>` for every Compose command, publish no ports, and remove that project's image and volumes afterwards
- [x] `.env.example` and `compose.yaml` comments describe the new settings. README waits for leg 02

## Implementation Guidance
- `SonosController.__init__` only builds `MusicLibrary`; `server.main()` starts the first scan. `conftest.py` clears `AUDIO_MEDIA_ROOT` and `MEDIA_DIR*`.
- An empty root is hidden only if it is a Compose mount (`/media`, `/media2` ...) whose variable is unset or empty. Match variables to roots by position before dropping empty entries. Elsewhere `MEDIA_DIR*` is ignored.
- Index only the five extensions `play_file` accepts, in any case, from one shared constant.
- Update the `play_file` tool description in `server.py`: it says files are "staged" and need absolute paths.
- `tests/test_queue_resume.py` patches `AudioHost.stage` and sets `controller.media_root`; update it to the new contract. `url_for` is patched widely, so keep it.
- Windows folders are slow through Docker (about 45 opens a second, one at a time), so use the minimum of opens and `stat` calls per file.
- Speakers open and drop several requests per song, always with `Connection: close`.
- `.dockerignore` is an allow-list; `mcp_sonos` is already in it.
- New modules may import nothing from `controller.py`, as `targeting.py` and `_retry.py` do.
- Python 3.10 is the minimum. No new dependencies, dev ones included.
- Keep each check command to about a minute.
