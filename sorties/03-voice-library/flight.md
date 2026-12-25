# Sortie: Voice Library

**Status**: completed

## Charter

### Outcome
You or an agent can find a voice that suits the moment and have the DJ or an
announcement speak in it, with everything still running locally.

### Why Now
The current voice sounds unnatural. In a listening test (2026-12-23) the operator
chose Piper `libritts_r` as the default and wanted the Kokoro voices available too.

### Success Criteria
- [x] `list_voices` can list and search all 28 English Kokoro voices and all 904 `libritts_r` speakers, and puts the voices named in `FAVORITE_VOICES` first, marked as favorites. With the setting empty, it works the same without any marked.
- [x] A voice can be set on a playlist, a single spoken segment, or `say`. The most specific one wins, and with none set `libritts_r` is heard.
- [x] A segment keeps its voice after a restart, even if its audio file has to be made again. Playlists saved before this change still load and play.
- [x] An unknown voice is refused with a clear error, and changes and downloads nothing.

### Constraints
- Speech is made locally: no cloud service, API key or GPU. Internet is needed only to download models.
- Model downloads are checked against pinned hashes.
- Existing tool calls work unchanged, and `PIPER_VOICE` still works.
- Out of scope: other languages, the rest of the Piper catalog, voice blending, voice cloning, re-voicing existing segments.
- Starts only after Mission 05 Flight 3 has merged (operator, 2026-12-23): it builds on saved playlists.

---

## Pre-Flight

### Objective
Add Kokoro as a second local speech engine beside Piper, behind the one function
all speech already goes through. A catalog names every voice; `list_voices`
searches it, and playlists, spoken segments and `say` accept a voice from it. Each
segment saves the voice it was made with. Target release: **1.4.0**.

### Open Questions
- [x] Which voices? → English Kokoro and `libritts_r` only (operator)
- [x] Favorites? → A list in `.env`, nothing built in (operator)
- [x] Can both engines share one process, the service's base image, and its Python? → Yes, probed
- [x] Can 904 numbered speakers be told apart? → By gender only; the dataset labels all of them
- [x] A guided listening session at the end? → Yes (operator)
- [x] Can a playlist's voice change after it is created? → No, only set at creation (operator)

**Probes (2026-12-23, this PC's CPU, `kokoro-onnx` 0.6.1, `piper-tts` 1.9.2, `onnxruntime` 1.32.0):**

| Question | Result |
|---|---|
| Speed | Kokoro makes about 3 s of speech per second of work: 0.6 s for "Dinner is ready.", 3-5 s for a 12 s segment, 17-21 s for 1,000 characters. `libritts_r`: 0.3 s for 8 s |
| Memory (the process) | Piper `libritts_r` about 150 MB. Kokoro alone: about 650 MB when fed sentence by sentence, 1.2 GB when fed 1,000 characters at once. Turning off `onnxruntime`'s memory arena did not lower the peak |
| Several threads | Kokoro's voice file is read lazily and **fails when two threads load a voice at once** (`BadZipFile`) |
| Base image | `python:3.12-slim-bookworm` runs both with no system package added |
| Dependencies | `kokoro-onnx` needs Python 3.10-3.13, and no PyTorch. New: `phonemizer`, `espeakng-loader`, and small helpers; `numpy` and `onnxruntime` are locked already, at the same versions |
| Text with nothing to say | An empty text raises `ValueError`; `"..."` gives 0.3 s of sound |
| Speaker labels | All 904 `libritts_r` speakers appear in the LibriSpeech speaker list: 432 female, 472 male (corrected in leg 1: 430 and 474). A few labels look doubtful |

### Design Decisions

**DD-1 Voice ids**: `kokoro:<name>` (`kokoro:af_heart`) and `libritts:<speaker>` (`libritts:3922`, the dataset's own speaker id, not the model's index).
- Tools accept catalog ids only, matched without regard to case. Anything else is an error that suggests close matches and names `list_voices`. Checking an id reads no file and no network.
- `piper:<voice name>` exists only for `PIPER_VOICE` and saved segments. Tools refuse it unless it is the current default, which `list_voices` then shows as an entry with only its name.
- A saved `piper:` segment whose audio must be remade downloads that model again if needed, unpinned with a warning, as Piper names do today. It was the operator's own setting.
- Rationale: Piper downloads by name, so free text could start surprise downloads.

**DD-2 The catalog**: a new leaf module `mcp_sonos/_voices.py` plus a data file in the package, `libritts_speakers.json`, listing speaker id and gender in the model's index order. It is generated once and committed.
- Each voice has `id`, `engine`, `name`, `gender`, `language` (`en-US`, `en-GB`), an optional `description`, and for Kokoro the model author's quality `grade`.
- The list is fixed per release, so nothing is cached or refreshed. A test compares the speaker order with a committed copy of the model's `speaker_id_map` hash.
- Reader names in the source list are left out: they are real people, and nothing needs them. Gender is described as the dataset's label.
- The README credits LibriSpeech/LibriTTS-R (CC BY 4.0) and Kokoro (Apache 2.0).
- Do not name anything `voices/`: `.gitignore` excludes that folder name.

**DD-3 `list_voices(query?, gender?, language?, engine?, favorites_only=false, limit=30, offset=0)`**
- Order: favorites as listed in the setting, the default, Kokoro by grade then name, then `libritts` by index. So a plain call shows the notable voices, and `total` says how many more there are.
- `query` matches like the music library: every word must appear in the id, name, gender, language or description, ignoring case and accents.
- Each entry has `favorite` and `default` only when true. The response also gives `default` and, if any, `unknown_favorites`.
- The tool description tells the agent to prefer favorites, and that `libritts` speakers have only a gender, so `say` is how to hear one.

**DD-4 `FAVORITE_VOICES`**: comma-separated ids, read once at start. Unknown entries are skipped, logged, and returned as `unknown_favorites`; they never stop the service. A repeated entry counts once. Favorites restrict nothing. Added to README, `.env.example` and `compose.yaml` (name-only form).

**DD-5 The default voice**: `PIPER_VOICE` accepts a Piper name, as today (with or without `piper:`), or a catalog id such as `kokoro:bm_george`. Unset now means `libritts:3922`.
- `en_US-libritts_r-medium` is the same voice as `libritts:3922` and becomes that id.
- A bad value fails when something new is spoken in the default voice, naming the setting. Other voices, and speech already on disk, keep working. `list_voices` never raises: it gives the value and `default_error`.
- Trade-off: the name says Piper although it can select Kokoro. A second setting would need precedence rules.
- Users without the setting will hear a new voice after updating, and the model (79 MB) downloads at first use. Release note.

**DD-6 Which voice speaks**: segment, else playlist, else default. For `say`: its own `voice`, else default.
- `playlist_create(name, voice?)` sets a playlist's voice. `playlist_add(text=…, voice?)` and `playlist_add_many` items set a segment's. `voice` without `text` is an error.
- **Resolved when the segment is added** and saved with it, defaults included. Changing `PIPER_VOICE` later therefore never changes a saved segment.
- `playlist_get` shows a playlist's `voice` when set, and each spoken segment's. `describe` builds that response itself, so it changes too, not only `to_dict`.
- If a playlist's saved voice is unknown to this release, adding a spoken segment without its own `voice` is refused with an error that says so. It never falls back silently.
- `playlist_clear` and `playlist_from_page` keep the playlist's voice. To change it: delete and create again, or name a voice per segment. No new tool.
- All voices in a call are checked before anything is synthesized, so one bad id leaves the playlist unchanged.
- `say` checks its voice before it joins the announcement line, holds music or takes a lock.

**DD-7 What is saved**: `voice` on a spoken item, and on a playlist when set. The file stays version 1.
- A segment without `voice` (saved before 1.4.0) loads as is and, if its file is missing, is made again in the current default, exactly as today.
- An id that a later release no longer knows stays saved. If the audio must be made again, that item is skipped as unavailable speech is today.
- Going back to 1.3.0: its loader ignores unknown keys, so playlists load and play, but its next write drops the voices.
- A `voice` that is not text is damage: on a playlist it is dropped with a log line, the playlist loads, and the file is copied aside as for any partly loaded file. On an item, the item is skipped, like its other fields. Unknown but well-formed ids are kept.

**DD-8 Engines**: `tts.synthesize(text, cache_dir, voice=<id>)` stays the only entry. For new speech it resolves the id, checks the cache, then calls the engine.
- **Remaking saved speech looks for the file by name before it looks at the voice.** Otherwise an unknown id or a bad `PIPER_VOICE` would silence audio that is still on disk.
- The cache key uses the resolved id, so two speakers of one model never share a file. It also includes a constant to raise whenever a release changes how an engine sounds. Files already saved are found by name and are not affected.
- An id resolves to a model and a speaker number. **Loaded models are kept per model, not per voice**: 904 speakers share one 79 MB model.
- **Kokoro runs one synthesis at a time, under its own lock**, loading included but downloading not. That covers the thread fault above and keeps memory to one job. The cache is checked again once the lock is held, since a worker and the startup thread can want the same file. Never taken under the control lock, like all synthesis.
- Text goes to Kokoro in groups of whole sentences up to about 300 characters, joined into one file. That halves peak memory, and the model's author says long passages are rushed. About 0.25 s of silence goes between groups, because the library trims the ends. A group with no letters or digits is joined to its neighbor, as it would raise. A single longer sentence is left to the library's own splitting.
- British voices use British pronunciation (`en-gb`). Output is 24 kHz mono 16-bit WAV.
- An engine loads at first use and stays loaded. Kokoro costs nothing until someone picks it.
- Trade-off: an announcement in a Kokoro voice may wait for a DJ segment being made. The default is not affected.

**DD-9 Models**: files stay in `PIPER_DATA_DIR` (Compose's `voices` volume), so nothing new is mounted. Downloaded at first use, with the existing steps (temporary file, check, rename, quarantine on mismatch).
- The download code is generalized: pins and checks go by **file name**, for new and existing files alike, and each file has its own address. Today pins go by voice name, only the `.onnx` is checked, and every address is Piper's. The `.json` pin matters: it fixes the speaker order the catalog relies on.
- Downloads have a lock of their own, so one never holds up synthesis with a model that is already there.

| File | From | Size | SHA-256 |
|---|---|---|---|
| `en_US-libritts_r-medium.onnx` | Hugging Face `rhasspy/piper-voices` | 79 MB | `10bb85e071d616fcf4071f369f1799d0491492ab3c5d552ec19fb548fac13195` (matches the published hash) |
| `en_US-libritts_r-medium.onnx.json` | same | 20 KB | `b471dc60d2d8335e819c393d196d6fbf792817f40051257b269878505bc9afb3` |
| `kokoro-v1.0.onnx` | GitHub `thewh1teagle/kokoro-onnx`, release `model-files-v1.0` | 326 MB | `7d5df8ecf7d4b1878015a32686053fd0eebe2bc377234608764cc0ef3636a6c5` |
| `voices-v1.0.bin` | same | 28 MB | `bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d` |

- GitHub publishes no hash for the Kokoro files, so those pins record what was downloaded and tested on 2026-12-23.
- Other `PIPER_VOICE` models keep today's behavior: used unpinned, with a warning.
- A failed download fails that one call and leaves nothing half-written; the next call tries again. It is raised as its own error without the network error behind it, or `say` would report the *speaker* as unreachable (`_reach.py`).
- SHA-256 is used only to check integrity. No post-quantum concern.

**DD-10 Long adds**: speech is still made before `playlist_add_many` returns. Ten Kokoro segments take about 40 s, and the first use adds a 354 MB download.
- The tool descriptions say so and advise about 5 Kokoro segments per call. If a client gives up waiting, the call still finishes, and its items appear all at once at the end: wait, then check `playlist_get`, and do not send it again.
- `say` also makes its speech first, before it joins the line, as today. With Kokoro that is up to about 20 s for a long text, plus any first download. In that time a `stop` does not cancel it, a later quick `say` can go first, and the 60 s limit does not yet run. Accepted; its description recommends short texts for Kokoro voices.
- Trade-off: background synthesis would remove the wait, but changes what "added" means. Not for this sortie.

**DD-11 Python versions**: `requires-python` becomes `>=3.10,<3.14`, because `kokoro-onnx` supports no newer version. The image uses 3.12.
- Trade-off: running from source on 3.14 stops being possible until it does.

**DD-12 Test apparatus**: the test stack, as in Flight 3.
- Act: MCP calls over HTTPS; deleting a speech file inside the container; killing the process inside it.
- Observe: tool responses; `playlists.json` and the speech folder inside the container; SoCo from the host for what a speaker plays. The same text and voice gives the same file name, so a remade file is tied to its voice by unit tests.
- **Not observable by a program: whether it sounds right.** That is what the listening session is for. No behavior test is written: the only new thing speakers do is play another WAV.

### Prerequisites
- [x] Mission 05 Flight 3 has merged to `main`, and this branch starts from it
- [x] The plan is rechecked against the merged code (2026-12-24: it holds)
- [x] Both engines work together in one process and on the service's base image (probed)
- [x] All 904 speakers have a gender label (probed)
- [x] Hashes recorded; the Piper model's matches the published one
- [x] No new port, mount or volume, so no conflicts
- [x] About 0.5 GB of disk and 1 GB of memory free for the service when Kokoro is used

---

## In-Flight

### Technical Approach
`_voices.py` knows voices and nothing else. `tts.py` knows engines, models and the
speech cache. `playlists.py` resolves segment, playlist and default, through an
injected function so it still imports neither. The controller joins them, and
`server.py` stays thin.

Interfaces that change, with every caller updated in leg 2: `synthesize_voice(text)`
and `ensure_speech(name, text)` gain the voice; `_normalize_item`'s pending text entry
carries it; `PlaylistManager.create` takes it. `PlaylistItem`, `saved`, `_loaded_item`, `_snapshot`, `_load`, `to_dict` and `describe` carry it; `playing.json` uses the same item functions. Test fakes for synthesis and `_VoiceCache` follow, `conftest.py` clears `FAVORITE_VOICES`, and the `lang` description of `say` is corrected.

### Legs

> **Note:** These are tentative suggestions, not commitments. Legs are planned and created one at a time as the flight progresses. This list will evolve based on discoveries during implementation.

- [x] `engines-and-catalog` - DD-1 to DD-5, DD-8, DD-9, DD-11: catalog, Kokoro, pinned downloads, `list_voices`, dependencies and both lock files, their settings and docs
- [x] `voice-selection` - DD-6, DD-7, DD-10: voices on playlists, segments and `say`, saved; README, agent prompt, CLAUDE.md, version 1.4.0
- [x] `hat-and-alignment` - Build the test stack, check restart and remade speech (DD-12), then a listening session on a real speaker: the default, several Kokoro voices, two DJs in one playlist, `say` with a voice. The operator picks `FAVORITE_VOICES` and may supply the descriptions in their own words. **Flown before the code review**, so what it changes is reviewed too

Split in two on 2026-12-24 (Mission 05 debrief): the real engines are proven in the image before anything saved depends on them.

---

## Post-Flight

### Verification
- The unit suite passes, without downloading a model. It covers: search, order and paging; favorites with typos; segment over playlist over default; one bad voice in a batch; `voice` without `text`; saving and loading, including a pre-1.4.0 file and an unknown id; remaking a missing file in its own voice; a file that is present playing although its voice is unknown or the default is bad; a playlist with an unknown voice; a failed download not blamed on the speaker; `PIPER_VOICE` in each form; a hash mismatch; and two threads using Kokoro at once.
- Real engines, once, in the built image: one line in each engine, two Kokoro calls at the same time, and Piper beside Kokoro.
- `docker compose config` with `FAVORITE_VOICES` set and unset.
- The listening session.
- Updating the live service is a separate step that needs the operator's go-ahead.
