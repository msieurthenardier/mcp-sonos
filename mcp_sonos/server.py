"""FastMCP server exposing Sonos control as MCP tools.

Run as a stand-alone MCP server over Streamable HTTP:

    MCP_TOKEN_FILE=/path/to/token python -m mcp_sonos.server

Or import `mcp` and run programmatically.
"""

from __future__ import annotations

from typing import Annotated, Awaitable, Callable, Literal

from fastmcp import FastMCP
from pydantic import AfterValidator, Field
from starlette.requests import Request
from starlette.responses import PlainTextResponse

from . import __version__
from ._health import start_watchdog
from ._startup import BearerTokenVerifier, StartupError, bind_address, load_token
from ._urls import validate_http_url
from .controller import SonosController
from .playlists import MAX_SONGS_PER_ADD, MAX_VOICE_TEXT_CHARS


mcp = FastMCP(
    name="sonos",
    version=__version__,
    instructions=(
        "Control Sonos speakers locally over WiFi. Speakers are addressed "
        "by their display name (case-insensitive). Transport commands "
        "(play/pause/etc.) act on the group coordinator under the hood — "
        "the response tells you which speakers were affected. Use 'all' "
        "as the target of `say` for a synchronized announcement across "
        "every speaker. The server also has a music library: browse it "
        "with `library_folders`, `library_albums`, and `library_songs`, "
        "then add songs (`file`) or whole albums (`album`) to a playlist, "
        "with spoken segments (`text`) in between."
    ),
)


# `main()` sets it to `controller.health`; without a controller all is well.
health_provider: Callable[[], Awaitable[str | None]] | None = None


# Registered once, at import, so repeated `register_tools` calls never stack
# routes. Custom routes are not behind the token: health only, no data.
@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(request: Request) -> PlainTextResponse:
    reason = await health_provider() if health_provider else None
    return PlainTextResponse(reason or "ok", status_code=503 if reason else 200)


SpeakerName = Annotated[
    str,
    Field(description="Display name of a Sonos speaker, e.g. 'Kitchen'. Case-insensitive."),
]


SpeakerTargets = Annotated[
    list[str],
    Field(
        min_length=1,
        description=(
            "One or more speaker display names (case-insensitive), in the "
            "order you want them treated as targets. By default (see "
            "`detach`) they are detached from any existing groups and "
            "grouped only with each other, and any bystander left behind "
            "(a speaker that was grouped with a target but isn't itself a "
            "target) is stopped and separated so only the targets make "
            "sound. Duplicates are removed. Groups containing no target are "
            "never touched."
        ),
    ),
]


DetachFlag = Annotated[
    bool,
    Field(
        description=(
            "True (default): detach the targets from any existing groups "
            "and play on exactly that set — bystanders left behind are "
            "stopped. False: keep each target's existing group instead; if "
            "the targets span more than one group, those groups are merged "
            "together (pulling in their other, non-target members too) so "
            "everything plays in sync. Nothing is stopped when False."
        )
    ),
]


PageLimit = Annotated[int, Field(ge=1, le=200, description="Most results to return. Default 50.")]


PageOffset = Annotated[int, Field(ge=0, description="Results to skip, for the next page. See `total`.")]


LibraryQuery = Annotated[
    str | None,
    Field(description="Words that must all appear in the song's or album's tags. Ignores case and accents."),
]


LibraryArtist = Annotated[str | None, Field(description="Only this artist (part of the name is enough).")]


LibraryGenre = Annotated[str | None, Field(description="Only this genre (part of the name is enough).")]


PlaylistName = Annotated[
    str,
    Field(description="Unique name for the playlist, e.g. 'morning_mix'."),
]


OptionalSpeakerTargets = Annotated[
    list[str] | None,
    Field(
        min_length=1,
        description=(
            "Optional target set to start playback on immediately after "
            "building the playlist — same contract as playlist_play's "
            "`speakers` (see `detach`): by default the targets are "
            "detached from any existing groups and grouped only with each "
            "other, and any bystander is stopped. Omit (the default) to "
            "only build the playlist; start it later with playlist_play. "
            "An explicit empty list is rejected, like every other "
            "target-set tool."
        ),
    ),
]


def register_tools(mcp: FastMCP, controller: SonosController) -> None:
    """Register every MCP tool as a closure bound to the supplied controller.

    Called from `main()` after constructing the controller so module import
    has no side effects (no TCP bind, no SSDP discovery thread).
    """

    # ---- queries ------------------------------------------------------------

    @mcp.tool
    def list_speakers() -> list[dict]:
        """List every visible Sonos speaker with its IP, group, volume, and mute state.

        Raises an explanatory error (naming what was tried and what env
        vars to set) if no speakers can be found on the LAN. A speaker that
        goes unreachable mid-list (dropped off LAN, transient network error)
        does not fail the whole call — its entry comes back degraded, with
        only `name`, `ip`, and an `error` string instead of the full fields.
        """
        return controller.list_speakers()

    @mcp.tool
    def list_groups() -> list[dict]:
        """List current group topology: each coordinator with its members."""
        return controller.list_groups()

    @mcp.tool
    def refresh_speakers() -> list[dict]:
        """Force a fresh discovery, bypassing all caches (use if speakers were added/renamed)."""
        return controller.refresh()

    @mcp.tool
    def now_playing(speaker: SpeakerName) -> dict:
        """Current track, state, and group info for the speaker's group."""
        return controller.now_playing(speaker)

    # ---- transport ----------------------------------------------------------

    @mcp.tool
    def play_url(
        speakers: SpeakerTargets,
        url: Annotated[
            str,
            AfterValidator(validate_http_url),
            Field(description="HTTP(S) URL the target group should play. Must be reachable from the Sonos LAN."),
        ],
        title: Annotated[str | None, Field(description="Optional title shown on the Sonos display.")] = None,
        detach: DetachFlag = True,
    ) -> dict:
        """Play an arbitrary HTTP URL on a target set of speakers, grouped together.

        For a finite clip (an .mp3 file). Returns once the speaker plays, NOT
        when the clip ends: `now_playing` tells that. To play several files in
        a row use a playlist, since a second call cuts the first off. Errors if
        the speaker did not play the clip. `replaced: true` means a newer
        request took the speakers while it was starting. Use `play_stream` for
        live radio. `after_announcement: true` means a `say` took over while it
        was starting; it plays once the speech ends. See `speakers` / `detach` for the
        target-set contract shared by every audio-sending tool.
        """
        return controller.play_url(speakers, url, title=title, detach=detach)

    @mcp.tool
    def play_stream(
        speakers: SpeakerTargets,
        url: Annotated[
            str,
            AfterValidator(validate_http_url),
            Field(description="HTTP(S) URL of a live radio stream (e.g. an Icecast .mp3 stream)."),
        ],
        title: Annotated[str | None, Field(description="Optional station name shown on the Sonos display.")] = None,
        detach: DetachFlag = True,
    ) -> dict:
        """Play a live, never-ending radio stream on a target set — returns immediately.

        `replaced: true` means a newer request took the speakers first;
        `after_announcement: true` that the stream starts once a `say` ends.

        Use this (not `play_url`) for radio streams. Handles the speaker-model
        differences in how live streams must be started, and confirms the
        stream actually began playing before returning. The result includes
        `state` (should be 'PLAYING') and which `scheme` worked. See
        `speakers` / `detach` for the target-set contract shared by every
        audio-sending tool.
        """
        return controller.play_stream(speakers, url, title=title, detach=detach)

    @mcp.tool
    def play_file(
        speakers: SpeakerTargets,
        path: Annotated[str, Field(description=(
            "An mp3/wav/flac/m4a/ogg file in a music folder: a library path "
            "('<folder name>/<path inside it>') or an absolute path on the MCP "
            "host inside a music folder."
        ))],
        title: Annotated[str | None, Field(description="Optional title shown on the Sonos display; defaults to the file's title tag.")] = None,
        detach: DetachFlag = True,
    ) -> dict:
        """Play a local audio file on a target set, served in place by the MCP host's audio server.

        Returns once the speaker plays, like `play_url`; for several songs in
        a row use a playlist.

        See `speakers` / `detach` for the target-set contract shared by
        every audio-sending tool.
        """
        return controller.play_file(speakers, path, title=title, detach=detach)

    @mcp.tool
    def pause(speaker: SpeakerName) -> dict:
        """Pause playback on the speaker's group, and confirm it went quiet.

        Errors if it keeps playing: a source that cannot pause (often a radio
        stream) says to use `stop`. A paused playlist does not advance.
        """
        return controller.pause(speaker)

    @mcp.tool
    def resume(speaker: SpeakerName) -> dict:
        """Resume paused playback, a playlist included; a paused stream is loaded again.

        Errors if the speaker refuses or an announcement is playing. It does
        nothing and returns `replaced: true` if a newer request took over.
        """
        return controller.resume(speaker)

    @mcp.tool
    def stop(speaker: SpeakerName) -> dict:
        """Stop playback on the speaker's group, and confirm it stopped.

        Ends a playlist, a starting stream or an announcement, and keeps a
        queue from coming back after a clip. Errors if the speaker keeps
        playing. `replaced: true` means music requested after this `stop` is
        playing instead.
        """
        return controller.stop(speaker)

    @mcp.tool
    def next_track(speaker: SpeakerName) -> dict:
        """Skip to the next track of the playlist or queue.

        On a running playlist the skip is `signaled`, not confirmed. Errors if
        the speaker refuses or an announcement is playing. It does nothing and
        returns `replaced: true` if a newer request took over.
        """
        return controller.next_track(speaker)

    @mcp.tool
    def previous_track(speaker: SpeakerName) -> dict:
        """Go back to the previous track of the playlist or queue.

        On a running playlist this is `signaled`, not confirmed. Errors if the
        speaker refuses or an announcement is playing. It does nothing and
        returns `replaced: true` if a newer request took over.
        """
        return controller.previous_track(speaker)

    # ---- volume -------------------------------------------------------------

    @mcp.tool
    def set_volume(
        speaker: SpeakerName,
        level: Annotated[int, Field(ge=0, le=100, description="Volume 0-100.")],
    ) -> dict:
        """Set the speaker's volume (per-speaker, not group-wide)."""
        return controller.set_volume(speaker, level)

    @mcp.tool
    def mute(speaker: SpeakerName) -> dict:
        """Mute one speaker."""
        return controller.mute(speaker)

    @mcp.tool
    def unmute(speaker: SpeakerName) -> dict:
        """Unmute one speaker."""
        return controller.unmute(speaker)

    # ---- maintenance --------------------------------------------------------

    @mcp.tool
    def reboot(speaker: SpeakerName) -> dict:
        """Reboot a single speaker via its firmware control port.

        Per-speaker, not group-wide. The speaker drops off the LAN for
        ~30-60s while it restarts; re-run refresh_speakers before driving it
        again. Best-effort: the firmware HTTP endpoint is undocumented and
        behaviour varies by model/firmware.
        """
        return controller.reboot(speaker)

    # ---- grouping -----------------------------------------------------------

    @mcp.tool
    def group(
        coordinator: SpeakerName,
        members: Annotated[list[str], Field(description="Speaker names to join under the coordinator.")],
    ) -> dict:
        """Group speakers under one coordinator. Followers mirror the coordinator's audio.

        An unknown speaker name fails before anything is regrouped."""
        return controller.group(coordinator, members)

    @mcp.tool
    def ungroup(speaker: SpeakerName) -> dict:
        """Detach the speaker from its current group (it becomes coordinator-of-one).

        Errors if the speaker could not be detached."""
        return controller.ungroup(speaker)

    @mcp.tool
    def partymode(coordinator: SpeakerName) -> dict:
        """Group every visible speaker under one coordinator (synchronized playback)."""
        return controller.partymode(coordinator)

    @mcp.tool
    def dissolve_all_groups() -> dict:
        """Ungroup every speaker so each plays independently.

        Tries all of them, then errors naming any that could not be ungrouped."""
        return controller.dissolve_all_groups()

    # ---- TTS ----------------------------------------------------------------

    @mcp.tool
    def say(
        speakers: Annotated[
            list[str],
            Field(
                min_length=1,
                description=(
                    "One or more speaker display names (case-insensitive), or "
                    "the single-item list ['all'] to broadcast in sync across "
                    "every speaker (dissolves all groups, plays, then "
                    "dissolves again — `detach` is ignored for ['all']). "
                    "'all' cannot be combined with other names. For a normal "
                    "target set, see `detach` for the grouping contract "
                    "shared by every audio-sending tool."
                ),
            ),
        ],
        text: Annotated[str, Field(description="What to say. Plain text; synthesized locally by neural TTS.")],
        volume: Annotated[int | None, Field(ge=0, le=100, description="Optional volume for the announcement (applied to every speaker that ends up playing). A speaker whose music comes back returns to its previous volume.")] = None,
        lang: Annotated[str, Field(description="Deprecated. Ignored: the language is the voice's. Use `voice`.")] = "en",
        detach: DetachFlag = True,
        voice: Annotated[str | None, Field(description="A voice id from `list_voices` to speak in. Default: the configured default voice. With a `kokoro:` voice keep the text short: the speech is made before it is announced (up to about 20 s for a long text, more on the first use, which downloads the model), and a `stop` sent in that time does not cancel it.")] = None,
    ) -> dict:
        """Speak text on a target set of speakers, or on ['all'] for a synced whole-house broadcast.

        Afterwards the speakers go back to what they were playing (playlist,
        song, stream or queue, where it was; paused stays paused), unless
        `stop`, `pause` or newer music came first. `volume` applies to the
        speech only where music comes back. Speakers split off their
        group stay silent. Announcements on the same speakers wait in line
        (8 at most; more is an error). Returns when the speech ends, or after
        60 s with `finished: false` while it goes on: do not send it again.
        `interrupted: true` means a `stop`, `pause`, newer music or a
        grouping call cut it off.
        """
        return controller.say(
            speakers, text, volume=volume, lang=lang, detach=detach, voice=voice
        )

    # ---- voices -------------------------------------------------------------

    @mcp.tool
    def list_voices(
        query: Annotated[str | None, Field(description="Words that must all appear in a voice's id, name, gender, language or description; case and accents are ignored. 'male' and 'female' match the gender exactly.")] = None,
        gender: Annotated[Literal["female", "male"] | None, Field(description="Only this gender (for libritts speakers, the dataset's label).")] = None,
        language: Annotated[Literal["en-US", "en-GB"] | None, Field(description="Only American or British English.")] = None,
        engine: Annotated[Literal["kokoro", "piper"] | None, Field(description="Only this speech engine. libritts voices are piper.")] = None,
        favorites_only: Annotated[bool, Field(description="Only the user's favorite voices.")] = False,
        limit: Annotated[int, Field(ge=1, le=200, description="Most results to return. Default 30.")] = 30,
        offset: PageOffset = 0,
    ) -> dict:
        """List and search the voices that can speak, all made on this machine.

        The user's favorites (marked `favorite`) come first, then the default
        (marked `default`), the `kokoro:` voices by quality `grade`, and the
        904 `libritts:` speakers; `total` says how many match. Prefer
        favorites.

        A `libritts` voice's `description` says how the recorded reader
        sounded to listeners (7 have none). Search it with `query`; among
        `libritts` voices, those where all three listeners chose more of your
        words come first. Kokoro voices have no description, so searching by sound finds only
        `libritts` ones. The words are: adult-like, bright, calm, clear, cool,
        cute, dark, elegant, feminine, fluent, friendly, gender-neutral,
        halting, hard, intellectual, intense, kind, light, lively, masculine,
        mature, middle-aged, modest, muffled, nasal, old, powerful, raspy,
        reassuring, refreshing, relaxed, sexy, sharp, sincere, soft, strict,
        sweet, tensed, thick, thin, unique, weak, wild, young.

        To hear a voice, `say` a short line with it as `voice`.
        `default_error` says why the configured default voice cannot be used,
        and `unknown_favorites` lists favorites that match no voice.
        """
        return controller.list_voices(
            query,
            gender,
            language,
            engine,
            favorites_only,
            limit=limit,
            offset=offset,
        )

    # ---- music library ------------------------------------------------------

    @mcp.tool
    def library_folders(
        refresh: Annotated[bool, Field(description="Rescan the folders now, e.g. just after adding files.")] = False,
        limit: PageLimit = 50,
        offset: PageOffset = 0,
    ) -> dict:
        """List the music folders, their song counts, scan state, and unreadable files.

        A folder with no songs carries a `hint` (often a mistyped path).
        `limit` and `offset` page the `unreadable` list, whose full length is
        `unreadable_total`.
        """
        return controller.library_folders(refresh, limit=limit, offset=offset)

    @mcp.tool
    def library_albums(
        query: LibraryQuery = None,
        artist: LibraryArtist = None,
        genre: LibraryGenre = None,
        limit: PageLimit = 50,
        offset: PageOffset = 0,
    ) -> dict:
        """Browse or search albums: album_id, album, artist, year, song count, duration.

        Add a whole album to a playlist with its `album_id`. `scanning: true`
        means the folders are being rescanned, so results may be behind.
        """
        return controller.library_albums(query, artist, genre, limit=limit, offset=offset)

    @mcp.tool
    def library_songs(
        query: LibraryQuery = None,
        album_id: Annotated[str | None, Field(description="Only this album's songs, in playing order.")] = None,
        artist: LibraryArtist = None,
        genre: LibraryGenre = None,
        limit: PageLimit = 50,
        offset: PageOffset = 0,
    ) -> dict:
        """Browse or search songs: path, title, artist, album, disc, track, duration.

        A song's `path` is what `play_file` and playlist `file` items take.
        """
        return controller.library_songs(query, album_id, artist, genre, limit=limit, offset=offset)

    # ---- playlists ----------------------------------------------------------
    #
    # Playlists are saved when MCP_STATE_DIR is set (Compose sets it), else
    # they live as long as the process. A changing call returns once the change
    # is written, or with `saved: false`. Build them up with `playlist_create` /
    # `playlist_add` (or the
    # bulk `playlist_add_many`), then `playlist_play` to start continuous
    # playback in the background. The agent is free to add more items while a
    # playlist is playing: on the worker engine (any playlist containing a
    # voice or library item or MCP-hosted URL) appended items are played if the playlist
    # is still playing; once it has finished, call `playlist_play` again. A
    # track-only playlist already playing on the native Sonos queue does NOT
    # pick up appends.

    @mcp.tool
    def playlist_create(
        name: PlaylistName,
        voice: Annotated[str | None, Field(description="A voice id from `list_voices` for this playlist's spoken segments that name none of their own. Can only be set here.")] = None,
    ) -> dict:
        """Create a new empty playlist. Errors if the name already exists, or if
        there are already 200."""
        return controller.playlists.respond(controller.playlists.create(name, voice))

    @mcp.tool
    def playlist_delete(name: PlaylistName) -> dict:
        """Delete a playlist. Stops any in-progress playback of it first."""
        controller.playlists.delete(name)
        return controller.playlists.respond({"deleted": name})

    @mcp.tool
    def playlist_clear(name: PlaylistName) -> dict:
        """Empty a playlist but keep its name registered."""
        return controller.playlists.respond(controller.playlists.clear(name))

    @mcp.tool
    def playlist_add(
        name: PlaylistName,
        url: Annotated[
            Annotated[str, AfterValidator(validate_http_url)] | None,
            Field(description="HTTP(S) URL of an audio track. Prefer plain HTTP MP3 — see README for stream-format gotchas. Give exactly one of `url`, `text`, `file`, or `album`."),
        ] = None,
        text: Annotated[
            str | None,
            Field(description=(
                "Spoken DJ segment: plain text, synthesized to speech now and "
                f"played in this position (max {MAX_VOICE_TEXT_CHARS} chars; keep "
                "it short). Give exactly one of `url`, `text`, `file`, or "
                "`album`. A playlist with any voice or library item plays on "
                "the worker engine (the service drives it; it is picked up "
                "again after a short restart)."
            )),
        ] = None,
        title: Annotated[str | None, Field(description="Optional display title for the Sonos UI and `now_playing`. Voice items default to 'DJ: <first 40 chars>', songs to their title tag. Not allowed with `album`.")] = None,
        file: Annotated[str | None, Field(description="A song from the music library: the `path` from `library_songs`.")] = None,
        album: Annotated[str | None, Field(description="A whole album: the `album_id` from `library_albums`. Its songs are added in disc and track order.")] = None,
        voice: Annotated[str | None, Field(description="Only with `text`: the voice id (from `list_voices`) for this segment. Default: the playlist's voice, else the configured default.")] = None,
    ) -> dict:
        """Append to a playlist: a track (`url` or `file`), a whole `album`, or a spoken segment (`text`).

        A playlist holds at most 2,000 items and all of them 20,000; the speech
        saved playlists use is limited too. Going over changes nothing.

        A spoken segment keeps the voice it was made with, and is made before
        this returns (a `kokoro:` voice takes seconds, and its first use
        downloads the model, 354 MB). If you stop waiting, the call still
        finishes: check `playlist_get` later rather than sending it again.
        """
        return controller.playlists.respond(
            controller.playlists.add(
                name, url, text=text, title=title, file=file, album=album, voice=voice
            )
        )

    @mcp.tool
    def playlist_add_many(
        name: PlaylistName,
        items: Annotated[
            list[dict],
            Field(
                description=(
                    "List of items. Each dict has exactly one of 'url' (a track), "
                    "'file' (a library song's path), 'album' (an album_id; adds "
                    "all its songs in order), or 'text' (a spoken voice segment, "
                    f"max {MAX_VOICE_TEXT_CHARS} chars, synthesized now); 'title' "
                    "is optional and not allowed with 'album'; 'voice' (a voice "
                    "id from list_voices) goes only with 'text' and defaults to "
                    "the playlist's voice, else the configured default. Order is "
                    "preserved, so one call can build voice, album, voice, song. "
                    f"One call adds at most {MAX_SONGS_PER_ADD} songs, and nothing "
                    "is added if any item is invalid. Voice and library items "
                    "make the playlist use the worker engine. Use this instead "
                    "of repeated playlist_add calls to keep tool round-trips down."
                )
            ),
        ],
    ) -> dict:
        """Append many items (tracks, albums, and/or voice segments) to a playlist
        in one call. The same limits as `playlist_add` apply.

        All speech is made before this returns. With `kokoro:` voices send
        about 5 spoken segments per call (ten take about 40 s, and the first
        use also downloads the model, 354 MB). If you stop waiting, the call
        still finishes and its items appear all at once at the end: wait, then
        check `playlist_get`, and do not send it again.
        """
        # Scheme validation up front so the MCP response carries a clean
        # per-index error before we even reach the controller. Everything
        # else (exactly-one-of, types, caps) is enforced by
        # PlaylistManager.add_many. Check the raw value before str(): an
        # absent/None url must not become the string "None".
        for i, raw in enumerate(items):
            if isinstance(raw, dict) and isinstance(raw.get("url"), str) and raw["url"].strip():
                try:
                    validate_http_url(raw["url"].strip())
                except ValueError as e:
                    raise ValueError(f"items[{i}]: {e}")
        return controller.playlists.respond(controller.playlists.add_many(name, items))

    @mcp.tool
    def playlist_from_page(
        name: PlaylistName,
        page_url: Annotated[
            str,
            AfterValidator(validate_http_url),
            Field(
                description=(
                    "Web page (e.g. a music blog) to scan for direct .mp3 "
                    "links. The page is fetched and parsed on the server; the "
                    "audio URLs are loaded straight into the playlist without "
                    "passing through you."
                )
            ),
        ],
        limit: Annotated[
            int,
            Field(ge=1, le=30, description="Max number of tracks to load. Default 5."),
        ] = 5,
        offset: Annotated[
            int,
            Field(
                ge=0,
                description=(
                    "Skip the first `offset` matching links, then take `limit`. "
                    "Use for paging: offset=0 is the top of the page, offset=5 "
                    "is the next 5, etc. Ignored when shuffle=True. Default 0."
                ),
            ),
        ] = 0,
        shuffle: Annotated[
            bool,
            Field(
                description=(
                    "If true, load a RANDOM selection of `limit` tracks from "
                    "anywhere on the page instead of the first ones. Use for "
                    "'random'/'surprise me' requests. Default false."
                )
            ),
        ] = False,
        speakers: OptionalSpeakerTargets = None,
        detach: DetachFlag = True,
    ) -> dict:
        """Build a playlist from .mp3 links found on a web page (and optionally play it).

        Use this to play a music blog (e.g. Said the Gramophone) when you only
        have the page URL, not the individual track URLs. Creates the playlist
        (or replaces its contents in one step if the name exists; on failure the
        old contents stay). By default takes the first `limit`
        tracks; use `offset` to page deeper or `shuffle=true` for a random
        selection. **Pass `speakers` to build AND start playback in this single
        call** — then you are done, no separate playlist_play needed. See
        `speakers` / `detach` for the target-set contract shared by every
        audio-sending tool. Raises an error if the page has no direct audio
        links.
        """
        return controller.playlist_from_page(
            name, page_url, limit, offset=offset, shuffle=shuffle,
            speakers=speakers, detach=detach,
        )

    @mcp.tool
    def playlist_remove(
        name: PlaylistName,
        index: Annotated[int, Field(ge=0, description="0-based index of the item to remove.")],
    ) -> dict:
        """Remove the item at `index` from a playlist."""
        return controller.playlists.respond(controller.playlists.remove(name, index))

    @mcp.tool
    def playlist_get(name: PlaylistName) -> dict:
        """Return the playlist's name, item count, and full item list."""
        return controller.playlists.describe(controller.playlists.get(name))

    @mcp.tool
    def playlist_list() -> list[dict]:
        """List every named playlist with its item count."""
        return controller.playlists.list_all()

    @mcp.tool
    def playlist_play(
        speakers: SpeakerTargets,
        name: PlaylistName,
        shuffle: Annotated[bool, Field(description="Randomize order. Starts with the item at `start_index`, then shuffles the rest.")] = False,
        start_index: Annotated[int, Field(ge=0, description="0-based index of the first item to play.")] = 0,
        detach: DetachFlag = True,
    ) -> dict:
        """Start continuous background playback of a playlist on a target set.

        Forms the target group first — see `speakers` / `detach` for the
        contract shared by every audio-sending tool — then plays items
        back-to-back on the resulting `coordinator` until the playlist ends
        or playback is preempted (by `play_url`, `play_stream`, `stop`, or a
        stop in the Sonos app). `say` only interrupts it. `replaced: true` means a newer request took the
        speakers first. Returns immediately
        with session info; control tools (`playlist_next`, `previous`,
        `stop`, `status`) accept any member of the resulting group, not
        just `coordinator`.
        """
        return controller.playlist_play(
            speakers, name, shuffle=shuffle, start_index=start_index, detach=detach
        )

    @mcp.tool
    def playlist_next(speaker: SpeakerName) -> dict:
        """Skip to the next item in the currently-playing playlist.

        `speaker` can be any member of the group `playlist_play` formed,
        not just its `coordinator` — the session is found either way.

        With a running playlist the skip is signaled, not confirmed. With
        none, it acts on the speaker's queue and errors if the speaker refuses.
        It does nothing and
        returns `replaced: true` if a newer request took over.
        """
        return controller.playlists.next_track(speaker)

    @mcp.tool
    def playlist_previous(speaker: SpeakerName) -> dict:
        """Go back to the previous item in the currently-playing playlist.

        `speaker` can be any member of the group `playlist_play` formed,
        not just its `coordinator` — the session is found either way.

        With a running playlist the skip is signaled, not confirmed. With
        none, it acts on the speaker's queue and errors if the speaker refuses.
        It does nothing and
        returns `replaced: true` if a newer request took over.
        """
        return controller.playlists.previous_track(speaker)

    @mcp.tool
    def playlist_stop(speaker: SpeakerName) -> dict:
        """Stop the currently-playing playlist and halt playback.

        `speaker` can be any member of the group `playlist_play` formed,
        not just its `coordinator` — the session is found either way.
        """
        return controller.playlists.stop(speaker)

    @mcp.tool
    def playlist_status(speaker: SpeakerName) -> dict:
        """Return the status of the currently-playing playlist.

        `speaker` can be any member of the group `playlist_play` formed,
        not just its `coordinator` — the session is found either way.

        While `running` is false, `engine` means nothing: it is only a default.
        """
        return controller.playlists.status(speaker)


def main() -> None:
    global health_provider
    # Settings are checked before the controller exists, so a bad one stops
    # startup before any port opens.
    try:
        token = load_token()
        host, port = bind_address()
    except StartupError as e:
        raise SystemExit(f"mcp-sonos: {e}") from None
    # One controller per process. Audio HTTP server starts on instantiation.
    try:
        controller = SonosController()
    except StartupError as e:
        raise SystemExit(f"mcp-sonos: {e}") from None
    register_tools(mcp, controller)
    controller.library.start()  # first index scan, in the background
    controller.clean_speech_at_startup()  # before anything synthesizes
    controller.playlists.restore_speech()
    controller.resume_playback()
    health_provider = controller.health
    start_watchdog(host, port)
    mcp.auth = BearerTokenVerifier(token)
    # Stateless: no tool uses MCP session state, and clients survive restarts.
    mcp.run(transport="http", host=host, port=port, stateless_http=True)


if __name__ == "__main__":
    main()
