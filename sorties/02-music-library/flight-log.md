# Flight Log: Music Library

**Sortie**: [Music Library](flight.md)

## Summary
Landed 2026-12-23. All charter criteria met; released as 1.1.0.

---

## Leg Progress

### Leg 01: library-core (landed)

**Outcome**: songs are served in place by a threaded audio host, the eight folders are
mounted and indexed by tag, and `play_file` registers instead of copying. `stage()` is gone.
No commit; the live stack and speakers were not touched.

**How each criterion was verified**

| Criterion | Verification |
|---|---|
| Audio host (DD-7) | `tests/test_audio_host.py`, real sockets: ids, containment per request, ranges (206/416/200) on registered and speech URLs, `HEAD`, content types, stalled client beside a working one, silent drops, 404s |
| Tag reader (DD-2) | `tests/test_tags.py`: all five formats, ID3v1/2.2/2.3/2.4, Xing/Info/VBRI, truncation at many points, overwritten lengths, loops, pipe |
| Independent tag check | Table below |
| Library (DD-1, DD-3, DD-4) | `tests/test_library.py` |
| `play_file` (DD-8) | `tests/test_play_file.py`; `tests/test_queue_resume.py` |
| Compose | `config` and `run` with none, one, and three folders, project `mcp-sonos-check` on a scratch copy of the build files (so no real `secrets/` was mounted), no published ports. Unused mounts share one empty volume; unset `MEDIA_DIR*` are not passed; writes fail with "Read-only file system"; a name with a space, comma, and `&` listed and served a 206; a configured empty folder got the hint. Containers, volumes, network, and images removed |
| Settings comments | `.env.example`, `compose.yaml` |

Tests run for this leg: 272 in the files covering the changes, all passing (one run found
`test_http_server.py`'s fake controller lacked `library`; fixed and re-run). The full suite
is left for the end of the flight.

**Independent tag check** (`ffmpeg` 5.1.9 in a throwaway container, removed afterwards).
Fields compared: title, artist, album artist, album, track, disc, year, genre, with non-ASCII
text. Cover art in MP3, FLAC, M4A, and both OGG files.

| File | Fields present in ffprobe | Differences | ffprobe duration | ours | diff |
|---|---|---|---|---|---|
| v23.mp3 (ID3v2.3) | 8/8 | none | 3.422 | 3.422 | 0.000 |
| v24.mp3 (ID3v2.4) | 8/8 | none | 3.422 | 3.422 | 0.000 |
| vbr.mp3 (Xing) | 8/8 | none | 61.336 | 61.336 | 0.000 |
| cbr_noxing.mp3 | 8/8 | none | 20.558 | 20.558 | 0.000 |
| v1.mp3 (ID3v1 only) | 6/8 | none | 5.042 | 5.042 | 0.000 |
| art.flac | 8/8 | none | 3.370 | 3.370 | 0.000 |
| hires.flac (96 kHz) | 8/8 | none | 3.370 | 3.370 | 0.000 |
| art.m4a (AAC) | 8/8 | none | 3.370 | 3.370 | 0.000 |
| fast.m4a (faststart) | 8/8 | none | 33.300 | 33.300 | 0.000 |
| alac.m4a | 8/8 | none | 3.370 | 3.370 | 0.000 |
| vorbis.ogg | 8/8 | none | 3.370 | 3.370 | 0.000 |
| opus.ogg | 8/8 | none | 3.377 | 3.370 | 0.006 |
| long.opus.ogg | 8/8 | none | 77.707 | 77.700 | 0.007 |
| pcm16.wav | 6/8 (no album artist, disc) | none | 3.370 | 3.370 | 0.000 |
| pcm24.wav | 6/8 (no album artist, disc) | none | 3.370 | 3.370 | 0.000 |

ID3v1 genre numbers 0-191 were also compared, one file each. The first run differed: our
table had the old Winamp spellings at 67, 85, and 123, "Hardcore" for "Hardcore Techno" at
129, and stopped at 147. `ffprobe` matches the current list, so the table was corrected;
no numbers differ now. `ffmpeg` writes no ID3v1 with `-id3v2_version 0`, so `v1.mp3` was
made by writing both and removing the ID3v2 block.

**Choices within the design**
- WAV is served as `audio/x-wav`, what the image already sent for speech, not `audio/wav`.
- Directory links are never followed, including ones pointing inside the same folder. A file
  link is indexed only if its target is inside the same folder.
- `library_folders` paging applies to the unreadable-file list.
- A file with several values for a tag reports the first.
- No sample files were committed; tests build their inputs (`tests/_media.py`).

**Files touched**
- New: `mcp_sonos/_tags.py`, `mcp_sonos/library.py`, `tests/_media.py`, `tests/test_tags.py`,
  `tests/test_library.py`, `tests/test_audio_host.py`, `tests/test_play_file.py`
- Changed: `mcp_sonos/audio_host.py`, `mcp_sonos/controller.py`, `mcp_sonos/server.py`,
  `tests/conftest.py`, `tests/test_queue_resume.py`, `tests/test_http_server.py`,
  `compose.yaml`, `.env.example`, `CLAUDE.md`, the leg file, this log

---

### Leg 02: library-tools (landed)

**Outcome**: the agent can browse and search the library and build playlists from songs,
albums, and DJ segments. Version 1.1.0. No commit; the live stack and speakers were not
touched.

**How each criterion was verified**

| Criterion | Verification |
|---|---|
| Three tools (DD-5) | In-process MCP client tests in `tests/test_playlist_library.py`, including bad `limit` and `offset` |
| Four item kinds | Same file: one call mixing all four, album order, a single add, the same album twice (new objects) |
| All-or-nothing | Same file: unknown song and album, vanished file, over 500 songs, scan running, two sources, `title` with `album`, synthesis failure; each names `items[i]` |
| Shared wait and rescan | Same file: three unknown albums cost one rescan and one wait |
| Existing responses | Existing playlist tests pass unmodified |
| Worker engine and append | Same file, with a gated speaker fake |
| README, CLAUDE.md, server instructions | Reviewed against the code; no text on `play_file` copying or a single folder remains, other than the 1.1.0 change note |
| Version | `tests/test_version.py` |

Full suite: 369 passed in 10.7 s (was 31 s at 348 tests). `test_audio_host.py` now shares one
server per module, with its socket timeout at 0.5 s; `test_play_file.py` starts a real server
only in the test that fetches. No check was dropped.

**Choices within the design**
- `title` with `album` is refused rather than ignored.
- `MusicLibrary.get_albums(ids)` was added so a batch shares one wait and one rescan.
- The 500 limit counts `file` items and expanded album songs, not URL or speech items.
- All speech is synthesized before any song is registered.
- `library_songs` with an unknown `album_id` returns no songs; only adding refuses it.

**Deviations**: none from DD-5 or DD-6. Speaker format limits are stated in the README as
possible refusals; leg 03 tries samples.

**Files touched**
- New: `tests/test_playlist_library.py`
- Changed: `mcp_sonos/playlists.py`, `mcp_sonos/library.py`, `mcp_sonos/controller.py`,
  `mcp_sonos/server.py`, `mcp_sonos/__init__.py`, `tests/test_version.py`,
  `tests/test_audio_host.py`, `tests/test_play_file.py`, `README.md`, `CLAUDE.md`, the leg
  file, this log

### Review fixes

1. `.env.example`: the second-folder example is now `/mnt/d/Music`.
2. The unknown-folder error names only the folders a listing shows, so unused mounts are left out.
3. Configured folders are named before unused mounts, so an unused mount never takes a name.
4. Tag reader: one budget of 50,000 structures per file replaces the per-structure limits, only
   the first FLAC comment block is parsed, a field already found is not read again, and
   cleaning a value is bounded. Crafted files of 30-40 MB (many small structures, or large
   values that clean to nothing) now read in under 0.1 s.
   The `ffprobe` comparison was re-run with no differences.
5. `_urls.py` docstring says speech or registered songs.

Mutation check of M4A and OGG (one-off, not committed, about 30,000-49,000 files a run): no
exceptions and no file over 0.5 s (worst 5 ms). It did find absurd durations (up to 2e14 s
from a false Ogg granule or MP4 `mvhd`). A duration over 7 days, or with more seconds than the
file has bytes, is now dropped. A second run found none.

Accepted, not fixed: a client that sends its headers slowly holds an audio host thread
(recorded by the Flight Director).

Full suite: 373 passed in 11.6 s. Files touched: `mcp_sonos/_tags.py`, `mcp_sonos/library.py`,
`mcp_sonos/_urls.py`, `.env.example`, `tests/test_tags.py`, `tests/test_library.py`, this log.

### Leg 03: hat-and-alignment (in flight)

- Live service rebuilt at 1.1.0 with a music folder set: healthy, five speakers, token and certificate unchanged. The operator waived the rollback image and playlist preservation ("fix forward").
- The operator's playlist was rebuilt with the same 17 items. Its 12 songs now come from the library, not a separate web server.
- Behavior test: 9 of 9 passed, the last settled by the operator's listening session ([run](../../tests/behavior/music-library-playback/runs/2026-12-23-21-04-50.md)).
- Formats, 3 s tones on Kitchen (ZP120, firmware 86.12): MP3, FLAC 44.1/16 and 48/24, WAV 44.1/16, AAC, ALAC, and Ogg Vorbis played. FLAC and WAV at 96/24 and Ogg Opus were refused. Results come from the speaker's own status. The operator did not hear those tones (about -24 dB at volume 15). Louder MP3 and Vorbis tones at volume 26 were then played, and the operator heard it.
- Once during the format check Kitchen refused connections for some seconds. Its restart counter did not change on a repeat, and the same file then played, so it was a network blip, cause unknown.
- Listening session: the operator played the 17-item playlist from their own client and accepted it: "working well".
- Fix from the run: `library_folders` paging key renamed to `unreadable_total`.

### Fixes from the live run (leg 03)

1. `library_folders` returns `unreadable_total` instead of `total`, which testers read as a
   folder or song count. This differs from DD-5's wording. Files: `mcp_sonos/library.py`,
   `mcp_sonos/server.py`, `README.md`, `tests/test_library.py`, `tests/test_playlist_library.py`.
2. `README.md` (limitations and agent prompt) states the measured Connect:Amp formats instead
   of "may refuse".

---

## Decisions

### Flight Director Notes
- 2026-12-23: Qualified as a sortie. Mission 05 does not cover local music, and nothing planned depends on it. The operator added the in-house tag reader and multiple folders to the charter; both serve the same outcome and are isolated modules, so it stays one cluster.
- 2026-12-23: Architect review: approve with changes; all issues applied except two. The suggested third build leg was declined: a speaker probe before leg 01 removes the risk that motivated it, and volume alone is no boundary. `localhost` for audio host requests was declined: the test runs from WSL, where `HOST_IP` works.
- 2026-12-23: Gate re-checked: one decision cluster, two legs plus the listening session.
- 2026-12-23: Speaker probe passed (see Prerequisites in the flight). Seeking and resuming both rely on `Range`: each opens a full request, drops it, then asks for `bytes=N-`. The current host ignores `Range`, so it could not support either.
- 2026-12-23: Leg 01 tiered **high**: it changes the unauthenticated file server and the `play_file` path rules, and adds a cached index.
- 2026-12-23: Leg 02 tiered **low**: additive tools and item sources on the existing `synthesize_voice` pattern, over a design the Architect reviewed. Leg 01's result was checked on a real folder: 12 songs, one album, right order.
- 2026-12-23: Review: confirmed, no blocking issues; five of six findings fixed and re-checked. Accepted: a client on the LAN that opens many deliberately slow connections can tie up audio host threads. It exposes no files, and the single-threaded host it replaces could be blocked by one. Revisit with Mission 05 Flight 2.
- 2026-12-23: Out of scope, for a squawk: a tracked file from sortie 01 contains a machine username in a temporary path.
- 2026-12-23: The operator's client hit "playlist already exists", because names now outlive a session. A replace option for `playlist_create` was offered and declined for now. Worth revisiting in Mission 05 Flight 3, when playlists are saved.
- 2026-12-23: Accepted: the shared `offset` description says "See `total`", which on `library_folders` is now `unreadable_total`.

---

## Deviations

---

## Anomalies

---

## Session Notes
