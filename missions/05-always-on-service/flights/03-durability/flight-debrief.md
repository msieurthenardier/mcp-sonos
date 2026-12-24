# Flight Debrief: Durability

**Date**: 2026-12-24
**Flight**: [Durability](flight.md)
**Status**: landed
**Duration**: 2026-12-23 - 2026-12-24
**Legs Completed**: 5 of 5
**Plugin version**: 2.0.0

## Outcome
Objective met. Version 1.3.0.

- **Met**: saved playlists survive a restart, and a playing one resumes at its place.
- **Met**: the service comes back unattended after a crash or a hang. A restart of the container engine or the PC was not tested (operator's choice).
- **Met**: generated speech is bounded.
- **Still open for the mission**: a client on a second computer. The operator will try it in normal use.
- Squawks 0017 and 0018 are closed.

## Findings

**What worked**
- The design check before each high-risk leg.
- A cheap trial run before the formal behavior tests.
- The assertion in every fake-speaker test that commands are sent under the control lock.
- An independent reviewer: three rounds, each with real defects in recovery.

**What did not**
- "A drop" was specified as an outage. Failures of under a second and stalls of 10 s, already noted in the Flight 2 debrief, had no criterion. They caused a replayed song, a false error and a late next song, all found on speakers.
- DD-4 classified only what the speaker reports. It needed two more inputs: what was last sent, and what the caller has asked since. The missing cases were a lost answer, a first song never sent, and `resume` followed by `pause` in one outage.
- One "unreachable" class did not separate "never connected" (safe to send again) from "may have arrived".
- Separate reads were treated as one snapshot. The order of reading the track and the transport state matters.
- New code first met real speakers in leg 5. Leg 3 was too large (18 design-check findings), and leg 4 was built on it before code review.
- The network cut was not a proven apparatus: Docker's port relay buffered the song, so checkpoint 9 was rewritten during the run and checkpoint 8 proves little.

**Not verified on speakers**
- Recovery of a queue, a stream or a clip from a network drop. The plan never asked for it, and it is the most defect-prone path. It has unit tests only.
- After the last change (the connect retry, which touches every request) 13 of 29 checkpoints were repeated. The others passed on the build before it.

**Technical debt**
- `playlists.py` grew from 1436 to 2859 lines. It now recovers music that is not a playlist and restores speech volumes.
- Pending work is spread over functions with attributes (`activity.step`), activity flags and session fields. All review rounds found defects there.
- `_coordination.py` wraps a second SoCo internal (`Service.send_command`). Check it on every SoCo upgrade.

**Tests**: 902 passed, none failed or skipped, no flakes seen, 59.6 s. Flight 2: 607 in 17.4 s. The growth is mainly `test_drops.py` (128) and `test_resume.py` (76). The time is spread out; likely causes are real threads, workers in a 0.5 s sleep at teardown, and real `fsync`. No redundant tests found.

## Methodology Observations
- **Hardware before review** (`agentic-workflow`, 2b to 2d; plugin 2.0.0): there is still no place for a short check on the real system between legs, as noted in Flight 2. Cost here: four defects found in the last leg, with repeated fixes, reviews and rebuilds.
- **Repeats after a fix** (`behavior-test`, `agentic-workflow`): nothing says which checkpoints to repeat when code changes after a pass. The choice was made ad hoc.
- **Thresholds** (`behavior-test`, authoring): row 3 of `restart-recovery` asked for something the service cannot observe (what the speaker played from its buffer). The guide does not ask whether a threshold can be met with the information the system has.
- **Apparatus audit** (`flight`, Phase 4): it asks whether the apparatus can act and observe, not whether its action has the expected effect. Trying the network cut once would have shown the buffering.

## Action Items
- [ ] Before adding recovery cases: a recovery module of its own, with pending work as an explicit type (wanted state, command, sent or confirmed).
- [ ] Try a network drop on speakers during a stream, a clip and a native queue.
- [ ] Fake speaker with a delay per call and state changes between reads.
- [ ] Shorten the suite: interruptible worker waits, and stubbed `fsync` where durability is not under test.
- [ ] Find what makes the PC lose its network for a moment every few minutes.
- [ ] `playlist_stop` can answer `running: true`: squawk [0019](../../../../squawks/0019-stop-reports-running.md).
- [ ] Overlapping test runs share a port: squawk [0020](../../../../squawks/0020-overlapping-test-runs-share-a-port.md).
