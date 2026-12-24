# Squawk 0023: tracked files contain the operator's real LAN addresses

**Status**: completed
**Type**: servicing
**Severity**: routine
**Reported**: 2026-12-24
**Completed**: 2026-12-24

## Report
This repo is public, and its style is to use `192.168.1.x` example addresses. Eighteen
tracked files still name the operator's real subnet, host and speaker addresses. The
range is private, so the risk is low, but it describes a home network.

Mission 01's cleanup (Flight 02, leg 03) kept them in `missions/` on purpose, as evidence.
The operator now wants them gone there too. Git history still holds the old text.

## Evidence
- A search of the tracked files for the real subnet: `discovery_smoke.py` (docstring),
  `tests/test_discovery.py`, `tests/behavior/`, `missions/`, `sorties/`, and squawk 0004.
- `tests/behavior/zero-config-discovery.md` uses the addresses as test inputs, so it must
  say that a run replaces the examples with real ones.
- Mission 01's cleanup records show old and new addresses side by side; a plain
  replacement would make them say nothing.

## Corrective Action
Replaced the real subnet with `192.168.1.x`, keeping each last octet.

- In the Mission 01 Flight 02 records, the old side of each old/new pair and the quoted
  search patterns now read `<real subnet>`. Where they say `missions/` keeps the real
  addresses, a short note says this squawk later replaced them.
- `tests/behavior/zero-config-discovery.md` now says in its preconditions that the
  addresses are examples, and that a committed run log must not record real ones.
- `tests/test_discovery.py`: fixture and expected values changed together.

Files touched (18):

- `discovery_smoke.py`
- `missions/01-baseline-maintenance/flights/01-correctness-and-capability/flight-log.md`
- `missions/01-baseline-maintenance/flights/02-documentation-cleanup/flight-log.md`
- `missions/01-baseline-maintenance/flights/02-documentation-cleanup/flight.md`
- `missions/01-baseline-maintenance/flights/02-documentation-cleanup/legs/03-anonymize-lan-ips.md`
- `missions/02-resilient-queue-playback/flights/01-native-queue-playback/flight-log.md`
- `missions/04-discovery-and-targeting/flights/01-zero-config-discovery/flight-log.md`
- `missions/04-discovery-and-targeting/flights/01-zero-config-discovery/flight.md`
- `missions/04-discovery-and-targeting/flights/01-zero-config-discovery/legs/01-discovery-pipeline.md`
- `missions/04-discovery-and-targeting/mission.md`
- `missions/05-always-on-service/flights/01-walking-skeleton/flight.md`
- `missions/05-always-on-service/flights/01-walking-skeleton/legs/01-https-service-container.md`
- `sorties/01-dj-voice-segments/legs/02-hardware-dj-run.md`
- `squawks/0004-list-speakers-fails-wholesale.md`
- `tests/behavior/target-set-playback/runs/2026-09-29-03-54-28.md`
- `tests/behavior/zero-config-discovery.md`
- `tests/behavior/zero-config-discovery/runs/2026-09-29-02-27-28.md`
- `tests/test_discovery.py`

## Verification
- Searched tracked file contents (binary files included), tracked file names and this
  file for the real first three octets, with any mix of dot, underscore, hyphen,
  backslash or no separator: no hits. The first search allowed only dots and
  backslashes, and missed an evidence file name in a run log that used underscores.
  That is now fixed.
- Read through the word diff: only address replacements and the added notes.
- `timeout 600 .venv/bin/python -m pytest -q`: 902 passed, 1 warning (a `piper` deprecation).
- No speakers, smoke scripts or Docker were used. Git history still holds the old text.

## Sign-Off
Independent Reviewer: `[HANDOFF:confirmed]` on 2026-12-24, after one fix cycle (a missed
evidence file name and an outdated statement).
Commit: branch `squawk/0023-real-lan-addresses` (see its PR).
