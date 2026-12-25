# Flight Debrief: Voice Descriptions

**Date**: 2026-12-25
**Flight**: [Voice Descriptions](flight.md)
**Status**: completed
**Duration**: 2026-12-25 - 2026-12-25
**Legs Completed**: 1 of 1
**Plugin version**: 2.0.0

## Outcome
Objective met. Version 1.4.1, PR #31. The operator had the live service updated from the branch before the merge; it is healthy.

| Charter criterion | Result | Note |
|---|---|---|
| 897 voices show the words at least two of three annotators chose, none left out | Met | A second, separately written generator gave identical data |
| `list_voices` finds voices by those words, alone or with filters; "calm raspy" finds 101 | Met | Also on the live service. Other phrasings are weaker, see below |
| README credit, license and changes | Met | The package metadata names both licenses too |
| Ids, saved playlists and default voice as before | Met | Without a query the order equals 1.4.0's; the live playlist loaded in full |

**Right vehicle?** Yes: one cluster of decisions, one leg. It is a direct follow-up to an action item of Sortie 03.

## Findings

**What worked**
- Measuring the source data before the design: coverage, vocabulary, disagreement with the gender label. The architect derived every number again, and none changed.
- Two generators written apart from each other, for data nobody can check by reading.
- A test that compares the 44 words in the tool description with the data.
- The independent review. It found that a copied "calm, raspy" lost 16 of 101 voices, and that a very long query took 26 s.

**What did not**
- DD-3 kept the matching of names and genders for a search by sound. Every word must appear, so "calm raspy" finds 101 voices, but "calm and raspy" and "calm raspy voice" find none, and neither do words outside the list, such as "warm" or "deep". Agents are given the list, which softens this. The design tested only its own example.
- The design added work per query word without a limit on `query`. The cost is fixed; the length is still unlimited.
- DD-6 did not think of the license in `pyproject.toml`.
- One group of test files stopped with "1 error" before any test ran, once, and its output had not been kept. Not seen again in two more full parallel runs and 24 repeats of the collection. No agent was editing files then. Unexplained.

**Technical debt**
- That repeated query words count once has no test.
- The generator is not in the repository. The rule, commit and hashes in the flight are enough to write it again, as was done twice.

**Tests**: 965 passed, none failed or skipped (Sortie 03: 961). 22 s in four parallel groups. No redundant tests found.

## Methodology Observations
None. (The version, 1.4.1, was the operator's choice for a new capability and is no precedent for CLAUDE.md's rule.)

## Action Items
- [ ] Make the search by sound forgiving: ignore filler words and punctuation, and say which words were not known. Test it with phrases an agent would really send. Set a length limit on `query` in the same change.
- [ ] A test that repeated query words count once.
- [ ] A committed check of the built image, for the packaged data and the real engines (open since Sortie 03).
- [ ] When tests run in parallel, keep each group's output.
