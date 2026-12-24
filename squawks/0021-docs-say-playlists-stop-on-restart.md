# Squawk 0021: docs still say a worker playlist stops when the service restarts

**Status**: open
**Type**: defect
**Severity**: routine
**Reported**: 2026-12-24
**Completed**: —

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
—

## Verification
—

## Sign-Off
—
