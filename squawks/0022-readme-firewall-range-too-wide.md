# Squawk 0022: README opens a wider firewall range than the service needs

**Status**: completed
**Type**: servicing
**Severity**: routine
**Reported**: 2026-12-24
**Completed**: 2026-12-24

## Report
The README's WSL2 firewall command opens TCP 8000-8999 to the LAN. The Compose service
needs only 8443 (HTTPS) and 8765 (audio). The rest of the range exposes any other
program that listens on all interfaces there, such as a dev server.

Wanted in the docs:
- Normal use: `-LocalPort 8443,8765`.
- Development: also 8766, for the test stack and for smoke scripts or a server run from
  source, which must then be pinned with `AUDIO_PORT=8766` (one at a time). Also 8444,
  only to call the test stack from another device.
- How to narrow an existing rule:
  `Set-NetFirewallRule -DisplayName 'WSL-Sonos-Audio' -LocalPort 8443,8765`.

Documentation and comments only. The accepted `AUDIO_PORT` range (`PORT_RANGE`) stays.

## Evidence
- `README.md`, "WSL2 specifics": `-LocalPort 8000-8999 -RemoteAddress 192.168.1.0/24`.
- `README.md`, "Running a test stack": "8444 and 8766 are inside the 8000-8999 firewall rule".
- `README.md`, "Network requirements", item 2: "from source, default 8000-8999".
- `CLAUDE.md`: the smoke test commands do not pin `AUDIO_PORT`; the `audio_host.py` paragraph and "Operating constraints" say that the rule covers 8000-8999.
- `mcp_sonos/audio_host.py`, module docstring: "Windows Firewall rule (TCP 8000-8999) actually covers it".
- With the narrow rule, an unpinned run from source can pick a blocked port, and playback then fails with no request reaching the audio host.

## Corrective Action
The docs now open 8443 and 8765, say how to narrow an existing rule, and pin
8766 for development.

- `README.md`: "WSL2 specifics"; "Running from source" (`export AUDIO_PORT=8766`);
  "Running a test stack"; `AUDIO_PORT` table row; "Network requirements" item 2.
- `CLAUDE.md`: run-from-source and smoke test commands; `audio_host.py`
  paragraph; "Operating constraints".
- `mcp_sonos/audio_host.py`: module docstring, and the wording of the
  `_validate_port` error (no test pins it). `PORT_RANGE` and the check are
  unchanged.
- `.env.test.example`: comment on the two test ports.

## Verification
- `git grep -n -E '8000[-–]8999'` outside historical records and tests: the
  remaining hits describe the accepted port range or the unpinned choice.
  `poc/audio_server.py` still names the old rule; `poc/` is historical.
- `grep` of `tests/` for the old error wording: no hits.
- `timeout 600 .venv/bin/python -m pytest -q`: 902 passed, 1 warning.
- The PowerShell commands were not run.

## Sign-Off
Independent Reviewer: `[HANDOFF:confirmed]` on 2026-12-24. One non-blocking note accepted: two
over-long lines in `CLAUDE.md`. The PowerShell commands were not run.
Commit: branch `squawk/turnaround-2026-12-24` (see its PR).
