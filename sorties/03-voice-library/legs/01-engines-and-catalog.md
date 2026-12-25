# Leg: engines-and-catalog

**Status**: completed
**Flight**: [Voice Library](../flight.md)

## Objective
`tts.synthesize` speaks in any catalog voice through Piper or Kokoro, with pinned downloads, and `list_voices` lists and searches the catalog.

## Context
Covers DD-1 to DD-5, DD-8, DD-9, DD-11 of the flight. Read them in full: they are the spec, and this leg only adds to them. Choosing and saving voices on playlists and `say` (DD-6, DD-7, DD-10) and the 1.4.0 bump are leg 2; do not start them. After this leg, everything speaks in the resolved default.

## Acceptance Criteria
- [x] The catalog holds 28 English Kokoro voices and 904 `libritts` speakers in the model's index order, and a test pins that order by hash — verify: unit tests
- [x] `list_voices` follows DD-3: order, search, filters, paging, `favorites_only`, `total`, `default`, `default_error`, `unknown_favorites` — verify: unit tests, through the MCP tool for one of them
- [x] `PIPER_VOICE` resolves as in DD-5 in each form (unset, Piper name, `piper:` name, catalog id, `en_US-libritts_r-medium`, bad value) — verify: unit tests
- [x] A speech file that exists by its saved `name` is returned without looking at the voice, also when the voice is unknown or the default is bad — verify: unit test
- [x] Unknown ids are refused with close matches and a pointer to `list_voices`, with no file or network access — verify: unit test
- [x] Every pinned file is checked by file name, new or already there, `.json` included; a mismatch is quarantined; a failed download leaves nothing half-written, is retried by the next call, and `_reach.unreachable()` is false for it, including a timeout or reset in the middle of the transfer — verify: unit tests with a fake `urlopen`
- [x] Two threads using Kokoro at once run one at a time and both succeed; a download does not block synthesis with a model already loaded — verify: unit tests with fake engines
- [x] DD-8's engine behavior: sentence groups of about 300 characters, 0.25 s of silence between them, a group without letters or digits joined to its neighbor, one longer sentence passed on whole, `en-gb` for British voices, and a cache key from the resolved id plus the sound-version constant — verify: unit tests with a fake Kokoro
- [x] `libritts:<id>` reaches Piper as that speaker's model index — verify: unit test. The order hash is derived from the pinned `.onnx.json`, not from our own data file; say how in the test
- [x] A download shorter than its `Content-Length` fails, and no failure leaves a `.part` file — verify: unit test
- [x] No unit test can download: an autouse fixture in `conftest.py` points `PIPER_DATA_DIR` at a temporary folder and makes the download's `urlopen` raise — verify: the fixture
- [x] With the real engines in the built image: one line from each, two Kokoro calls at the same time, Piper and Kokoro at the same time in one process (both use espeak-ng); output is a valid mono 16-bit WAV (22050 / 24000 Hz) — verify: `docker build -t mcp-sonos-voicetest .`, then `docker run --rm` with a script and a model folder in your scratch directory
- [x] Both lock files regenerated with the documented commands; no unrelated version moved — verify: `git diff requirements*.lock`
- [x] `FAVORITE_VOICES` and the changed `PIPER_VOICE` are in README, `.env.example` and `compose.yaml` (name-only) — verify: `docker compose config` with it set and unset

## Implementation Guidance
- Details the DDs leave open:
  - `engine` is `kokoro` or `piper`; `libritts` voices are `piper`, `en-US`, with the speaker id as `name`. A non-catalog `piper:` default is left out by a `gender` or `language` filter and kept by `engine=piper`.
  - A bad `PIPER_VOICE` (`default_error`) is judged by form only: an unknown catalog id, or a name not shaped `<lang>-<speaker>-<quality>` in a strict character set, since it becomes a path. A well-formed name that does not exist fails at download.
  - In `query`, a gender word matches whole, so `male` does not find `female`.
  - Grades sort by an explicit ranking (`B+` before `B`).
  - `say` cannot take a voice yet, so `list_voices` does not mention it for hearing one; leg 2 adds that.
- After regenerating the locks, `uv pip sync` the `.venv` as in CLAUDE.md. README's Python versions change too (`<3.14`). The mounted scratch model folder must be writable by UID 1000.
- Lock order: model download lock, engine locks and `_speech.lock` are separate; never hold `_speech.lock` during synthesis, or any of them under the control lock.
- `_voices.py` is a leaf: no `soco`, no engine import. Import `kokoro_onnx` lazily, so a service that never uses it pays nothing.
- `tts.synthesize`'s signature stays; `controller.py` looks `synthesize` up as a module global at call time because tests patch it. Keep that.
- `tests/test_limits.py` and `tests/test_play_now.py` patch `tts._VoiceCache.get`; `tests/test_tts_verify.py` uses `KNOWN_VOICE_HASHES`. Update them to the new shape rather than keeping aliases.
- `tests/conftest.py` must clear `FAVORITE_VOICES`.
- The wheel must contain `libritts_speakers.json`; check in the built image, not from the source tree.
- Gender labels: LibriSpeech/LibriTTS's own speaker list. Kokoro grades: the model author's `VOICES.md`. Expected: 432 female, 472 male. Do not commit reader names. Record the sources in the flight log.
- Never touch the live stack (`mcp-sonos`), its containers, volumes or image tag, and send nothing to a speaker.

---

## Post-Completion
Completion steps are Flight Control protocol, driven by the execution workflow.
