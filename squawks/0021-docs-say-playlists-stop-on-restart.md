# Squawk 0021: docs still say a worker playlist stops when the service restarts

**Status**: completed
**Type**: defect
**Severity**: routine
**Reported**: 2026-12-24
**Completed**: 2026-12-24

## Report
Since 1.3.0 a worker playlist resumes after a restart. Five places still say that it
stops, two of them read by agents.

## Evidence
- `mcp_sonos/server.py`, `playlist_add`, `text`: "stops if the MCP process exits" (read by agents).
- `README.md`, agent system prompt: "stops if the server restarts". It contradicts the same prompt further up ("picked up again after a server restart").
- `README.md`, Playlists: "Playback stops when the server stops".
- `CLAUDE.md`, "Two-engine architecture" and "Item kinds, voice items, and library items".
- Same pass: a garbled sentence at the end of "Session keying" in `CLAUDE.md`, and the README's architecture tree lacks most modules added since 1.0.0.

## Corrective Action
Said that a worker playlist advances only while the service runs and is picked
up after a restart. Fixed the garbled sentence and the architecture tree.

- `mcp_sonos/server.py`: `playlist_add` `text` description.
- `README.md`: Playlists "Worker thread" bullet; agent prompt item 13;
  architecture tree (added the missing modules).
- `CLAUDE.md`: "Two-engine architecture", "Item kinds", last sentence of
  "Session keying" (worker signals paragraph).
- Same kind of claim, not listed: `mcp_sonos/_urls.py` (`any_mcp_hosted`
  docstring) and `mcp_sonos/playlists.py` (module docstring said "In-memory").

## Verification
- `git grep -n -iE 'process exits|server (stops|restarts)|MCP process|stops if the|In-memory named'`
  outside historical records: the only hits left say "served by this MCP
  process", which is true.
- Compared the tree with the files in `mcp_sonos/`.
- `timeout 600 .venv/bin/python -m pytest -q`: 902 passed, 1 warning (run once
  after both squawks).

## Sign-Off
Independent Reviewer: `[HANDOFF:confirmed]` on 2026-12-24. One non-blocking note accepted: the
`playlist_add` text does not say that resuming needs a state folder (the README does).
Commit: branch `squawk/turnaround-2026-12-24` (see its PR).
