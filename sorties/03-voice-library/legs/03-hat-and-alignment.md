# Leg: hat-and-alignment

**Status**: completed
**Flight**: [Voice Library](../flight.md)

## Objective
The voices work and sound right on a real speaker, and the operator has chosen the favorites.

## Context
Interactive, flown before the code review. The Flight Director runs the test stack (`mcp-sonos-test`); the live stack is not updated here. Nothing plays before the operator names a speaker and a volume.

## Acceptance Criteria

**Without sound (Flight Director)**
- [x] The test stack is healthy at 1.4.0, and `list_voices`, `playlist_create` with a voice, and segments with and without a voice answer over HTTPS as specified
- [x] An unknown voice is refused, and the playlist and the model folder are unchanged
- [x] After the process is killed inside the container, playlists come back with their voices, and a deleted speech file is made again under its name

**Listening (operator)**
- [x] The default voice, and several Kokoro voices, American and British, sound right
- [x] Two DJs in one playlist, with music between, are told apart and sound right
- [x] `say` in a chosen voice speaks, and the music comes back
- [x] A long Kokoro segment has natural pauses and is not rushed
- [x] The operator has picked `FAVORITE_VOICES`, or chosen to have none

**After**
- [x] The test stack is stopped, and the speaker is left as it was found

---

## Post-Completion
Completion steps are Flight Control protocol, driven by the execution workflow.
