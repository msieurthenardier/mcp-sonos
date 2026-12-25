# Leg: voice-selection

**Status**: completed
**Flight**: [Voice Library](../flight.md)

## Objective
A voice can be chosen per playlist, per spoken segment and per `say`, and a saved segment keeps its voice.

## Context
Covers DD-6, DD-7, DD-10 and the 1.4.0 release. The flight's DDs are the spec. Builds on leg 1's `_voices.py` and `tts.synthesize(voice=<id>)`.

## Acceptance Criteria
- [x] Segment beats playlist beats default; `say` uses its own `voice` or the default. The resolved id, default included, is saved with the segment — verify: unit tests
- [x] `voice` without `text` is an error; one bad voice in a batch leaves the playlist unchanged and synthesizes nothing — verify: unit tests
- [x] A playlist whose saved voice is unknown refuses a spoken segment without its own `voice`, and says why — verify: unit test
- [x] `playlist_get` shows the playlist's voice when set, and each spoken segment's; `playlist_clear` and `playlist_from_page` keep the playlist's — verify: unit tests
- [x] Saving and loading follow DD-7: a pre-1.4.0 file, an unknown id, a `voice` that is not text on a playlist and on an item, and the item in `playing.json` — verify: unit tests
- [x] A segment whose file is missing is remade in its own voice under its saved name; one whose file is there plays whatever its voice — verify: unit tests
- [x] `say` refuses a bad voice before it synthesizes, joins the line, or takes a lock — verify: unit test
- [x] A failed model download in `say` is not reported as an unreachable speaker — verify: unit test through `controller.say`
- [x] A playlist created with a `piper:` default voice still takes new segments after `PIPER_VOICE` changes, in its own voice — verify: unit test
- [x] `voice` reaches the controller from `playlist_create`, `playlist_add`, a `playlist_add_many` item and `say` — verify: unit tests through the in-process MCP client
- [x] Tool descriptions carry DD-10's advice, `list_voices` says that `say` is how to hear a voice, and `say`'s `lang` text is corrected — verify: read them
- [x] README (tools, settings, agent system prompt, credits, release note on the new default voice) and CLAUDE.md describe the final behavior; version is 1.4.0 — verify: `tests/test_version.py`, and read them

## Implementation Guidance
- From leg 1: `_voices.check(value, default)` is for what a caller chooses; `_voices.canonical(value)` is only for saved and synthesis values; `_voices.default_voice()` raises on a bad `PIPER_VOICE`, so ask for it only when something new needs the default (a caller's own valid voice must work with a bad default).
- A playlist's saved voice is judged when a segment needs it, not when the file is loaded.
- A blank `voice` is treated as not given, like the other optional fields.
- "Not reported as unreachable" covers `add` and `add_many` too: they wrap synthesis errors with `raise ... from e`.
- `.env.example`, README and CLAUDE.md already describe the catalog, `FAVORITE_VOICES` and `PIPER_VOICE`; extend them, do not repeat them.
- `playlists.py` imports neither `tts` nor `_voices`: a resolver is injected, like `synthesize_voice`: `resolve_voice(chosen, inherited) -> id`. `chosen` (from the caller) goes through `check`, `inherited` (the playlist's saved voice) through `canonical`, neither means the default. It is called for spoken segments and by `create` when a voice is given, so a bad `PIPER_VOICE` affects nothing else. The manager turns its errors into `PlaylistError(f"{where}{e}")`.
- Without a resolver (bare managers in tests), a given `voice` is refused and `None` is passed on. The synthesis fakes in `tests/test_playlist_voice_items.py` and `tests/test_playlist_library.py` take the voice.
- A blank playlist `voice` in the saved file loads as not set.
- Voices are resolved during validation (`_normalize_item`), before songs are resolved or anything is synthesized. `add_many`, `add` and `replace` share that path; `replace` may name a playlist that does not exist yet.
- `describe` builds its own dict. `_snapshot`, `_load`, `_loaded_item`, `saved`, `to_dict` each need the field; `None` stays absent, so old responses are unchanged.
- A dropped playlist `voice` must make `_load` report incomplete, so the file is copied aside.
- `sent` in `playing.json` goes through `saved()` and `_loaded_item`.

---

## Post-Completion
Completion steps are Flight Control protocol, driven by the execution workflow.
