# Flight Debrief: Voice Library

**Date**: 2026-12-25
**Flight**: [Voice Library](flight.md)
**Status**: completed
**Duration**: 2026-12-24 - 2026-12-25
**Legs Completed**: 3 of 3
**Plugin version**: 2.0.0

## Outcome
Objective met. Version 1.4.0, PR #30. The operator had the live service updated from the branch before the merge; it is healthy.

| Charter criterion | Result | Note |
|---|---|---|
| `list_voices` lists and searches 28 Kokoro and 904 `libritts_r` voices, favorites first | Met | 932 on the live service. Favorites are proven by unit tests only: the operator chose none |
| A voice on a playlist, a segment or `say`; the most specific wins; else `libritts_r` | Met | Unit tests, and heard on a speaker |
| A segment keeps its voice after a restart, also when its audio is made again; older playlists load | Met | Service killed on the test stack, two files remade. The live service loaded a playlist saved by 1.3.0 (songs only); older spoken segments are covered by unit tests |
| An unknown voice is refused, changing and downloading nothing | Met | Over HTTPS on the test stack |

The outcome sentence, "find a voice that suits the moment", is met only in part: see `description` below.

**Right vehicle?** Yes. One cluster of decisions, and no design decision was reversed.

## Findings

**What worked**
- Splitting the single planned leg. Both real engines spoke in the built image, without network, before the saved format changed.
- A design check before each leg: 16 findings, none high. Among them: nothing checked that a speaker id reaches the right speaker, the "no downloads in tests" check could not fail, and a playlist could have refused segments after a change of `PIPER_VOICE`.
- Listening before the code review. It needed no code change this time, and any change would have been reviewed.
- Looking for saved speech by file name before looking at its voice (DD-8), and saving the resolved voice (DD-6): a setting or catalog change cannot silence or alter what is saved.

**What did not**
- `description` has no source. The field is listed, searched and named in the tool description, but no voice has one: the plan left it to the operator as an option. An agent can choose only by gender, accent and Kokoro's quality grade.
- The plan recorded a wrong probe result (432/472 genders; three published lists give 430/474), and the leg repeated it as the expected value. No effect, but the probe named no source to check it against.
- The new pinning scheme (by file name) was not applied to every existing entry. The config of `en_US-lessac-medium` stayed unpinned until the code review.
- The first song of the two-DJ show started late, because the connection to the speaker dropped. The service recovered. The short drops noted in Mission 05 are still unexplained.

**Technical debt**
- No committed test uses a real engine. The image check from leg 1 is not in the repository, so an update of `kokoro-onnx`, `piper-tts` or `onnxruntime` could pass the suite and not speak.
- Piper models are fetched from Hugging Face's `main` branch but checked against fixed hashes. If upstream replaces a file, a fresh install cannot speak in the default voice.
- A missing Kokoro segment is remade in the playlist worker. On a service without the model, that includes a 354 MB download, visible only in the log.
- The first Kokoro segment took 28.8 s with its download, inside the tool call (DD-10 accepts this). Reconsider with any further engine.

**Tests**: 961 passed, none failed or skipped, no flakes seen. 61 s serial (Mission 05 Flight 3: 902 in 59.6 s); 25 s or less in four parallel groups. The 63 tests in the three voice test files take 1.6 s together. No redundant tests found.

## Methodology Observations
- **Hardware before review** (`agentic-workflow`, 2b to 2d; plugin 2.0.0): the workflow puts the interactive leg after the autonomous legs' review and commit. We put it before, as the Mission 05 debrief advised, and so departed from the skill. Cost here: none. Third flight in a row where the default order was a concern (Mission 05 Flights 2 and 3).
- **Probe values as expected results** (`sortie`/`flight`, planning): a probed number became an acceptance value without its source, and was wrong. Cost: a deviation to investigate and explain.
- **Debrief not enforced** (`sortie`, `flight-debrief`; plugin 2.0.0): Sortie 02 landed on 2026-12-23 and was never debriefed. It still reads `landed`, and planning this sortie did not point that out.

## Action Items
- [ ] A committed engine check that runs in the built image without a speaker, for dependency updates.
- [ ] Fetch the Piper models from a fixed revision instead of `main`: squawk [0024](../../squawks/0024-piper-models-from-moving-branch.md).
- [ ] CLAUDE.md's setup command does not mention the new Python limit (`<3.14`): squawk [0025](../../squawks/0025-claude-md-python-limit.md).
- [ ] Decide where voice descriptions come from, or remove the field.
- [ ] Debrief [Sortie 02](../02-music-library/flight.md), which is still `landed`.
- [ ] Find what makes the PC lose its network for a moment (from Mission 05).
- [ ] Routine maintenance is still due: the last inspection was 2026-06-02.
