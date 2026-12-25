# Sortie: Voice Descriptions

**Status**: completed

## Charter

### Outcome
You or an agent can find a `libritts` voice by how it sounds, such as "calm and
raspy", instead of by gender alone.

### Why Now
The [Sortie 03 debrief](../03-voice-library/flight-debrief.md) found that voices can
have a description but none does, so 904 of 932 voices cannot be told apart without
listening. LibriTTS-P has descriptions of these speakers by people who listened to them.

### Success Criteria
- [x] 897 `libritts` voices show a description made of the LibriTTS-P words that at least two of the three annotators chose, with none of those words left out.
- [x] `list_voices` finds voices by those words, alone or combined with the existing filters. "calm raspy" finds 101 voices.
- [x] The README credits LibriTTS-P's authors, with links to the source and the CC BY 4.0 license, and says how the data was changed.
- [x] Existing voice ids, saved playlists and the default voice work as before.

### Constraints
- The words ship in the package; the service downloads nothing for them.
- No descriptor is left out, "sexy" included (operator).
- Released as **1.4.1** (operator).
- Out of scope: descriptions of Kokoro voices, accents, and LibriTTS-P's measured pitch, speed and loudness.

---

## Pre-Flight

### Objective
Fill the empty `description` of the `libritts` voices from LibriTTS-P, and make a
search by those words show the surest matches first.

### Open Questions
- [x] Which words? → Those at least two of three annotators chose (operator)
- [x] Leave any descriptor out? → No (operator)
- [x] Keep "slightly" and "very"? → No, see DD-1
- [x] Is the data licensed for this? → Yes, CC BY 4.0, with credit

**Probes (2026-12-25, LibriTTS-P commit `e79ba689898057ee9ea0986588a7950ef963d9d7`, our 904 speakers):**

| Question | Result | Source |
|---|---|---|
| Coverage | 897 speakers. Without: 6032, 2074, 8097, 3546, 1734, 157, 4071 | `data/df1_en.csv`, `df2_en.csv`, `df3_en.csv` |
| Words per voice under the rule | 6 to 19, median 12; chosen by all three: median 3 | same |
| Vocabulary under the rule | All 44 words. Most common: adult-like 759, intellectual 687, calm 650. Rarest: nasal 1 | same |
| One word inside another | None among the 44 | same |
| Annotators against the gender label | 8 labeled female have "masculine", 4 labeled male have "feminine" | same, with `libritts_speakers.json` |

SHA-256 of the files: `df1_en.csv` `ac0b0c1eb8ab8eaabb4aa90d250360abf85cca9444018ae72ec8573407e8b324`,
`df2_en.csv` `5792233484f4275c50953509d40cd702b5b2f4d39ce371e02fdaf0bf3219446d`,
`df3_en.csv` `de3ea6f9de487c2fcbcf1e09986562d77e67a67e307569ac3234d11bd643fd7a`.
Format: one speaker per line, `<speaker>|<word>,<word>,...`, no header.

### Design Decisions

**DD-1 The rule**: strip a leading "slightly " or "very ", then keep each word that at least two of the three files give the speaker. One annotator counts once per word.
- Rationale: annotators often agree on a word and differ on its strength.
- Trade-off: "very calm" and "slightly calm" read the same.

**DD-2 The data**: a new package file, `mcp_sonos/libritts_descriptions.json`: speaker id → `[words all three chose, words two chose]`. Generated once and committed; the seven speakers without words are left out of it. They are exactly those of ours that LibriTTS-P itself advises to exclude: five whose recordings mix genders under one id (6032, 2074, 8097, 3546, 1734) and two that were not annotated (157, 4071). `libritts_speakers.json` is unchanged.
- Within each of the two lists the rarest word comes first, counted over all kept words of our speakers, then by alphabet. "raspy" says more than "adult-like", which 759 voices have.
- `description` is both lists joined by ", ". A voice without words has none, as now.
- Read once at import, like the speaker list. Its source of truth is the release, so it is never stale.
- Trade-off: no generator in the repository. The rule, commit and hashes above are enough to make it again.

**DD-3 Search**: matching stays as it is: every word of the query must appear, ignoring case and accents. With a `query`, the `libritts` part of the list is ordered by how many query words were found among the words all three annotators chose, most first, then by index as now.
- "Found" means the same as in matching: "adult" counts "adult-like". The words all three chose are kept in a field of `Voice` that responses leave out.
- Favorites, the default and Kokoro keep their places before them. Without a `query` nothing changes.
- Rationale: "calm" alone matches 650 voices.
- Paging stays stable: the order depends only on the query and the release.

**DD-4 Gender**: the `gender` field and filter keep the dataset's label, also where the annotators heard otherwise. "masculine" and "feminine" are ordinary words of the description.

**DD-5 What agents are told**: the `list_voices` description lists the 44 words, since an agent cannot guess them, and says that they describe the recorded reader, that most-agreed matches come first, and that Kokoro voices have no description, so searching by sound finds only `libritts` ones. The README agent prompt says the same briefly, without the list.
- Three texts say today that these speakers have only a gender: the `list_voices` description, README "Voices" and the README agent prompt. All three change, and mention the seven without words.
- A test compares the listed words with the words in the data file, so they cannot drift apart.
- Trade-off: about 100 tokens more in the tool list.

**DD-6 Credit**: README Acknowledgements names the authors (Kawamura, Yamamoto, Shirahata, Hasumi, Tachibana), LibriTTS-P, its repository and paper, and CC BY 4.0, and says: strength words dropped, words fewer than two annotators chose dropped, limited to the model's speakers, the rest merged and reordered into one description. The README is packaged as the project's readme, so the credit travels with the wheel. README "License" says that this data file is CC BY 4.0, unlike the MIT code.

**DD-7 Version**: 1.4.1, the operator's choice; CLAUDE.md's rule would make it a minor release. `tests/test_version.py` names the version too. README gets a "What changed in 1.4.1".

### Prerequisites
- [x] 1.4.0 is merged and released
- [x] The three source files are at hand, with recorded hashes
- [x] No new dependency, setting, port or volume

---

## In-Flight

### Technical Approach
`_voices.py` joins the new file to the `libritts` voices when it builds the catalog, and
`search` gains the ordering. `server.py` changes only in its descriptions. Nothing in
speech, playlists or saved state changes.

### Legs

> **Note:** These are tentative suggestions, not commitments. Legs are planned and created one at a time as the flight progresses. This list will evolve based on discoveries during implementation.

- [x] `voice-descriptions` - All of DD-1 to DD-7, with tests, README and CLAUDE.md

No listening session: how voices sound does not change.

---

## Post-Flight

### Verification
- Unit tests: the counts in the probe table; the words of a few named speakers, taken from the source files; no words for the seven; the order with and without a query ("calm raspy": 4 voices with both words chosen by all three, then 49 with one, then 48); a sound word combined with `gender` and with favorites.
- The descriptions are generated again from the source files by a second, separately written script and compared.
- `list_voices` through the test stack or the built image shows the descriptions, which proves that the file is packaged.
- Updating the live service is a separate step that needs the operator's go-ahead.
