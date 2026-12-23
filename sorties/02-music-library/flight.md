# Sortie: Music Library

**Status**: in-flight

## Charter

### Outcome
The user can ask an agent to play albums and songs from their own music
folders, with DJ segments in between, and the service plays all of it itself.

### Why Now
Playlists of local music depend on a separate web server on the PC, which
Windows Firewall blocks. The service already reaches the speakers, so it should
serve the music too.

### Success Criteria
- [ ] The agent can browse and search every configured folder by tag (artist, album, title, genre). Unset, empty, or missing folders do not stop the service.
- [ ] One request builds a playlist from whole albums, single songs, and DJ segments. Albums play in disc and track order.
- [ ] A real album with DJ segments plays in order on a real speaker, with every item served by this service *(behavior-test-backed: `music-library-playback`)*
- [ ] Two songs with the same filename are never mixed up, and one speaker's download does not hold up another's.

### Constraints
- Music folders are read-only.
- MP3, FLAC, WAV, M4A, and OGG only, as `play_file` accepts today.
- Tags are read by our own module. No new dependency (operator decision).
- Up to 8 folders, set by numbered variables in `.env` (operator decision).
- Only songs that were added or played can be downloaded from the audio host.
- Playlists still live in memory only. Saving them is Mission 05 Flight 3.
- Out of scope: cover art, editing tags, playlist files (`.m3u`), transcoding.
- Released as 1.1.0. Existing settings, tools, and `/media/...` paths keep working.

---

## Pre-Flight

### Objective
Add a music library to the service: read-only folders, a tag reader, an
in-memory index, three browsing tools, and playlist items that name a song or an
album. The audio host serves songs from where they are, to several speakers at
once, instead of copying them into its cache by filename.

### Open Questions
- [x] How are several folders configured? → DD-1
- [x] Tags or folder names? → Tags, with filenames as fallback (DD-2, DD-4)
- [x] Is a full scan fast enough? → Yes, with parallel reads (DD-3)
- [x] Listening session at the end? → Yes

### Design Decisions

**DD-1: Folders are numbered variables, passed on as one list.**
`.env` takes `MEDIA_DIR`, then `MEDIA_DIR_2` to `MEDIA_DIR_8`. Compose mounts
them at `/media`, `/media2` … `/media8`, read-only, and sets `AUDIO_MEDIA_ROOT`
to all eight, separated by `os.pathsep`. An unset number mounts an empty named
volume. From source, `AUDIO_MEDIA_ROOT` is that same list, so one path still works.
- A folder's display name is the last part of its host path (Windows separators
  included), which needs the `MEDIA_DIR*` values passed through by name. From
  source it is the last part of the root. Duplicates become `Music (2)`.
- `MEDIA_DIR` unset still mounts `./media`. A set-but-empty variable counts as
  unset, and empty entries in `AUDIO_MEDIA_ROOT` are dropped (`Path("")` would be the
  working directory). A drive root such as `D:\` is named `D`.
- An empty root is left out of listings only when its variable is unset. A configured
  one is listed with zero songs and the hint that it may be mistyped, because under
  Compose a missing folder looks empty. A root that cannot be read reports an error.
- Rationale: Compose cannot expand one variable into several mounts. Probed
  2026-12-23: paths with spaces, commas, and `&` mount correctly, and writes fail.
- Trade-off: a fixed limit, and folders overlapping each other list songs twice.
  Docker may create a mistyped folder on the host, as it does today.

**DD-2: Our own tag reader, `mcp_sonos/_tags.py`.** A leaf module using only the
standard library. `read_tags(path) -> TrackTags` returns title, artist, album
artist, album, track, disc, year, genre, and duration, each optional.

| Format | Tags | Duration |
|---|---|---|
| FLAC | Vorbis comments | STREAMINFO |
| MP3 | ID3v2.2, 2.3, 2.4, then ID3v1 | Xing/Info or VBRI header, else bitrate and size |
| M4A | `moov/udta/meta/ilst` | `mvhd` |
| OGG | Vorbis and Opus comments | last page's granule position |
| WAV | `LIST/INFO`, `id3 ` chunk | `fmt ` and `data` |

- It decides by content, not extension: an ID3 block before `fLaC` is handled.
- **It treats files as untrusted.** Every length is checked against the file
  size, text and block sizes are capped, nesting and loops are bounded, and
  pictures and audio are skipped by seeking. OGG pictures sit inside the comment
  packet, so they are read past in pieces, never held, without losing later tags.
  Compressed ID3 frames are ignored, never decompressed.
- It opens regular files only (a pipe would hang the scan). Control characters and
  invalid text are stripped, since values reach speaker metadata and JSON.
- It never raises for file content: a damaged file returns what was read and an
  `error` note, and stays playable. A read failure on one file never ends a scan.
- Rationale: operator's choice. The formats are stable and documented, and a
  read-only subset is small. Accepted trade-off: we own format quirks. Libraries
  exist (`mutagen` is GPL, `tinytag` is MIT) if that becomes a burden.
- Because our tests could share our own misreading, results are also compared
  with an independent reader (see Verification).

**DD-3: An in-memory index, rebuilt in the background** (`mcp_sonos/library.py`,
`MusicLibrary`, owned by `SonosController`).
- *Source of truth*: the folders. *Key*: path, size, and modified time; only new
  or changed files are read again, and vanished files are dropped.
- *Triggers*: service start, a browsing call when the last scan finished over 60 s
  ago, and `library_folders(refresh=true)`.
- *Staleness*: at most 60 s plus one scan. A call waits up to 10 s for a scan in
  progress, then answers from the last complete index with `scanning: true`. Until
  the first scan completes, browsing says so and returns what has been found.
- *Adding never uses a partial index*: adding an album needs one complete scan, and
  otherwise fails with "still scanning". An unknown `album_id` triggers one rescan
  before it is refused. A listed song that has vanished fails the whole add, by name.
- Eight reader threads and one scan at a time. Each completed scan publishes a new
  immutable snapshot, so concurrent tool calls never see a half-built one. Startup never waits.
- Measured through Docker from a Windows drive: opening files runs at about 45 a
  second one at a time, 320 with 8 threads, and barely more with 16; listing runs at
  about 500 a second. Estimate for 5,000 songs: 25-30 s the first time, 10 s after.
- Links are not followed out of a folder, and names that are not valid text are skipped.

**DD-4: How songs become albums.** Within one folder, songs group by album artist
and album, so discs in subfolders join. Without an album artist they group by
directory and album, which keeps compilations together. Untagged songs form an
album named after their directory.
- Order: disc, directory, track, then filename, with numbers compared as numbers. This
  keeps `CD1` and `CD2` apart when discs are untagged.
- Accepted: two copies of one album in the same music folder (say FLAC and MP3)
  merge into one album with each song twice.
- Missing title: filename without its leading track number. Missing track: that number.
- Shown artist: album artist, else the artist all songs share, else "Various Artists".
- An album's `album_id` is a short hash of its grouping key: the same after a
  rescan or restart, until its tags or folder name change.
- A song is named by its library path: `<folder name>/<relative path>`.

**DD-5: Three tools, all paged** (`limit` default 50, max 200; `offset`; `total`).
- `library_folders(refresh=false)`: folders, song counts, scan state, unreadable files.
- `library_albums(query?, artist?, genre?)`: id, album, artist, year, songs, duration.
- `library_songs(query?, album_id?, artist?, genre?)`: path, title, artist, album,
  disc, track, duration.
- Matching ignores case and accents, and every word of `query` must appear
  somewhere in the song's or album's tags.

**DD-6: Playlist items gain `file` and `album`.** `playlist_add` and
`playlist_add_many` take exactly one of `url`, `text`, `file` (a library path), or
`album` (an `album_id`). An album expands in place into its songs when added.
- `PlaylistItem` gains optional `artist`, `album`, `duration`, and `file`. Its
  kind stays `track`, and existing response keys do not change.
- `PlaylistManager` receives an injected resolver, like `synthesize_voice`. It runs
  outside the lock, and as today everything is validated first, so a bad item
  leaves the playlist unchanged. Files are registered with the audio host only once the
  whole call is valid. One call adds at most 500 songs.
- New keys are left out when empty, so existing item responses stay identical.
- A song on disk but not yet indexed is read directly, so new files work at once.
- Hosted URLs already select the worker engine, so mixing with DJ segments needs
  no playback change.

**DD-7: The audio host serves registered files in place.**
`AudioHost.register(path)` returns `http://HOST:PORT/m/<random id>.<ext>`, the same
one each time for a given path. Only registered files are served; unknown ids, listing, and
files that no longer resolve inside a music folder return 404. `stage()` is removed.
- `ThreadingHTTPServer` with daemon threads and a socket timeout, so a slow speaker
  neither blocks others nor holds a thread forever. A paused speaker stops reading, so
  it may be cut off; it then resumes with a new range request (probed). Timeout: 60 s.
- The registry has a lock: tool threads and server threads share it. The containment
  check is passed in from `library.py`, not copied. `url_for` stays.
- Single `Range` requests are supported, suffix and open-ended included, with
  `Accept-Ranges`, 206, and 416 carrying the size. Several or malformed ranges
  get a normal 200. `HEAD` works. Size comes from the opened file. Client disconnects
  are silent, and routine: speakers open and drop several requests per song. HTTP/1.0,
  the current default, stays: speakers send `Connection: close` anyway.
- Content types are set explicitly. Python in our image does not know FLAC,
  M4A, or OGG, and would send no audio type.
- Opaque ids also avoid false takeovers: the worker stops when the speaker reports a
  different URL from the one sent, and names with `,` or `&` may be re-encoded.
- Speech files keep their current URLs.
- Closes a Mission 05 Known Issue (single-threaded host). Flight 3 must save a song's
  library path, not its URL, because ids last only until restart.

**DD-8: `play_file` uses the same path.** An absolute path must lie inside a music
folder; a relative path is a library path (today it is resolved against the working
directory). It registers instead of copying, keeps its result
keys, and takes its default title from the tags.

### Prerequisites
- [x] The container reads a Windows folder through Docker and cannot write to it (probed)
- [x] Compose passes numbered variables from `.env` and unset ones mount empty (probed)
- [x] Real files carry the needed tags: a FLAC album has title, artist, album artist, album, track, year, and genre (probed)
- [x] No new ports, so no conflicts
- [x] **Speaker probe** (2026-12-23, Kitchen, throwaway container, one 279 s FLAC song): playing,
      seeking, a 47 s pause past a 30 s socket timeout, resuming, and the natural end all
      worked, on HTTP/1.0 and 1.1 alike. The speaker reported the exact URL it was sent, and
      the title, artist, and album from the file itself, so no metadata work is needed
- [ ] A music folder is set in the live `.env` (it has only `HOST_IP` today), before leg 03
- [ ] The live playlist is saved before a rebuild and rebuilt after it from its texts and files, because hosted URLs do not survive one

---

## In-Flight

### Technical Approach
`_tags.py` knows formats and nothing else. `library.py` knows folders, scanning,
grouping, and search. `audio_host.py` knows registered files. The controller
joins them, and `server.py` stays thin. Root parsing and path containment live in
`library.py` as the only copy, used by both `play_file` and playlist items. As
with other settings, roots are parsed at startup and checked when used.

### Legs

> **Note:** These are tentative suggestions, not commitments.

- [x] `library-core` - Folder settings, Compose mounts, and the threaded audio host with registered files; `play_file` moves over and `stage()` goes, with the tests that patch it; then the tag reader and index
- [x] `library-tools` - Three tools, `file` and `album` playlist items, README (folders, migration, threat model, agent prompt), CLAUDE.md, version 1.1.0
- [ ] `hat-and-alignment` - Rebuild the live service, run the behavior test, then a listening session from the user's client with fixes

---

## Post-Flight

### Verification
- The hardware-free suite covers each format, including damaged and hostile files
  (truncated, false lengths, loops), grouping and order, rescans, same-named
  files, ranges, a blocked client beside a working one, and all-or-nothing adds.
- Formats a speaker may refuse (Opus in OGG, FLAC or WAV above 48 kHz) are skipped
  silently by the worker. Leg 03 tries generated samples, and the README states the result.
- **Independent tag check** (leg 01): `ffmpeg` in a throwaway container writes tagged
  files in all five formats, and our results are compared with `ffprobe`.
  A few tiny generated samples may be committed as test inputs.
- `docker compose config` with none, one, and several folders set.
- `/mission-control:behavior-test music-library-playback`, then the listening session.
