# Flight Log: Voice Library

**Sortie**: [Voice Library](flight.md)

## Summary
Planned 2026-12-23. Execution started 2026-12-24.

---

## Leg Progress

### engines-and-catalog
**Status**: completed
**Started**: 2026-12-24T17:27:53-06:00
**Completed**: 2026-12-24T17:35:42-06:00
**Changed**: Kokoro beside Piper behind `tts.synthesize`, a voice catalog, pinned downloads by file name, the `list_voices` tool, `FAVORITE_VOICES`, default voice `libritts:3922`.
**Files**: new `mcp_sonos/_voices.py`, `mcp_sonos/libritts_speakers.json`, `tests/test_voices.py`; rewritten `tests/test_tts_verify.py`; changed `mcp_sonos/tts.py`, `mcp_sonos/controller.py`, `mcp_sonos/server.py`, `tests/conftest.py`, `pyproject.toml`, `requirements.lock`, `requirements-dev.lock`, `compose.yaml`, `.env.example`, `README.md`, `CLAUDE.md`, this log, the leg file (status). `.venv` synced to the new dev lock.
**Verified**:
- Unit tests, only those covering the change: `test_voices`, `test_tts_verify`, `test_limits`, `test_play_now`, `test_http_server`, `test_lock_files`, `test_version`, `test_saved_state`, `test_playlist_voice_items`, `test_announcements`, `test_resume`: 324 passed. The full suite has not been run.
- Catalog, order hash, DD-3, `PIPER_VOICE` forms, saved file without a voice, refusals, downloads (mismatch, short, timeout, reset, no `.part`, not unreachable), Kokoro locking and grouping, speaker index: the unit tests above. No download in tests: autouse fixture `_no_model_downloads`.
- Real engines in image `mcp-sonos-voicetest`, `--network none` with pre-downloaded models as UID 1000: Piper and Kokoro first used at the same time, a second libritts speaker, two concurrent Kokoro calls (one 36 s long text ending in punctuation and emoji only), 8 mixed concurrent calls; all mono 16-bit at 22050 / 24000 Hz; peak memory 1022 MB. `libritts_speakers.json` is in the installed package. All 28 Kokoro names are in the voices file and it has no other English one.
- The four downloaded model files match the flight's hashes.
- Locks regenerated with the documented commands: only `kokoro-onnx`, `phonemizer`, `espeakng-loader`, `joblib`, `cloudpickle`, `dlinfo` added; no version moved.
- `docker compose config` with `FAVORITE_VOICES` set (value passed) and unset (null).

**Sources**:
- Speaker order: `speaker_id_map` of `en_US-libritts_r-medium.onnx.json` (Hugging Face `rhasspy/piper-voices`, pinned hash).
- Gender labels: `SPEAKERS.TXT` in LibriSpeech `raw-metadata.tar.gz` (openslr.org/12); identical for these 904 to `speakers.tsv` and `SPEAKERS.txt` in LibriTTS-R `doc.tar.gz` (openslr.org/141). No reader names committed.
- Kokoro grades: `VOICES.md` of `hexgrad/Kokoro-82M` on Hugging Face, read 2026-12-24.

---

### voice-selection
**Status**: completed
**Started**: 2026-12-24T17:37:05-06:00
**Completed**: 2026-12-24T17:39:40-06:00
**Changed**: `voice` on `playlist_create`, spoken segments and `say`, resolved when added and saved (DD-6, DD-7), DD-10's advice in the tool descriptions, version 1.4.0.
**Files**: new `tests/test_voice_selection.py`; changed `mcp_sonos/_voices.py` (`resolve`), `mcp_sonos/playlists.py`, `mcp_sonos/controller.py`, `mcp_sonos/server.py`, `mcp_sonos/__init__.py`, `tests/test_playlist_voice_items.py`, `tests/test_playlist_library.py`, `tests/test_version.py`, `README.md`, `CLAUDE.md`, this log, the leg file (status). `.venv` reinstalled for the version.
**Verified**:
- Unit tests covering the change (the new file, `test_voices`, the playlist, saved-state, limits, resume, announcement, `say`, concurrency, drop and server tests, `test_version`): 677 run, all passing. The full suite has not been run; no real engine or speaker was used in this leg.
- Precedence, saved id, `voice` without `text`, bad voice in a batch, unknown playlist voice, `playlist_get`/clear/page, loading per DD-7, remade and present files, `say`'s early refusal, download failure through `controller.say`/`add`/`add_many`, a saved `piper:` voice after a change of default, and the four tools through the in-process client: `tests/test_voice_selection.py`.
- Tool descriptions read back from the registered tools; README and CLAUDE.md read in the edited sections.

### hat-and-alignment
**Status**: completed
**Started**: 2026-12-24
**Completed**: 2026-12-25
**Changed**: nothing in the code.
**Files**: this log, `flight.md`, the leg file.
**Verified** (without sound, on the test stack at 1.4.0): voices, refusals and saved ids over HTTPS as specified; both models downloaded and passed their hashes on first use (28.8 s for the first Kokoro segment, 8.8 s for the first `libritts` one); after a `kill -9` of the service process, playlists and voices came back and two deleted speech files were made again under their names (the Kokoro one byte for byte; Piper varies a little each time).
- Full suite before the session: 961 passed in 61 s.

**Listening** (operator, Kitchen, volume 30): the default, nine Kokoro voices (three British), a 30 s segment, two DJs with songs between, and `say` in a chosen voice. "It all sounded good." No favorites chosen, so `FAVORITE_VOICES` stays unset. A song interrupted by `say` at 0:10 went on from there. The Kitchen was left idle and alone at volume 30, as found; the test stack is stopped.
**Review fixes** (2026-12-25): pinned `en_US-lessac-medium.onnx.json` in `mcp_sonos/tts.py` (a fresh Hugging Face download equals the cached copy), and `.env.example` now says `PIPER_DATA_DIR` holds both engines' models.

---

## Decisions

---

## Deviations

- **Gender counts**: the flight's probe and the leg expected 432 female, 472 male. All three official speaker lists give 430 female, 474 male for the 904 speakers, so the data file and tests follow them. No design effect.
- `numpy` added to `pyproject.toml`: `tts.py` now imports it directly (already locked, same version).
- README credits (DD-2) and the `list_voices` line of the agent system prompt were written now, with the data and the tool they describe. The release note on the new default voice is still leg 2's.

---

## Anomalies

- **A song started late** (degraded, handled): the connection to the Kitchen dropped for some seconds as a song was due. The service held the playlist, spoke the announcement that came meanwhile, then started the song. Looks like the host's known short network drops (Mission 05); the song-with-announcement check was repeated without a drop.

---

## Session Notes

## Flight Director Notes
- Charter agreed by the operator 2026-12-23, with favorites moved from a built-in list to a setting, and with waiting for Flight 3 accepted.
- Design review 2026-12-23: approve with changes. All ten issues and the questions were added to DD-1, DD-4 to DD-11, Technical Approach and Verification. The serious one: resolving a voice before looking for the saved file would have silenced audio still on disk (DD-8). No second round: no decision was replaced.
- Operator approved the plan 2026-12-23, with the listening session and with a playlist voice set only at creation. Gate re-checked: one decision cluster, one leg plus the HAT. Status `ready`.
- 2026-12-24: plan rechecked against `main` at 49a326c; no design decision changed. Built on `sortie/03-voice-library-build`, because the planning branch is squash-merged and still checked out in another worktree.
- Implementation split into two legs, and the listening session moved before the code review, both from the Mission 05 debrief.
- Leg 1 tiered high-risk: security-sensitive downloads, and a shared interface (`tts.synthesize`) with existing consumers.
- Leg 1's gender counts (430/474, plan said 432/472) accepted: they follow three published lists, and nothing depends on the total.
- Leg 2 tiered high-risk: it changes the saved file and shared interfaces.
- Code review 2026-12-25: confirmed, nothing blocking. Two small findings fixed (a hash pin, a comment); checked by the Flight Director, no second review round.
