# Mission Debrief: Always-On Sonos Service

**Date**: 2026-12-24
**Mission**: [Always-On Sonos Service](mission.md)
**Status**: completed
**Duration**: 2026-12-22 - 2026-12-24
**Flights Completed**: 3 of 3 (the optional alignment flight was not flown)
**Plugin version**: 2.0.0

## Outcome Assessment

### Success Criteria Results
| Criterion | Status | Notes |
|-----------|--------|-------|
| A LAN client connects over HTTPS and controls the speakers | partially met | Works from WSL and Windows on the host PC. A phone reached the endpoint. No client on another device has authenticated yet; the operator chose to try that in daily use |
| Bad tokens refused; no start without one | met | Flight 1 |
| Conflicting calls never corrupt state | met | `shared-control`, Flights 2 and 3 |
| Stop, pause and volume work during a clip; a failed stop is reported | met | `shared-control` |
| No call depends on a long request | met | Flight 2 |
| The container finds the speakers and is audible | met | Flight 1, confirmed by ear |
| Comes back unattended, and reports its health | met, one part untested | Crash and hang tested. A container-engine or PC restart was not (operator's choice) |
| Saved playlists survive, and a playing one resumes | met | `restart-recovery` 15 of 15 |
| Speech and staged files are bounded | met | Limit in Flight 3; Sortie 02 removed staging |
| stdio is gone; docs cover setup and migration | met | Five sentences on restarts are out of date (squawk 0021) |

### Overall Outcome
Achieved, and still the right goal. The service replaced the per-session servers, released as 1.0.0, 1.2.0 and 1.3.0. The operator used it daily from Flight 1, which also led to [Sortie 02](../../sorties/02-music-library/flight.md) (1.1.0) in the middle of the mission.

## Findings

**What worked**
- Probing the speakers and the network before fixing a design (all flights).
- Releasing after each flight. Real use found things that planning had missed: a Windows client that could not connect, and music that could not be streamed from the PC.
- Behavior tests on real speakers. In Flights 2 and 3 they found seven defects that passing unit tests and an independent review had not.

**What did not**
- A known condition was carried forward as a remark, not a criterion. Flight 2 recorded that the PC loses its network for a moment every few minutes. Flight 3 planned only for longer outages, and most of its late defects came from the short ones.
- Rules written only in prose were broken, such as "every call takes its number on entry" (Flight 2). The one enforced by the fake speakers, commands only under the control lock, held.
- The second-device check slipped through every flight, because it depended on a person and had no fallback.

**Structure**
- The small modules (`_activity`, `_line`, `_reach`, `_store`, `_speech`, `_health`) are clean.
- `controller.py` (2725 lines) and `playlists.py` (2859) now share one job, putting music back. Flight 2 asked for one interface per kind of music; Flight 3 made the state saveable but did not unify it. This is the main debt.
- The unit suite went from 10 s to 60 s in two flights.

## Methodology Feedback
All observed with plugin 2.0.0 and restated from the flight debriefs.

| Finding | Cost | Skill and phase | Flights | Destination |
|---|---|---|---|---|
| No place for a short check on the real system between implementation and review | Defects found last, each with a new fix, review and rebuild | `agentic-workflow`, 2b to 2d | 2 (02, 03) | methodology observation |
| The authoring guide lets weak or impossible expected results through: no named winner, a threshold the system cannot observe, a step that destroys evidence | A pass that hid a defect; specs changed during runs | `behavior-test`, authoring | 3 (01, 02, 03) | methodology observation |
| Planning does not verify outside parties: which clients connect, and whether a second device is really available | A failure after landing; a criterion never closed | `flight`, Phases 3 to 5 | 2 (01, 02) | methodology observation |
| Leg sizing advice (1 to 4 large legs) does not fit concurrency and state machines | Two re-plans in 02; 18 design findings on one leg in 03 | `flight`, leg breakdown | 2 (02, 03) | methodology observation |
| Nothing says which checkpoints to repeat after a fix | Ad hoc choice, no rework | `behavior-test` | 1 (03) | local lesson |

## Action Items
- [ ] Connect a client on another device, which closes the first criterion (operator).
- [ ] Before adding recovery cases: one recovery module, used by `controller.py` and `playlists.py`.
- [ ] Try a network drop on speakers during a stream, a clip and a native queue.
- [ ] Correct the restart wording: squawk [0021](../../squawks/0021-docs-say-playlists-stop-on-restart.md). [Sortie 03](../../sorties/03-voice-library/flight.md) edits the same texts.
- [ ] Sortie 03 was planned before Flight 3 merged: re-check its prerequisites, consider splitting its implementation leg, and hear the voices on a speaker before the review.
- [ ] Open squawks: 0008, 0009, 0019, 0020.
- [ ] Routine maintenance is due: the last inspection was 2026-06-02.
