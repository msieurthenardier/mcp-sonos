# Flight Debrief: Shared Control

**Date**: 2026-12-24
**Flight**: [Shared Control](flight.md)
**Status**: landed
**Duration**: 2026-12-23 - 2026-12-24
**Legs Completed**: 6 of 6, one criterion deferred
**Plugin version**: 2.0.0

## Outcome
Objective met. Released as 1.2.0; the live service already runs it.

- **Not met**: a client on another computer connects over HTTPS. The operator skipped the check; it moves to Flight 3. It also slipped in Flight 1.
- **Met**: conflicting calls never corrupt grouping or playlist state.
- **Met**: stop, pause and volume take effect during a clip or an announcement, and a stop that did nothing is reported.
- **Met**: no call depends on a request staying open for a long clip or stream.
- Known Issue 1 and squawks 0011, 0012 and 0016 are closed.

## Findings

**What worked**
- Probing the speakers before fixing a design. Two probes changed DD-3 and DD-5 before the code was written.
- The Developer checking each high-risk leg first. It found two legs too large, and both were split.
- An independent reviewer that reproduced its findings and removed fixes to see whether tests noticed. It found two blocking races and several tests that proved nothing.
- Real speakers. They found three defects that 579 or more passing tests and the review had not: a refused join after a regroup, music returning between two announcements, and `play_file` beating later requests.

**What did not**
- "Every call takes its number on entry" was a rule in prose. `play_file`, `resume` and the skips broke it, and the review read past it.
- `shared-control` step 8 passed while the wrong call won every time, because it asked only for a clean result. A race criterion must name the winner.
- No leg said what happens when a speaker cannot be reached for a moment. The PC's network drops for about 0.1 s now and then, so this is a normal condition here.
- Precedence (DD-4) and giving music back (DD-7) depend on each other but were built in separate legs, which cost an interim rule that was later removed.

**Unreachable speakers** (read in the code, not reproduced; the first two are older than this flight)
- A failed start command skips the song (`playlists.py:_worker`).
- A failed speaker lookup ends the playlist (same place).
- A failed read around an announcement can end the music under it (`controller.py:_note_position`, `_give_back`), and one while speech plays can hand back too early (`_wait_until_stopped`).
- A speaker that cannot fetch audio looks like a refused file or a stop from outside.

**Technical debt**
- `controller.py` grew from 1378 to 2469 lines. How to continue each kind of music is spread over `_note_position`, `_put_back`, `reload` and `_queue_to_return`, on untyped data.
- `group` joins directly, without the retry the other joins have (squawk 0017).

**Tests**: 607 passed, none failed or skipped, no flakes seen, 17.4 s. Flight 1: 234 in 10.2 s. The four new threaded files take about 6.3 s, most of the increase. Slowest: `test_precedence.py` 2.7 s. No redundant tests found, from a sample.

## Methodology Observations
- **Leg sizing** (`flight`, leg breakdown; `agentic-workflow`, 2a): the guidance is 1 to 4 large legs. The plan had five, and two were still too large for one pass, found only at the Developer's design check. Cost: two re-plans and six legs. State machines and concurrency needed smaller legs than "one coherent slice" suggests.
- **Hardware checks before review** (`agentic-workflow`, 2b to 2d): the protocol has no place for trying a leg on the real system between implementation and flight review. It was done ad hoc from a copy of the tree. It found two defects early, but the checks are not repeatable artifacts.
- **Behavior test pass that hid a defect** (`behavior-test`, 2.0.0, authoring): the authoring guide does not say that a test of competing actions must name the expected winner. Cost: one fix, one rebuild and a rerun of a step. The Validator noticed only because the Orchestrator asked for the winner as a note.
- **One checkpoint per turn** (`behavior-test`, Phase 4): 11 checkpoints judged strictly in turn means 22 agent turns with live speakers waiting. Judging from files while the Executor went on, and batching steps, lost nothing here.
- **Interactive prerequisites** (`flight`, Pre-Flight Rigor): the second computer was a prerequisite "verified" only by the operator saying they had one. The flight had no fallback for landing without it.

## Action Items
- [ ] Flight 3, first design decision: one definition of "unreachable" (wait and retry) against "refused" and "taken over" (give up), used by the worker and announcements, with a fake that drops reads and commands.
- [ ] Flight 3: one interface per kind of music for "how to continue", in a form that can be saved. Item ids instead of `id()`, sessions keyed by speaker UID, library paths instead of `/m/<id>` URLs, which change at every start.
- [ ] Flight 3: restored music registers with arrival number 0, a stop or pause is saved as state, shutdown does not count as an ending, and speech volume is undone after a restart during an announcement. Save files outside the locks.
- [ ] Flight 3: limits on the speech cache and on playlists, and cleanup of leftover `.wav.part` files.
- [ ] Flight 3: the second-computer check, with an agreed fallback. Extend `shared-control` with radio return, radio pause and a coordinator leaving its group.
- [ ] Find what makes Windows reset the WSL network interface. Until then, treat short drops as normal.
- [ ] `group` joins without a retry: squawk [0017](../../../../squawks/0017-group-join-not-retried.md).
- [ ] A user name in an old artifact: squawk [0018](../../../../squawks/0018-user-name-in-old-leg-file.md).
