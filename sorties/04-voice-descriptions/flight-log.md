# Flight Log: Voice Descriptions

**Sortie**: [Voice Descriptions](flight.md)

## Leg Progress

### voice-descriptions
**Status**: completed
**Started**: 2026-12-25 15:16
**Completed**: 2026-12-25 15:17
**Changed**: `libritts` voices have a LibriTTS-P `description`; a `query` lists the most-agreed `libritts` matches first; 1.4.1.
**Files**: `mcp_sonos/libritts_descriptions.json` (new), `mcp_sonos/_voices.py`, `mcp_sonos/server.py`, `mcp_sonos/__init__.py`, `tests/test_voices.py`, `tests/test_version.py`, `README.md`, `CLAUDE.md`, this log, the leg file. The local editable install was refreshed to 1.4.1.
**Verified**: `tests/test_voices.py`, `test_voice_selection.py` and `test_version.py` pass (54). They cover the data counts and order, three speakers read off the source files (3922, 8699, 4535), the seven without words, "calm raspy" (101: 4, 49, 48), the combined filters, the words left out of responses and the tool's word list. Searching README, CLAUDE.md and the package for "gender only" wording finds nothing left. The full suite, the second generator and the built-image check were not run here.
**Review fixes**: commas in a query separate words, repeated words count once and only matches are ranked (a 20,000-word query takes well under a second); `list_voices` wording of the order; the package license in `pyproject.toml` is now `MIT AND CC-BY-4.0`. Files: `_voices.py`, `server.py`, `pyproject.toml`, `tests/test_voices.py`; the four test files pass.

---

## Deviations
The leg file named a local scratch path for the source files; it was replaced with a description, since the file is committed.

---

## Flight Director Notes
- 2026-12-25: qualified as a sortie: one outcome, one cluster of decisions, no new subsystem. No active mission covers it.
- Charter presented to the operator, who answered by setting the version to 1.4.1; taken as agreement to the rest.
- Design review 2026-12-25: approve with changes. It derived every probe number again from the source files, with the same results. All five issues and the suggestions are in DD-2, DD-3, DD-5 to DD-7 and Verification.
- Gate checked again: one cluster of decisions, one leg.
- Leg 1 tiered low-risk: it adds data and a sort order on one surface, over a design just reviewed.
- Verification: a second, separately written generator gave the same 897 descriptions. The built image reports 1.4.1 and contains them. The search order equals a simple reference implementation in 78 cases.
- Code review: nothing blocking; four small findings fixed and confirmed by the same reviewer.
- Unexplained: in one of the parallel full runs, one group of test files stopped with "1 error" after 1.7 s, before any test ran. Its output was not kept. The group then passed alone, all 965 tests passed in a second full parallel run, and 24 repeats of the collection step were clean.
