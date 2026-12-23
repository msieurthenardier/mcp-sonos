# Leg: hat-and-alignment

**Status**: in-flight
**Flight**: [Music Library](../flight.md)

## Objective
Move the live service to 1.1.0 with the operator's music folder, prove it on a real speaker,
and settle anything that feels wrong in use.

## Context
Interactive: the Flight Director runs it with the operator. The live service is in use, and
rebuilding it erases playlists and stops worker playback, so the operator approves the moment.

## Acceptance Criteria
- [ ] The live playlists are saved first and rebuilt afterwards, with DJ items from their text. Songs that pointed at the separate music server become library songs
- [ ] The live stack is healthy at 1.1.0 with `MEDIA_DIR` set, still finds five speakers, and certificate, token, and voices are unchanged
- [ ] `/mission-control:behavior-test music-library-playback` passes
- [ ] Generated samples (Opus in OGG, FLAC and WAV at 96 kHz) are tried on one speaker, and the README states the result
- [ ] The operator builds and plays an album with DJ segments from their own client, and accepts the result

## Rollback
Keep the current image under a second tag before rebuilding. To return: retag it, remove
`MEDIA_DIR` from `.env`, and recreate from `main`.
