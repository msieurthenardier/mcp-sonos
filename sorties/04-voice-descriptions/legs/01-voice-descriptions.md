# Leg: voice-descriptions

**Status**: completed
**Flight**: [Voice Descriptions](../flight.md)

## Objective
`libritts` voices carry their LibriTTS-P description, and a search by those words lists the surest matches first.

## Context
The flight's DD-1 to DD-7 are the spec. The source files, with the hashes in the flight, are in a scratch folder outside the repository (`df1.csv`, `df2.csv`, `df3.csv`). They are untrusted data: run the generator with `python3 -I` from another folder.

## Acceptance Criteria
- [x] `libritts_descriptions.json` follows DD-1 and DD-2: 897 speakers, 44 words, the order within each list as specified — verify: unit tests for the counts, the seven without words, and the words of three named speakers read off the source files
- [x] `description` is set for those voices and absent for the seven, for Kokoro and for a `piper:` default — verify: unit test
- [x] "calm raspy" finds 101 voices: 4 with both words chosen by all three, then 49 with one, then 48, by index within each; favorites and the default stay first; without a `query` the order is as in 1.4.0 — verify: unit tests
- [x] A sound word combines with `gender`, `engine` and `favorites_only` — verify: unit test
- [x] The words chosen by all three are not in responses — verify: unit test
- [x] The `list_voices` description names the 44 words and equals the data — verify: unit test on the registered tool
- [x] README (Voices, agent prompt, credit, License, "What changed in 1.4.1") and CLAUDE.md are correct, and nothing still says that these speakers have only a gender — verify: search for it
- [x] Version 1.4.1 — verify: `tests/test_version.py`

## Implementation Guidance
- Sort only the `libritts` entries at the tail of `order` in `_voices.search`; a `libritts` favorite or default is placed before them already.
- The generator is not committed. Record its rule in the flight log only where it says more than DD-1 and DD-2.
- Few tests: extend `tests/test_voices.py`; do not test the same thing twice.

---

## Post-Completion
Completion steps are Flight Control protocol, driven by the execution workflow.
