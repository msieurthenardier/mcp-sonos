# Leg: saved-playlists

**Status**: completed
**Flight**: [Durability](../flight.md)

## Objective
Playlists survive a restart: they are saved as they change, loaded before the audio port opens, and their songs and speech keep working at the same URLs.

## Context
- DD-1 and DD-2 are binding. Saving what is playing (DD-3) is leg 4 and recovery is leg 3, but the store must be able to take a second file, whose content is read from live objects at write time.
- Limits, eviction and `.part` cleanup are leg 2.
- Probed: a speaker that lost its audio source asks for the same URL again after a restart. A 404 ends the song.

## Acceptance Criteria
- [x] With `MCP_STATE_DIR` set, playlists of every item kind (URL, library song, speech) are the same, in the same order and with the same item ids, in a new controller on the same folder. Verify: round-trip test through `SonosController`.
- [x] `playlist_create`, `delete`, `clear`, `add`, `add_many`, `remove` and `playlist_from_page` return only after a write that covers their change. If the write fails, the change stands in memory and the response carries `saved: false` and `save_error`; otherwise the responses are unchanged, apart from the new item fields. Verify: tests with a failing and a blocked write.
- [x] One writer thread does all file work. It notes the change number, then copies the state, then writes a temporary file, flushes it to disk and renames it. No file work or waiting for it happens under the control lock, `PlaylistManager._lock` or the registry lock. Verify: event-driven tests, including a change that arrives during a write.
- [x] A state file that is corrupt, unreadable or of a newer version is renamed aside, never overwritten, and the service starts without it. One bad item or playlist does not lose the others. Verify: tests.
- [x] Without `MCP_STATE_DIR`, nothing is written and one log line says so. A folder that cannot be used does not stop the service: it logs, runs from memory, and reports `saved: false`.
- [x] A library song has the same `/m/` URL in two controllers on the same state folder and a different one with another secret. The secret is 32 random bytes, mode 0600, created once and never logged. Without a state folder it is random per process.
- [x] Songs of loaded playlists answer on the audio port from its first moment: loading and registering finish before the port opens. Verify: a test that the port is not open while loading.
- [x] Hosted URLs are not saved. After a change of `HOST_IP` or `AUDIO_PORT`, loaded items use the new address. A URL on our own audio host given to `playlist_add` is saved as the library song or speech file it names.
- [x] A song whose file or folder is missing at load stays in the playlist with `available: false`, checked when read, and works again when the file returns. The worker skips it without sending it to a speaker, and `playlist_play` still uses the worker engine.
- [x] Speech lives in `SPEECH_DIR` (default as today). A saved speech file that is missing is synthesized again under its saved name, after startup in the background and otherwise before it plays, never under the control lock. A failure skips that item only.
- [x] The audio host refuses to serve the state folder, even if `SPEECH_DIR` is set to it or to a folder above it. Verify: test. Startup fails with a clear message in that case.
- [x] `playlist_create` on an existing name says what to do: `playlist_get`, `playlist_add`, `playlist_clear` or `playlist_delete`.
- [x] `compose.yaml` mounts named volumes for state and speech, and the image creates both folders owned by the service user. Compose sets `MCP_STATE_DIR=/data/state` and `SPEECH_DIR=/data/speech`; the image gives the state folder mode 0700. Verify: `docker compose config --quiet` and `docker build -t mcp-sonos-leg-check .` only. **Never `docker compose build` or `up`**: they retag or replace the live service's image. Remove the check image afterwards.
- [x] README (configuration table, volumes, known limits, roadmap, agent prompt), `.env.example`, CLAUDE.md and the `playlists.py` docstring no longer say playlists are lost at a restart.

## Decisions from the design check
- **Item fields**: `id` is a random hex string, `field(compare=False)`, never reused, always in `to_dict()`. `available: false` appears only when the source is missing. Update the tests that pin exact keys.
- **Availability** is computed by the manager when it builds a tool response, outside `self._lock` and the control lock, never in the item and never in the writer, which has its own plain serializer. `first_item` and `current_item` may leave it out.
- **No path to build a URL from** (renamed or removed folder, link that leaves its folder): the item keeps `file` and gets a placeholder URL on our host that answers 404. Loading never aborts for it.
- **Unavailable items in the worker** are passed over in the direction of travel: `previous` goes to the nearest earlier available item. The check runs outside both locks. A playlist with nothing available ends.
- **Speech again under a saved name**: `synthesize` takes an optional output name; the manager gets an injected "make sure this speech exists" callable, used by the worker outside the locks before a start. `server.main()` starts the background pass, next to `library.start()`.
- **URLs on our own host** given to `add`, `add_many` or `replace`: a known song is saved as that song; a speech file is saved as a track with its speech file name (it cannot be made again, so it is `available: false` if the file goes); anything unknown is refused with a clear error.
- **Never lose saved data**: if a bad file cannot be renamed aside, the store stops writing and reports `saved: false`. If any item or playlist was skipped at load, the original is copied aside before the first write. Aside names are unique.
- **A tool waits at most 10 s** for its write, then answers `saved: false`.
- **Secret**: created atomically with mode 0600. An unreadable or wrong-length one is moved aside and replaced; if that fails, a per-process secret is used and a warning logged. Use `os.fsencode` on the path. JSON stays ASCII-escaped, so odd file names cannot break a write.
- **Settings**: an explicit `cache_dir` argument beats `SPEECH_DIR`. Keep `controller.cache_dir` as the speech folder. `conftest.py` clears `MCP_STATE_DIR`, `SPEECH_DIR` and `PIPER_VOICE`.
- **Docs also**: the playlist comment in `server.py`, the audio-host security text in README and CLAUDE.md (song URLs now outlive a restart; deleting the secret revokes them), and the `SERVICE_UID` notes, which must name the new volumes.

## Implementation Guidance
- `_store.py` is a leaf: it imports nothing from this package, and takes a function that returns the data to save.
- `SonosController.__init__` calls `audio.start()` before `PlaylistManager` exists. Reorder: library, audio host (not started), playlists, load, register, start. The host picks its port in its constructor, so URLs are known early.
- `AudioHost.register` already accepts a missing file. `MusicLibrary.locate` does not: add a path-only lookup that needs neither the file nor the index and keeps the containment check. Folder names come from `parse_roots`.
- Registration resolves links, so the URL is derived from the resolved path. A linked file that is missing at load may get another URL; accept that.
- The worker compares items by identity and `PlaylistItem` is compared by value. The id must not change either, and `scheduled_ids` keeps using `id()`.
- Items loaded for a missing song need a URL on our own host, so that `any_mcp_hosted` still routes them to the worker.
- Unit tests must not write outside `tmp_path`: `conftest.py` should clear the new variables.
- The state folder is private: mode 0700 if the service creates it.
- `docker compose config` prints settings; do not copy its output into any artifact.

---

## Post-Completion
Completion steps are Flight Control protocol, driven by the execution workflow.
