# mcp-sonos

MCP server for **local** Sonos control — no Sonos app, no cloud, just
UPnP over your LAN. Built on [SoCo](https://github.com/SoCo/SoCo) and
[FastMCP](https://github.com/jlowin/fastmcp). Offline neural TTS via
[Piper](https://github.com/rhasspy/piper) and
[Kokoro](https://github.com/thewh1teagle/kokoro-onnx) for announcements.

Designed to drop into an agentic system (Claude Code, custom agents,
Home Assistant, anything that speaks MCP) so the agent can play your
own music and speak on your speakers. It can browse your music folders by
artist, album, title, and genre, and play albums with spoken DJ segments in
between.

It runs as an always-on service: a container on a machine on your LAN that
serves MCP over HTTPS, protected by an access token.

## What it does

MCP tools, grouped by area:

| group | tools |
|---|---|
| queries | `list_speakers`, `list_groups`, `refresh_speakers`, `now_playing` |
| transport | `play_url`, `play_stream`, `play_file`, `pause`, `resume`, `stop`, `next_track`, `previous_track` |
| volume | `set_volume`, `mute`, `unmute` |
| maintenance | `reboot` |
| grouping | `group`, `ungroup`, `partymode`, `dissolve_all_groups` |
| TTS | `say` (`speakers=["all"]` for synced broadcast across every speaker) |
| voices | `list_voices` (see [Voices](#voices)) |
| music library | `library_folders`, `library_albums`, `library_songs` (see [Music folders](#music-folders)) |
| playlists | `playlist_create`, `playlist_delete`, `playlist_clear`, `playlist_add`, `playlist_add_many`, `playlist_from_page`, `playlist_remove`, `playlist_get`, `playlist_list`, `playlist_play`, `playlist_next`, `playlist_previous`, `playlist_stop`, `playlist_status` |

`play_stream` is for never-ending live radio (Icecast/Shoutcast): it
returns immediately and handles per-model scheme differences (plain `http`
vs `x-rincon-mp3radio://`), unlike `play_url`, which is for finite clips.
`play_url` and `play_file` return once the speaker plays; `now_playing`
tells when a clip has ended. To play several things in a row, use a
playlist: a second `play_url` cuts the first off. `playlist_from_page` fetches a web page
server-side, extracts its direct `.mp3` links, and loads them into a
playlist (optionally starting playback on a target set via a `speakers`
arg) — so an agent can play a music blog from just the page URL;
`offset`/`shuffle` page through or randomize the selection.

Speakers are addressed by name (case-insensitive). Every audio-sending
tool — `play_url`, `play_file`, `play_stream`, `say`, `playlist_play`,
and `playlist_from_page` (when given `speakers`) — takes
`speakers: list[str]` (one or more names) plus `detach: bool = True`:
by default the named speakers are detached from whatever they were
grouped with, grouped only with each other, and any bystander left
behind (grouped with a target but not itself one) is stopped. Pass
`detach=false` to keep each target's existing group instead (merged
together if the targets span more than one group). Responses include
`targets`, `coordinator`, `group_members`, `stopped`, and `detached` so
the agent always sees exactly what got affected. Control tools
(`pause`, `stop`, `set_volume`, `playlist_next`/`previous`/`stop`/
`status`, etc.) remain single-speaker, addressed by `speaker: str`, and
always act on the resolved group coordinator — for the playlist control
tools, "resolved" includes a fallback to the session on that speaker's
current coordinator, so naming any member of the group `playlist_play`
formed works, not just the coordinator it returned.

**The newest request wins.** If a later `stop`, `pause` or music request
takes the speakers while a call is still starting, or cuts off its clip, the
earlier call returns `replaced: true` (`say` returns `interrupted: true`).
`resume` and the skips do nothing and return `replaced: true` then too.
`stop` and `pause` check that the speaker really went quiet and error if it
did not.

**Announcements wait in line and give the music back.** `say` calls that
touch the same speakers play one after another; others play at the same time.
Afterwards a playlist, song, clip, stream or native queue continues where it
was, and what was paused stays paused.

`playlist_play` uses **two engines** depending on URL type: all-external
URLs → native Sonos queue (survives a server restart, speaker advances
independently); any MCP-hosted URL (speech or a library song) → in-process
worker thread. The response includes an `engine` key (`native_queue` or
`worker`) so the agent knows which path is active.

## Install & run

The server speaks MCP over Streamable HTTP. The supported deployment is the
Docker Compose stack in this repo: the server, plus [Caddy](https://caddyserver.com/)
in front of it terminating HTTPS with its own private certificate authority.
There is no stdio transport. The examples use `192.168.1.50` as the LAN
address of the machine running the stack.

| port | what | who connects |
|---|---|---|
| 8443 | HTTPS, MCP endpoint at `/mcp` (every other path is 404) | MCP clients |
| 8765 | plain HTTP audio host (speech and your music) | speakers |

### Prerequisites

- Docker with Compose, on Docker Engine 25 or later (or a Docker Desktop that
  ships it), and `openssl`.
- A machine on the same LAN as the speakers, with a **fixed IP address**
  (reserve it in your router). Speakers, clients, and the certificate all
  use it.
- Inbound TCP 8443 and 8765 allowed from your LAN (see
  [Network requirements](#network-requirements)).
- Internet access for the image build and the first voice download (~80 MB).

### 1. Get the code and create the token

```bash
git clone https://github.com/msieurthenardier/mcp-sonos.git
cd mcp-sonos
mkdir -p secrets certs          # before the first start, or Docker creates them as root
(umask 077; openssl rand -hex 32 > secrets/token)
echo 'HOST_IP=192.168.1.50' >> .env
```

The token must be at least 32 characters; the server refuses to start without
one. The service runs as user ID 1000 and must be able to read the owner-only
token file. If your ID differs (`id -u`), add `SERVICE_UID=<your id>` to `.env`.

### 2. Start the stack

```bash
docker compose up -d --build
docker compose ps               # both services should be running, sonos healthy
```

Both containers restart automatically unless you stop them, so the service
comes back after a reboot once Docker itself starts. To update, `git pull` and
run the same `up -d --build` command, then `docker compose restart caddy`, which
is needed to pick up a changed `caddy/Caddyfile`. The image installs exactly the
package versions in `requirements.lock`, so a rebuild does not change them (see
[Updating the lock files](#updating-the-lock-files)).

### 3. Export and trust the root certificate

```bash
docker compose cp caddy:/data/caddy/pki/authorities/local/root.crt certs/root.crt
```

Every client must trust this certificate once. It stays the same across
restarts and rebuilds. `docker compose down -v` deletes it, and every client
then needs the new one.

How to trust it depends on the client. Claude Code and other Node programs
read `NODE_EXTRA_CA_CERTS` (below). A FastMCP client takes
`Client(url, auth=token, verify="root.crt")`. To trust it system-wide:

- Debian/Ubuntu: copy it to `/usr/local/share/ca-certificates/mcp-sonos.crt`, then `sudo update-ca-certificates`
- macOS: `sudo security add-trusted-cert -d -r trustRoot -k /Library/Keychains/System.keychain root.crt`
- Windows: `certutil -addstore -user Root root.crt`

A system-wide root can vouch for any site, so only trust it on devices you
control, and keep the `caddy_data` volume private.

### 4. Connect Claude Code

Claude Code reads `NODE_EXTRA_CA_CERTS` from the environment it **starts
in**, so export it (for example in your shell profile) before launching it.
Export the token too, so it stays out of config files:

```bash
export NODE_EXTRA_CA_CERTS=/path/to/mcp-sonos/certs/root.crt
export SONOS_MCP_TOKEN="$(cat /path/to/mcp-sonos/secrets/token)"
```

Then add the server to `.mcp.json`:

```json
{
  "mcpServers": {
    "sonos": {
      "type": "http",
      "url": "https://192.168.1.50:8443/mcp",
      "headers": { "Authorization": "Bearer ${SONOS_MCP_TOKEN}" }
    }
  }
}
```

Use the `HOST_IP` address in the URL, even on the same machine. The exception
is a client running in Windows on the same PC as a WSL2 stack, where `HOST_IP`
can time out: use `https://localhost:8443/mcp` (`127.0.0.1` fails certificate
verification). Copy `certs/root.crt` from WSL to a Windows folder first. For
programs that use the Windows certificate store, run the `certutil` command from
step 3 there. For Claude Code and other Node programs, set `NODE_EXTRA_CA_CERTS`
in the Windows environment to the copied file.
Windows programs that insist on checking certificate revocation reject this
certificate even when the root is trusted, because the private authority
publishes no revocation information. Relax only the revocation check (curl:
`--ssl-revoke-best-effort`), never certificate verification as a whole.

### Connecting from another device

Copy `certs/root.crt` to the device (it is not secret) and give it the token
over a private channel. Trust the certificate as above, and connect to the
same URL, `https://192.168.1.50:8443/mcp`, sending the header
`Authorization: Bearer <token>`.

### Rotating the token

There is one token, shared by all clients. To revoke it, write a new one,
restart the server, and update every client:

```bash
(umask 077; openssl rand -hex 32 > secrets/token)
docker compose restart sonos
```

### Music folders

The service can read up to 8 folders of music on the host, read-only. List
them in `.env`: `MEDIA_DIR` first, then `MEDIA_DIR_2` to `MEDIA_DIR_8`. For
example, two folders:

```bash
MEDIA_DIR=/srv/music
MEDIA_DIR_2=/mnt/c/Users/you/Music/Live Recordings
```

Then apply it:

```bash
docker compose up -d
```

- **Under WSL2, write Windows folders as `/mnt/c/...`**, not `C:\...`.
- Spaces in a path need no quotes. If a path contains `$` or `#`, put it in
  single quotes.
- The service's user (`SERVICE_UID`) must be able to read the files.
- **Check the spelling.** A mistyped folder is not an error: Docker creates an
  empty folder, and it shows as having no songs.

To check, ask your agent to list the music folders (`library_folders`). Each
folder appears under the last part of its path (`music` and `Live Recordings`
above; a repeated name gets ` (2)`), with its song count. Without
`MEDIA_DIR`, the repo's `./media` folder is used, and it is listed once it
holds a song.

**What is read.** MP3, FLAC, WAV, M4A, and OGG files. Songs are found by their
tags (title, artist, album artist, album, track, disc, year, genre). Songs
without tags still play: the file name gives the title and track number, and
the folder name gives the album. Cover art and playlist files (`.m3u`) are
not used.

**When changes show up.** Folders are scanned when the service starts, again
on browsing when the last scan is over a minute old, and at once with
`library_folders(refresh=true)`. The first scan of a few thousand songs on a
Windows drive takes about half a minute; until it finishes, results are
marked incomplete and albums cannot be added yet.

**Using it.** An agent finds albums with `library_albums` and songs with
`library_songs`, then builds a playlist. One call can mix whole albums
(`album`), single songs (`file`), and spoken DJ segments (`text`):

```json
{
  "name": "tonight",
  "items": [
    {"text": "Here is the first record of the evening."},
    {"album": "<album_id from library_albums>"},
    {"text": "And one more to finish."},
    {"file": "music/Some Artist/Some Song.flac"}
  ]
}
```

That is the input to `playlist_add_many` (after `playlist_create`); then
`playlist_play` starts it. A song's `file` value is the `path` that
`library_songs` returns. `play_file` takes the same paths, or a container
path: `/media/...` for `MEDIA_DIR`, `/media2/...` for `MEDIA_DIR_2`, and so on.

### What changed in 1.4.1

- `libritts` voices have a `description` of how they sound, such as "calm,
  raspy", and `list_voices` searches it (see [Voices](#voices)).

### What changed in 1.4.0

- **The default voice is new**: without `PIPER_VOICE`, speech is now in
  `libritts:3922` instead of `en_US-lessac-medium`, and its model (79 MB) is
  downloaded at first use. For the old voice set
  `PIPER_VOICE=en_US-lessac-medium`.
- Kokoro voices and the 904 `libritts` speakers, found with `list_voices`; a
  playlist, a spoken segment and `say` take a `voice` (see [Voices](#voices)).
  `FAVORITE_VOICES` puts your own first.
- From source, Python 3.10 to 3.13 (not 3.14). Going back to 1.3.0 keeps the
  playlists, but its next write drops their voices.

### What changed in 1.3.0

- Playlists are saved, and one that was playing or paused is resumed after a
  restart ([What survives a restart](#what-survives-a-restart)).
- A speaker that drops off the network no longer loses its music: it is held
  and continues when the speaker is back.
- Synthesized speech has a size limit (`SPEECH_CACHE_MB`), playlists have
  limits, and the service restarts itself if it stops responding.
- Tools that change what plays return once it is saved, or with `saved: false`.

### What changed in 1.2.0

- The newest request wins: a later `stop`, `pause` or music request is no
  longer overridden by a slower, earlier call.
- `say` gives the speakers back to what they were playing, not only a native
  queue. Announcements on the same speakers wait in line (8 at most).
- `say` returns after 60 s at the latest, with `finished: false` if the speech
  is still going.
- `play_url` and `play_file` return once the speaker plays, not when the clip
  ends. A second one cuts the first off: put sequences in a playlist.
- `stop` and `pause` check that the speaker went quiet and error if not;
  `resume` and the skips also error when refused or during an announcement.
- Adding speakers to a playing group, or removing them, keeps the music on.

### What changed in 1.1.0

- New: up to 8 music folders, the three `library_*` tools, and `file` and
  `album` playlist items.
- `MEDIA_DIR` and `/media/...` paths keep working.
- `play_file` plays files where they are; it no longer copies them into the
  audio host's cache.
- A relative `play_file` path is now a library path (`<folder name>/...`).
  It used to be resolved against the server's working directory.
- The audio host serves several speakers at once.
- To update, `git pull`, then `docker compose up -d --build`.

### Running from source

For development. The server is plain HTTP, listens on loopback only
(`http://127.0.0.1:9100/mcp`), and still requires a token. It does not read
`.env`; export variables in your shell.

```bash
uv venv --python 3.12 && source .venv/bin/activate   # 3.10 to 3.13; not 3.14
uv pip sync requirements-dev.lock       # the image's versions, plus test tools
uv pip install --no-deps -e .
mkdir -p secrets && test -e secrets/token || (umask 077; openssl rand -hex 32 > secrets/token)
export AUDIO_PORT=8766                  # a port your firewall allows
MCP_TOKEN_FILE=secrets/token mcp-sonos
```

Do not set `MCP_HOST` to a LAN address without TLS in front: the token would
cross the network in clear text.

### Updating the lock files

`requirements.lock` (what the image installs, with hashes) and
`requirements-dev.lock` (the same versions plus test tools, for the venv) are
generated by [uv](https://docs.astral.sh/uv/). After changing dependencies in
`pyproject.toml`, regenerate both, in this order:

```bash
uv pip compile pyproject.toml requirements-build.in --universal --python-version 3.12 --generate-hashes -o requirements.lock
uv pip compile pyproject.toml requirements-build.in --extra dev --universal --python-version 3.12 --generate-hashes -c requirements.lock -o requirements-dev.lock
```

Existing pins are kept where `pyproject.toml` still allows them. To move one
package, add `--upgrade-package <name>` to the first command; `--upgrade` moves
everything. Then sync the venv, run the tests, and rebuild. A test fails if
`pyproject.toml` asks for something the lock files do not cover. The base images
(`python`, `caddy`) keep floating tags, for security patches.

`requirements-build.in` lists the build backend, which the image needs from the
lock but the package does not depend on.

### Running a test stack

A second stack can run beside the live one, with its own containers, image,
volumes, ports, and certificate authority.

```bash
cp .env.test.example .env.test          # then edit: HOST_IP, a speaker seed
docker compose -p mcp-sonos-test --env-file .env.test up -d --build
docker compose -p mcp-sonos-test --env-file .env.test cp caddy:/data/caddy/pki/authorities/local/root.crt certs/test-root.crt
# MCP endpoint: https://192.168.1.50:8444/mcp, same token as the live stack
docker compose -p mcp-sonos-test --env-file .env.test down
```

- Give `-p mcp-sonos-test` and `--env-file .env.test` on every command. Without
  `-p`, Compose acts on the live stack.
- `.env.test` replaces `.env`. Set `SERVICE_HTTPS_PORT` and
  `SERVICE_AUDIO_PORT`, and `SONOS_IPS`, so that the test stack does not scan
  the subnet. The firewall must let the speakers reach 8766, and needs 8444
  only for another device ([WSL2 specifics](#wsl2-specifics)).
- Clients trust `certs/test-root.crt`, not the live `certs/root.crt`.
- The two stacks do not know about each other. Keep the live one idle on the
  speakers you test with.
- `down` keeps the volumes (certificate, voice, saved playlists, speech);
  `down -v` deletes them.

### Migrating from the `uvx` stdio setup

Versions before 1.0.0 were started by the MCP client over stdio. That is gone:
an unpinned `uvx` entry now fails at startup asking for `MCP_TOKEN_FILE`.

1. Start the stack (steps 1-3 above). Move settings from the old entry's `env`
   block into `.env`: `SONOS_IPS`, `SONOS_SCAN_NETWORKS`, `PIPER_VOICE`, and
   the timeouts keep their names. `AUDIO_MEDIA_ROOT` becomes `MEDIA_DIR` (see
   [Music folders](#music-folders)), and `play_file` paths become `/media/...`. Compose sets `AUDIO_PORT` itself (8765 by default).
2. Replace the `command`/`args` entry with the HTTP entry from step 4. The
   voice model downloads again, onto a Docker volume.
3. Playlists are not carried over (they were never saved).

To stay on stdio instead, pin the last stdio version, v0.6.1:

```json
{
  "mcpServers": {
    "sonos": {
      "command": "uvx",
      "args": [
        "--from", "git+https://github.com/msieurthenardier/mcp-sonos@v0.6.1",
        "mcp-sonos"
      ],
      "env": {}
    }
  }
}
```

### Known limits of the service

- **The newest request wins, within this service.** Nothing tells one client
  that another took the speakers, beyond `replaced: true` or `interrupted:
  true` on a call still in progress.
- **Speakers split off by an announcement or other audio stay silent.** With
  `detach` (the default), bystanders are stopped and groups are not rebuilt.
- **A song stopped in its last 5 s counts as finished**, so the playlist
  moves on. So does one found stopped after a gap of at most 20 s in which it
  would have got that far.
- **A speaker that drops off the network** costs no song if it is back within
  5 minutes (24 hours when paused): the music is held as `recovering` and
  continues from where it was last seen. A speaker plays about 50 s from its
  buffer, so some may be heard again, and someone who pressed stop on the
  speaker meanwhile hears it start once more. After that time the playlist is
  no longer playing; it stays saved.
- **A restart during `say` or `play_url`** can leave speakers regrouped, and
  clips and announcements are not resumed (see below).
- **Speakers and clients cannot be told apart by address**: requests reach the
  containers from Docker's gateway.

## Configuration (env vars)

With Docker Compose, set these in `.env` next to `compose.yaml`; only
`HOST_IP` is required. Compose fixes `MCP_HOST`, `MCP_PORT`, `MCP_TOKEN_FILE`,
`AUDIO_PORT` (from `SERVICE_AUDIO_PORT`), `AUDIO_MEDIA_ROOT`,
`PIPER_DATA_DIR`, `MCP_STATE_DIR` (`/data/state`), and `SPEECH_DIR`
(`/data/speech`) to match its ports and mounts. When running from source, export variables in your shell. See
`.env.example`.

| var | default | when to set it |
|---|---|---|
| `MCP_TOKEN_FILE` | _(required; no default)_ | File holding the access token (at least 32 printable ASCII characters with no spaces; surrounding whitespace is ignored). The server does not start without it. |
| `MCP_HOST` | `127.0.0.1` | Address the MCP endpoint binds. Compose uses `0.0.0.0` on its private network. |
| `MCP_PORT` | `9100` | Port of the MCP endpoint (plain HTTP). Keep it outside 8000-8999. |
| `MEDIA_DIR` | `./media` | Compose only: first music folder on the host, mounted read-only as `/media`. See [Music folders](#music-folders). |
| `MEDIA_DIR_2` ... `MEDIA_DIR_8` | _(unset)_ | Compose only: more music folders, mounted read-only as `/media2` ... `/media8`. |
| `SERVICE_HTTPS_PORT` | `8443` | Compose only: published HTTPS port. Change it for a [test stack](#running-a-test-stack). |
| `SERVICE_AUDIO_PORT` | `8765` | Compose only: published audio-host port, also used as `AUDIO_PORT` inside the container. |
| `SERVICE_UID` | `1000` | Compose only: user ID the service runs as. Must be able to read `secrets/token`. After changing it, rebuild and remove the `voices`, `state`, and `speech` volumes (removing `state` deletes the saved playlists). |
| `EXTRACT_FETCH_TIMEOUT_SECONDS` | `15` | Timeout for fetching a web page in `playlist_from_page`. |
| `SONOS_IPS` | _(empty — zero-config discovery)_ | Comma-separated **seed** IPs, tried in order. The first one that answers is expanded to the whole visible household (not restricted to just the listed IPs) — this is a way *in* on networks where the default bounded scan or SSDP can't reach the speakers, not an exhaustive allow-list. Unlisted household members are no longer hidden. Set it for deterministic startup, or when neither the scan nor SSDP works from this host (isolated guest VLANs, some Docker/VPN setups). Get the IPs from your router or the Sonos app. |
| `SONOS_SCAN_NETWORKS` | _(derived from `HOST_IP`'s network, clamped to /24)_ | Comma-separated CIDRs (each `/16` or narrower) that override the default bounded subnet scan (stage 2 of discovery, used when no seed answers). Set this when the default derivation picks the wrong network, or to point the scan at a different subnet than this host's own. |
| `HOST_IP` | _(required by Compose; auto-detected from source)_ | LAN IP the audio HTTP server should advertise to speakers. Also bounds the default `SONOS_SCAN_NETWORKS` derivation (discovery stage 2). Override when auto-detection picks the wrong interface — common when the host has multiple interfaces (Docker, VPN, WSL2 in NAT mode). Must be an IP **the speakers can reach**. |
| `AUDIO_PORT` | _(first free TCP port in 8000-8999)_ | Pin the audio server to a specific port in 8000-8999. Needed when your firewall rule allows only certain ports, as the [WSL2 rule](#wsl2-specifics) does (use 8766 from source); also gives stable logs. |
| `AUDIO_MEDIA_ROOT` | _(unset — no library, `play_file` disabled)_ | From source: the music folders, one path or several separated by `:` (`;` on Windows). Compose sets it from `MEDIA_DIR*`. The library and `play_file` read only inside these folders: paths are resolved (symlinks followed) before the check, and only `.mp3`/`.wav`/`.flac`/`.m4a`/`.ogg` are accepted. See [Networking / topology limitations](#networking--topology-limitations) for what the audio host exposes. |
| `PLAY_URL_RESUME_TIMEOUT_SECONDS` | `3600` | How long the background watcher waits for a `play_url`/`play_file` clip to end before it gives up returning to the native Sonos queue the clip interrupted. No call waits for this. |
| `PIPER_VOICE` | `libritts:3922` | The default voice: a voice id from `list_voices` (`libritts:<speaker>`, `kokoro:<name>`), or any [Piper voice](https://huggingface.co/rhasspy/piper-voices) name `<lang>-<speaker>-<quality>`, with or without `piper:`. See [Voices](#voices). |
| `FAVORITE_VOICES` | _(unset)_ | Comma-separated voice ids that `list_voices` lists first and marks as favorites. Read at startup. Unknown entries are logged and reported as `unknown_favorites`. |
| `PIPER_DATA_DIR` | `~/.cache/mcp-sonos/voices` | Where voice models (both engines) are cached. Set this if you want the cache to persist somewhere specific (e.g., a shared volume across container restarts). |
| `MCP_STATE_DIR` | _(unset — playlists kept in memory only)_ | Private folder for saved playlists (`playlists.json`), what is playing (`playing.json`) and the key behind song URLs (`secret`). Compose keeps it on the `state` volume. It must not be the speech folder or inside it. |
| `SPEECH_DIR` | `mcp-sonos-audio` in the system temporary folder | Where synthesized speech is kept and served from. Compose keeps it on the `speech` volume. |
| `SPEECH_CACHE_MB` | `500` | Size limit of synthesized speech, about 3 hours. Over it, the least recently used files are deleted, except speech in saved playlists and speech used in the last hour. Saved playlists may use at most this much; adding more is refused. |

### Voices

Speech is made on this machine by two engines. `list_voices` lists and
searches them:

- `kokoro:<name>`: the 28 English [Kokoro](https://huggingface.co/hexgrad/Kokoro-82M)
  voices, American and British, each with its author's quality grade. More
  natural, and slower: about 3 s of speech per second of work on a desktop
  CPU. The first use downloads about 354 MB, and the service then needs up
  to about 1 GB of memory.
- `libritts:<speaker>`: the 904 speakers of Piper's `libritts_r` model, by the
  dataset's speaker id. They share one 79 MB model. `libritts:3922` is the
  default. Each has the dataset's gender label, and all but 7 a description of
  how the reader sounds (see below).

Models are downloaded on first use into `PIPER_DATA_DIR`. The default's,
Kokoro's and `en_US-lessac-medium`'s are pinned to SHA-256 hashes, checked on
download and on the first use of a cached file in each process. A mismatch is
moved aside as `<file>.suspect` and the call fails. Other Piper voices are used
unpinned: a `warning` log gives the hash, so you can add it to
`PINNED_HASHES` in `mcp_sonos/tts.py`. A `PIPER_VOICE` that is not a voice id
or a Piper name fails when something new is spoken; `list_voices` says why
(`default_error`).

**Searching by sound.** A `libritts` voice's `description` holds the words
that at least two of three listeners chose for the recorded reader (from
LibriTTS-P, see [Acknowledgements](#acknowledgements)), so
`list_voices(query="calm raspy")` finds the voices that have both. Matches on
words all three chose come first. The words describe the recordings, not the
synthesized speech itself, and the listeners can disagree with the dataset's
gender label. Kokoro voices have no description.

**Choosing a voice.** `say`, `playlist_create`, and the spoken segments of
`playlist_add` and `playlist_add_many` take `voice`, an id from
`list_voices`. A segment's own voice beats its playlist's, which beats the
default. A segment is saved with the voice it was made in, so changing
`PIPER_VOICE` or restarting does not change it. A playlist's voice is set only
when it is created. An unknown id is refused, and nothing is changed or
downloaded.

### Picking values

- **Discovery**: set nothing but `HOST_IP` to begin with. Zero-config discovery (seeds → learned seeds → bounded scan → SSDP) handles it. The scan only runs cold, or when nothing already known answers; it's deliberately rate-limited rather than full-speed, so it doesn't disrupt other LAN traffic to the speakers.
- **You hit "No speakers found" with the diagnostic error**: it names every seed tried (configured and learned), the network(s) scanned, and the SSDP result. Follow whichever hint it points at — usually `SONOS_IPS` (a known-good seed IP) or `SONOS_SCAN_NETWORKS` (the right subnet) fixes it.
- **Audio server binds but speakers never fetch (`TRANSITIONING → STOPPED` with no HTTP hits)**: `HOST_IP` is wrong, or a firewall is blocking. Set `HOST_IP` to the IP a speaker on the LAN would use to reach this host.
- **Container / VPN / multi-NIC host**: SSDP does not work from the Compose stack. Set `HOST_IP` (bounds both the audio server and the default scan network) and, if that's still not enough, `SONOS_IPS` or `SONOS_SCAN_NETWORKS` explicitly.

## Network requirements

The host running the MCP server must be on the **same LAN/VLAN/SSID**
as the speakers, with (in addition to inbound TCP 8443 from your MCP clients):

1. The bounded subnet scan or SSDP multicast reachable (or speakers listed via `SONOS_IPS` as seeds).
2. **Inbound TCP** from each speaker to the host's audio server. Speakers
   pull audio over HTTP, so the OS firewall, host firewall, and any router
   ACLs between them and the host all need to allow the audio port
   (8765 with Compose; from source, `AUDIO_PORT`, or else the first free port
   in 8000-8999; scope to your LAN CIDR).
   On a native Linux Docker host, published ports bypass `ufw`, so host
   firewall rules may not limit the unauthenticated audio port to your LAN.
3. Speakers reachable on **TCP 1400** outbound from the host (SoCo's UPnP
   control port). Usually not blocked, but VLAN ACLs sometimes do.

### WSL2 specifics

Two extra speedbumps if you're hosting from WSL2:

**1. Networking mode.** Default WSL2 NATs the distro to a `172.x.x.x`
address that speakers can't reach. Enable mirrored mode in
`%USERPROFILE%\.wslconfig`:

```ini
[wsl2]
networkingMode=mirrored
```

Then `wsl --shutdown` from Windows and reopen. WSL now shares the host's
network interfaces and gets a real LAN IP.

**2. Windows Firewall (inbound).** Even with mirrored mode, Windows
blocks inbound connections to services bound in WSL or published by Docker.
Open HTTPS (8443) and the audio port (8765), from an elevated PowerShell:

```powershell
New-NetFirewallRule -DisplayName 'WSL-Sonos-Audio' `
  -Direction Inbound -Action Allow -Protocol TCP `
  -LocalPort 8443,8765 -RemoteAddress 192.168.1.0/24 `
  -Profile Private,Domain,Public
```

Replace `192.168.1.0/24` with your actual LAN CIDR. To remove later:
`Remove-NetFirewallRule -DisplayName 'WSL-Sonos-Audio'`.

To narrow a rule that already opens a wider range:

```powershell
Set-NetFirewallRule -DisplayName 'WSL-Sonos-Audio' -LocalPort 8443,8765
```

For development, list these ports too:

- **8766**: the audio port of a [test stack](#running-a-test-stack), and of
  smoke scripts or a server run from source. Pin those with
  `AUDIO_PORT=8766`, and use one at a time. Unpinned, they take the first free
  port from 8000, which this rule blocks: playback then fails and no request
  reaches the audio host.
- **8444**: only to call the test stack from another device.

## Limitations

Read these before you wire the server into an agent — they save real time.

### Stream format limitations (Sonos-side)

- **No HLS support.** Sonos cannot play `.m3u8` (HTTP Live Streaming) URLs.
  Many radio stations, especially international ones (BBC, etc.), are
  HLS-only. There's no workaround short of transcoding to MP3 on the fly
  via an ffmpeg proxy (not built in — see [Roadmap](#roadmap)).
- **AAC is finicky.** Some AAC streams work; some return "Illegal
  MIME-Type." The pattern usually is: AAC over HTTP with
  `Content-Type: audio/aacp` mostly works; AAC over HTTPS with chunked
  encoding often fails. When in doubt, find the station's MP3 stream.
- **MP3 over plain HTTP is the safe path.** Always prefer
  `http://<host>/<station>.mp3` style URLs. They Just Work.
- **HTTPS streams sometimes work, sometimes don't** depending on the
  speaker's firmware version and the server's cert chain. Plain HTTP is
  more reliable for radio streams.
- **No DRM / no streaming services.** Spotify, Apple Music, YouTube
  Music, etc. require their own auth and DRM. This server has none of
  that — it plays raw audio URLs. (You can still drive Sonos's
  *built-in* music-service integrations via the Sonos app; this MCP
  just doesn't add that capability.)
- **Formats.** Files are sent as they are, with no conversion. Measured on a
  Connect:Amp (ZP120, firmware 86.12, 2026-12-23); other models may differ.
  - Plays: MP3; FLAC at 44.1 kHz/16-bit and 48 kHz/24-bit; WAV at
    44.1 kHz/16-bit; AAC and ALAC in M4A; Ogg Vorbis.
  - Refused: FLAC and WAV at 96 kHz/24-bit; Opus in OGG.
  - A playlist skips a refused song without an error.

### Sonos / SoCo limitations

- **Coordinator-only commands.** `play_uri`, `pause`, `next`, etc. only
  work on a group coordinator. The controller auto-routes; the agent
  doesn't need to track this, but it's why every response includes
  `group_members`.
- **Transient `None` coordinator** can occur for a few seconds after
  rapid group dissolves. The controller treats it as "speaker is its
  own coordinator" — robust, but if you write new tooling that touches
  `speaker.group.coordinator` directly, mimic this guard.
- **Bonded speakers** (subs, surrounds, stereo pairs) show up as one
  visible zone. Bonded units (the second member of a stereo pair, the
  sub) are hidden — that's intentional, you control them via the visible
  zone.
- **Portable speakers (Move, Roam, Roam SL)** vanish from every discovery
  stage when on Bluetooth or asleep on battery. They rejoin on wake.
  Don't cache IPs forever (the controller refreshes every 30 s).
- **Firmware 85.0+ Security Settings panel** added a per-household UPnP
  toggle (defaults on). If a user disables it, this MCP can't reach
  that household. Surface the error verbatim — it's clear enough.
- **Music-service auth in SoCo is broken** (Spotify/Apple/Amazon). This
  is fine for our use case (we play raw URLs), but if you ever try to
  use SoCo's `add_to_queue` with a service URI, expect breakage.

### TTS / `say` limitations

- **`say` interrupts, then gives the speakers back.** A playlist, a song or
  clip, a stream, or a native queue started anywhere continues on the speaker
  that led it: same item, same position (from the start if the source cannot
  seek), play order and shuffle intact. What was paused stays paused and
  `resume` continues it. Nothing comes back after `stop`, `pause` during the
  speech, newer music, a deleted playlist, or if the speaker no longer leads
  its group or someone else has taken it over.
- **`volume` applies to the speech.** Speakers whose music comes back return
  to their previous volume, unless someone changed it meanwhile; speakers with
  no music to give back keep the announcement's volume.
- **Announcements wait in line** when they touch the same speakers, in
  arrival order, 8 at most. `say` waits up to 60 s, including the wait in
  line, then returns `finished: false` while the speech goes on; a failure
  after that is only logged.
- **`say("all")` leaves every speaker ungrouped after the clip.** The
  implementation dissolves all groups, forms party mode, broadcasts the
  clip, then dissolves again — no group reconstruction. If the speakers
  were in custom groups before the announcement, those groups are gone;
  the agent must re-group them explicitly. Each speaker that was leading
  music continues it alone.
- **`pause` depends on the source.** Playlists and files pause and
  resume; a source that cannot (many radio streams) returns an error that
  suggests `stop`. `resume` on a paused stream loads it again. After `stop`
  on a stream, start it again.
- **Grouping changes keep the music where it is.** If the coordinator leaves
  a playing group, the others go on with it (the playlist follows them);
  `dissolve_all_groups`, `partymode` and `say(["all"])` detach followers
  first.
- **A playlist notices a stop made in the Sonos app** only if more than 5 s
  of the song were left; a song stopped in its last 5 s moves on to the next.
  A damaged file that ends early also ends the playlist.
- **The first speech from an engine is slow**: its model loads (a couple of
  seconds), after a download if it is not there yet. Then `libritts` takes
  well under a second for a sentence, Kokoro a few seconds for a paragraph,
  and identical text in the same voice is never made again (a file cache).
  Kokoro makes one piece of speech at a time.
- **Voice model download requires internet** on first use. After that,
  fully offline. Pre-warm with one `say` before going offline.
- **Language ≠ accent ≠ voice.** "Spanish" via an English voice sounds bad.
  The catalog is English only; for another language set `PIPER_VOICE` to a
  Piper voice, e.g. `es_ES-mls_10246-medium`.

### Networking / topology limitations

- **Same LAN / VLAN / SSID required.** Multicast doesn't traverse most
  routers, and "guest network isolation" on consumer routers blocks
  the in-LAN traffic Sonos needs.
- **Cloud / remote hosts cannot work** unless you VPN them onto the
  LAN. There's no proxy that solves "the agent runs on a public VM and
  speakers are at home."
- **Audio server is unauthenticated.** Anyone on the LAN who can reach the
  port and knows a URL can fetch that file. It serves only two things:
  synthesized speech, and songs that are in a saved playlist, or have been
  added to one or played with `play_file` since the server started. Songs are
  served from the music folders under unguessable URLs. With `MCP_STATE_DIR`
  set, a song keeps its URL across restarts; delete the `secret` file there
  and restart to revoke every song URL. Other files in those folders cannot be
  fetched, and nothing can be listed. The Windows
  Firewall rule scopes the port to your subnet, but on a hostile LAN treat
  the audio host as public.
- **Discovery cache is 30 s, with one built-in early refresh.** A speaker
  rename or a new speaker showing up normally takes up to 30 s to reflect
  in `list_speakers`. The one exception: if the agent addresses a speaker
  by name and it's missing from the cached list, the controller forces one
  fresh discovery and retries before giving up — so a speaker that was
  just added, renamed, or rebooted usually resolves immediately on the
  next tool call, without needing an explicit `refresh_speakers`.
- **The subnet scan only runs cold, or when nothing already known
  answers.** Discovery remembers the household it last found (in-process
  "learned seeds") and tries that first; a repeat call in the same process
  normally never scans at all. The scan itself is deliberately
  rate-limited — a full-speed scan briefly disrupts this host's LAN
  connections to the real speakers on some hosts (observed under WSL2
  mirrored networking), so it trades a bit of scan time for not doing
  that. A stale or dead learned seed is harmless: it just falls through
  to the scan, the same as a cold start.
- **`now_playing` for radio streams is incomplete.** Most streams
  expose only the stream URL, not the current song's metadata. ICY
  metadata parsing isn't implemented (SoCo doesn't do it either).

### What survives a restart

- **Playlists**, always (with `MCP_STATE_DIR`).
- **A playlist playing or paused on the worker engine** (any with library songs
  or speech) is under control again after the start. A speaker still playing
  its song is left alone. One that stopped plays on from about where it was, if
  the service was away less than 5 minutes; a paused one waits for `resume` for
  24 hours. A speaker that has moved on to something else is left alone. Until
  its speaker is found, `playlist_status` shows `recovering: true`, and `stop`,
  `pause` and `playlist_delete` already work, by speaker name.
- **Volume** changed by a `say` that was cut off by the restart is put back,
  unless someone has changed it since.
- **Native queues and radio** play on the speaker by themselves and are not
  saved. `resume` on radio paused before a restart may be refused: play it
  again.
- **Not resumed:** `play_url`/`play_file` clips, announcements, and the
  regrouping done for them.
- **Given up on:** a playlist whose current song was removed, and playback the
  service recovered three times without then staying up for a minute, so that
  a crash cannot repeat for ever. Three quick restarts in a row drop it too.

### Playlist limitations

- **Saved in `MCP_STATE_DIR`** (Compose sets it); without it they are kept
  in memory only. All connected clients share them. A changing call returns
  once the change is written; if it cannot be, the change still applies and
  the response carries `saved: false` and `save_error`. A state file that
  cannot be read is renamed aside and the service starts without it.
- **Items** have an `id`. A library song or speech item is saved as what it
  is, not as a URL, so it follows a change of `HOST_IP` or the audio port.
  Missing speech is synthesized again. A song whose file is missing stays in
  the list with `available: false` and is passed over. A URL on the service's
  own audio host is accepted only if it names a known song or speech file.
- **Limits:** 200 playlists, 2,000 items in each, 20,000 in all, and
  `SPEECH_CACHE_MB` of saved speech. An add that would go over is refused and
  changes nothing.
- **Two engines; routing is automatic.** `playlist_play` inspects the
  playlist URLs and picks the engine:
  - **Native Sonos queue** (`engine: "native_queue"`) — all URLs are
    external (not served by this MCP process). Items are bulk-loaded
    into the speaker's hardware queue. The speaker advances tracks
    independently; playback **survives a server restart**.
    `playlist_status`, `playlist_next`, `playlist_previous`, and
    `playlist_stop` drive the live coordinator directly — they work
    even after a restart (operating on whatever the coordinator is
    currently playing).
  - **Worker thread** (`engine: "worker"`) — any URL is MCP-hosted
    (served by this process's audio HTTP server, which includes every
    library song) or the server's
    host/port isn't yet known. An in-process background thread drives
    `play_uri` for each track, so the playlist advances only while the
    server runs. After a restart it is picked up again if state is saved
    ([What survives a restart](#what-survives-a-restart)). **Voice items**
    (`text` instead of `url`, see `playlist_add`) are synthesized at add time
    to an MCP-hosted WAV, so any playlist containing one always uses the
    worker engine. Items
    appended while a worker playlist is still playing are played; once
    the playlist has finished, call `playlist_play` again.
- **The Sonos app shows an empty queue for native-queue items.** Items
  injected via `add_multiple_to_queue` appear in the hardware queue
  but not in the Sonos app's "Queue" view. This is a firmware display
  artefact — playback is unaffected.
- **Per-speaker, not per-coordinator.** A session is keyed by the
  speaker the agent named. The worker re-resolves the group
  coordinator on every track so the playlist follows the speaker
  through grouping changes — but you can't run the same playlist on
  two speakers in different groups simultaneously (workaround: group
  them first, then play once on the coordinator).
- **At most one playlist per speaker.** Calling `playlist_play` on a
  speaker that already has an active session stops the old one and
  starts the new.
- **External commands end a worker session.** For the worker engine,
  `play_url`, `play_stream`, manual Sonos-app interaction, or any other source
  taking over the speaker is detected (different URI playing) and the
  worker exits cleanly. For the native-queue engine, control tools
  act on whatever the coordinator is currently playing — there's no
  worker to evict.
- **Polling-based (worker engine).** The worker polls transport state
  every 500 ms. Track-to-track transitions have ~500 ms of dead air.
  Fine for the agent's use case, suboptimal for gapless playback.

### Operational

- **Health and self-restart.** `/healthz` (inside the container, not through
  Caddy) returns 503 with a reason when the audio host does not answer within
  3 s, or one speaker command has held the control lock for over 10 minutes.
  The server asks itself every 15 s and, after 4 failures in a row, logs its
  threads' stacks and exits, so that Docker restarts it. Unreachable speakers
  and a failing disk do not count. From source nothing restarts it.
- **Single process, single audio host.** Run one instance per household.
  Two would fight over ports, and over the speakers.

## System prompt for your agent

Paste this (or an edited subset) into your agent's system prompt:

````markdown
You have local control of a Sonos sound system via the `sonos` MCP server.
The speakers are on the user's home network; you operate them directly,
no Sonos cloud involved.

## Tools at your disposal

- Discovery: `list_speakers`, `list_groups`, `refresh_speakers`, `now_playing`
- Playback: `play_url(speakers[], url, title?, detach?)`,
  `play_file(speakers[], path, title?, detach?)` (`path` is a song path from
  `library_songs`, or a path on the server inside a music folder),
  `play_stream(speakers[], url, title?, detach?)`
- Transport (single speaker; resolves to that speaker's group coordinator):
  `pause`, `resume`, `stop`, `next_track`, `previous_track`
- Volume: `set_volume(speaker, 0-100)`, `mute`, `unmute`
- Maintenance: `reboot(speaker)` — restarts one speaker (drops off the
  LAN ~30-60s; re-run `refresh_speakers` before driving it again)
- Grouping: `group(coordinator, [members])`, `ungroup`,
  `partymode(coordinator)`, `dissolve_all_groups`
- Voice: `say(speakers[], text, volume?, detach?, voice?)` — `speakers` is either
  a list of one or more speaker names, or the single-item list `["all"]`
  for a synchronized announcement across every speaker (`"all"` cannot be
  combined with other names; `detach` is ignored for it)
- Voices: `list_voices(query?, gender?, language?, engine?, favorites_only?,
  limit?, offset?)` — the voices that can speak: the user's favorites first
  (prefer them), then the default, the `kokoro:` voices by quality, and 904
  `libritts:` speakers. All but 7 of those have a description of how they
  sound, which `query` searches (for example "calm raspy"); `kokoro:` voices
  have none. To let the user hear one, `say` a short line with it as `voice`
- Music library (the user's own music folders):
  `library_folders(refresh?)`, `library_albums(query?, artist?, genre?)`,
  `library_songs(query?, album_id?, artist?, genre?)`; all take `limit`
  (default 50, max 200) and `offset`; albums and songs return `total`, and
  `library_folders` returns `unreadable_total` (its paging covers unreadable
  files only)
- Playlists (saved, named):
  `playlist_create(name, voice?)`,
  `playlist_add(name, url?, text?, title?, file?, album?, voice?)`
  (exactly one of `url`, `text`, `file`, or `album`; `file` is a song `path`,
  `album` an `album_id`, `text` a spoken DJ segment, max 1000 chars),
  `playlist_add_many(name, items[])` (each item
  `{url|text|file|album, title?, voice?}`; no `title` with `album`, `voice`
  only with `text`),
  `playlist_from_page(name, page_url, limit?, offset?, shuffle?,
  speakers?, detach?)` — build a playlist from a web page's `.mp3` links,
  optionally starting playback in the same call (an existing playlist's
  contents are replaced in one step, and kept if it fails),
  `playlist_play(speakers[], name, shuffle?, start_index?, detach?)` →
  returns `engine` (`native_queue` or `worker`), `playlist_next`,
  `playlist_previous`, `playlist_stop`, `playlist_status` (any of these
  four accept any speaker in the group `playlist_play` formed, not just
  its coordinator), plus `playlist_list`/`get`/`remove`/`clear`/`delete`.
  `playlist_create` errors on an existing name: read it with `playlist_get`,
  add to it, or clear or delete it. An item with `available: false` has lost
  its file and is passed over. Playlists have size limits, speech included;
  an add over one is refused with an error naming it. `saved: false` means the change applies now but
  would be lost at a restart; tell the user

## How to use it well

1. Speakers are addressed by display name, case-insensitive. Call
   `list_speakers` if you're unsure what's available.

2. **Target sets and `detach`.** Every audio-sending tool
   (`play_url`, `play_file`, `play_stream`, `say`, `playlist_play`, and
   `playlist_from_page` when given `speakers`) takes `speakers: list[str]`
   — one or more names, in order — plus `detach: bool` (default `true`).
   To play on specific speakers, pass them all in `speakers`. By default
   exactly those speakers play: anything they were grouped with is
   stopped and separated, and other groups are untouched. Pass
   `detach: false` only when you want each target's existing group to
   play too (if the targets span more than one group, those groups merge
   — everything in them plays, together). Every response includes
   `targets`, `coordinator`, `group_members`, `stopped`, and `detached`
   so you can see exactly what got affected — trust it, don't re-query.

3. Transport commands (`pause`, `stop`, etc.) stay single-speaker and
   auto-route to the group coordinator. You never need to track which
   speaker is leading a group; responses include `group_members`.

4. For radio and streams, prefer plain HTTP MP3. Sonos does NOT support
   HLS (`.m3u8`) at all. AAC is hit-or-miss. If a user names a radio
   station, look for its direct MP3 URL (commonly
   `http://<host>/<station>.mp3`). HTTPS sometimes works but plain HTTP
   is safer.

5. For announcements, use `say` — don't synthesize audio yourself.
   `say` handles TTS and hosting; for `speakers=["all"]` it does the full
   group-then-broadcast-then-ungroup dance. It returns when the speech
   ends, or after 60 s with `finished: false` while it goes on.

6. Volume conventions: 0-100. 30-40 is background, 50-60 is actively
   listening, 70+ is loud. Default to ~40 unless the user signals
   otherwise.

7. **"Play X everywhere"**: call `list_speakers`, then pass every speaker
   name in `speakers` on `play_url`/`play_stream` (or use
   `say(["all"], ...)` for an announcement). Don't call `partymode`
   followed by `play_url` — the target-set contract already groups and
   plays in one call.

8. **The newest request wins.** A later `stop`, `pause` or music call beats
   one that is still starting or playing its clip.

   **"Stop everything"**: enumerate groups via `list_groups`, call `stop`
   on each coordinator. `stop` stays per-coordinator; it isn't a
   target-set tool.

9. `play_url` and `play_file` return once the speaker plays, not when the
   clip ends; poll `now_playing` only if you need to know it has ended. For
   a sequence, build a playlist. After a clip, a native queue that was
   playing on the resulting coordinator (which already led its group) is
   resumed in the background; a worker-engine playlist or a stream the clip
   replaced is not.

   **`say` gives the music back by itself.** A playlist, song, clip, stream
   or queue continues where it was, and what was paused stays paused. Do not
   capture and restart it yourself, or reset the volume where music returns. Calls on the same speakers wait in line,
   so send them in order; `finished: false` means the speech is still going,
   so do not send it again. Speakers the announcement split off their group
   stay silent (`stopped`). Nothing comes back after `stop`, `pause` or new
   music.

10. Tool responses already include resulting state. Don't follow up
    with `now_playing` to confirm — read the response.

11. For multi-song playback, use playlists. Build with
    `playlist_create` + `playlist_add_many` (one call with all items
    beats N individual `playlist_add` calls), then `playlist_play`.
    The response includes `engine: "native_queue"` or `engine:
    "worker"` — check this key. With `native_queue` (all-external
    URLs), playback lives on the speaker hardware and survives a server
    restart; `playlist_status`, `playlist_next`,
    `playlist_previous`, and `playlist_stop` work even after a restart
    by driving the live coordinator directly. With `worker`, playback
    runs in-process and is picked up again after a server restart: it carries
    on if the service is back within 5 minutes (24 hours when paused). While
    `playlist_status` shows `recovering: true`, do not start it again. Adding
    items
    to a playlist that is still playing on the **worker engine** works:
    the worker picks up appended items when it reaches the end of what
    it has scheduled. If the playlist has already finished, appended
    items do nothing until you call `playlist_play` again. A
    `native_queue` playlist that is already playing does NOT pick up
    appends (the hardware queue was loaded at start).

12. Playlist control after interruption differs by engine. For the
    **worker engine**: `play_url`, `play_stream`, `stop`, or someone stopping or
    changing what plays in the Sonos app ends the session; use
    `playlist_play(start_index=N)` to start again from a saved index.
    `pause` holds it, `resume` continues it, and `next_track` /
    `previous_track` move it just like `playlist_next` / `playlist_previous`
    (a skip is reported as `signaled`, not confirmed). A song stopped from
    outside in its last 5 s counts as finished, so the playlist moves on. For the **native-queue engine**: there is no worker to
    evict; control tools (`playlist_stop`, `playlist_next`, etc.) drive
    the live coordinator directly. After `say` or `play_url` the queue
    resumes mid-track (best-effort) — you do not need to restart the
    playlist.

13. **DJ segments.** To introduce music yourself, put spoken items in the
    playlist: `playlist_add_many` with `{"url": ...}` and `{"text": ...}`
    items in one call, e.g. song, song, voice, song. Text is synthesized
    when you add it (about a second each), so errors appear at build time.
    Play it unshuffled — `shuffle=true` scatters voice items away from the
    songs they introduce. Keep segments short (a sentence or two; the cap is
    1000 characters), and use `say` instead for long announcements. A
    playlist with voice items runs on the worker engine and, like any worker
    playlist, is picked up again after a short server restart.
    `playlist_previous` follows play order, so from the song after a voice
    item it replays the voice item.

    **Voices.** `voice` on `say`, `playlist_create` or a spoken item takes an
    id from `list_voices`; leave it out for the default. An item's voice beats
    the playlist's, so two DJs can share one playlist. `kokoro:` voices sound
    more natural and are slower: keep `say` texts short, and add about 5
    spoken items per call. The first use of an engine also downloads its
    model. If an add takes longer than you can wait, it still finishes, and
    its items appear all at once: check `playlist_get`, do not send it again.

14. **The user's own music.** Look in the library before asking for a URL.
    Search with `library_albums` or `library_songs`; page with `offset` when
    `total` is larger than what you got. To play albums with DJ segments,
    build everything in one `playlist_add_many` call, for example
    `[{"text": "First up..."}, {"album": "<album_id>"}, {"text": "Next..."},
    {"file": "<song path>"}]`, then `playlist_play` it unshuffled. An album
    expands into its songs in disc and track order. If any item is invalid,
    nothing is added and the error names the item; "still scanning" means wait
    a few seconds and retry. `scanning: true` in a result means it may be
    slightly behind; use `library_folders(refresh=true)` after the user adds
    files. A folder with a `hint` and no songs is probably mistyped in the
    server's settings: tell the user. Speakers may not play every file: a
    Connect:Amp refused 96 kHz FLAC and WAV and Opus in OGG (it played MP3,
    44.1/48 kHz FLAC, 44.1 kHz WAV, M4A, and Ogg Vorbis). A playlist skips a
    refused song without an error.

## What NOT to do

- Don't issue speaker-changing calls on the same speakers in parallel — they
  take turns, so which one ends up playing depends on timing.
- Don't pass HLS (`.m3u8`) URLs — Sonos will reject them.
- Don't pass Spotify/YouTube/Apple Music URLs — this MCP has no
  service auth. Stick to direct audio URLs (MP3/AAC/WAV/FLAC over HTTP) or
  the music library.
- Don't manually generate TTS files and pass URLs to `play_url` —
  use `say`.
- Don't poll `now_playing` to wait for an announcement to finish; `say`
  returns when it has (after 60 s at most).
- Don't make announcements unless the user explicitly asks for one or
  context makes it clearly desired (timer fires, the user said "tell
  everyone dinner's ready"). A speaker playing music is a deliberate
  state — don't interrupt for status updates the user didn't request.
- Don't call `partymode` + `play_url` to play everywhere — pass every
  speaker name in `speakers` instead (see "Play X everywhere" above).

## Error handling

"Speaker '...' cannot be reached" means it is off the network or powered off.
Do not retry in a loop: its music is held (`playlist_status` shows
`recovering: true`, as it does just after the service restarts) and continues by itself when the speaker is back within 5
minutes. A `resume` is carried out then. `stop` still ends the music then, and a `pause` still takes effect,
though both report the error; `next` and `previous` do nothing until it
answers. Tell the user.

Unknown speaker names return an error listing the valid names — surface
that to the user verbatim rather than guessing. `NoSpeakersFound` means
discovery itself failed (no speakers visible at all) — its message names
what was tried; surface its hints (which env var to set) rather than
retrying blindly. `GroupingError` means forming or confirming the target
group failed partway through — its message includes the observed
topology of every speaker involved; read it, then either retry (transient
topology races usually resolve on the next attempt) or report the
specific failure to the user rather than guessing. `resume`, `next_track`,
`previous_track`, `playlist_next` and `playlist_previous` raise when the
speaker refuses (for example, nothing to skip to) or while an announcement is
playing. `stop` and `pause` raise if the speaker keeps playing; if `pause`
says the source did not pause, use `stop`. `replaced: true` or
`interrupted: true` is not an error (`resume` and the skips then did nothing): a newer request or a grouping call took over, so do not
retry, and `ungroup` and
`dissolve_all_groups` name the speakers that failed. Network errors ("No
route to host") usually mean a speaker is sleeping or off-network;
suggest the user power-cycle it or check the Sonos app.
````

## Architecture

```
mcp_sonos/
├── server.py       # FastMCP — tool registration, HTTP transport, /healthz
├── _startup.py     # Access token check, bearer verifier, bind address
├── _health.py      # Health check and the watchdog that ends a stuck process
├── controller.py   # All business logic; MCP-agnostic, unit-testable
├── _activity.py    # What plays on each speaker; the newest request wins
├── _coordination.py # Control and topology locks, coordinator helpers
├── _line.py        # The line announcements wait in
├── _reach.py       # What counts as an unreachable speaker
├── targeting.py    # Pure target-set grouping planner
├── speakers.py     # Discovery (seeds -> learned seeds -> bounded scan -> SSDP) + name resolution
├── audio_host.py   # Threaded HTTP server for speech and registered songs
├── library.py      # Music folders, containment, index, albums, search
├── _tags.py        # Tag and duration reader (standard library only)
├── playlists.py    # Named playlists + two-engine playback (native queue / worker)
├── _store.py       # Saved state (JSON files) and the song URL secret
├── _resume.py      # Saved playback: speech volumes and stand-in speakers
├── _speech.py      # Speech folder size limit and deletion
├── _urls.py        # HTTP(S) URL validation
├── _extract.py     # Audio links from a web page
├── _voices.py      # Voice catalog, ids, the default and favorites
├── libritts_*.json # The libritts speakers and their descriptions
└── tts.py          # Piper and Kokoro, pinned model downloads, speech cache
```

- `Dockerfile`, `compose.yaml`, and `caddy/Caddyfile` at the repo root
  package the server behind HTTPS.
- One `SonosController` per process. Audio HTTP server starts on
  controller init and stays up for the life of the server.
- Playlist routing: `playlist_play` checks whether any URL is
  MCP-hosted (same `host_ip:audio_port` as this server). All-external
  → native Sonos queue (survives restarts). Any local/MCP-hosted URL
  → worker thread (needs this process; resumed after a restart).
- Playlists are saved as JSON by one writer thread (`_store.py`) and loaded
  before the audio port opens. Worker sessions and the volumes changed for
  speech are kept the same way in `playing.json`.
- `say()` runs each announcement on its own thread in a line
  (`_line.py`), then puts the music back. `play_url()` resumes a native queue
  from a background watcher. Seek failure falls back to start-of-track.
- Speech engines and models load on first use and stay loaded.
- TTS output cached by `(text, voice, length_scale)` hash — same
  announcement never re-synthesizes.

## Roadmap

Hardening ideas for when this gets picked back up:

- **Stream proxy / transcoder** (ffmpeg-based) so HLS and finicky AAC
  stations Just Work. New tool: `play_radio(speakers, url, title)`.
- **Sonos Favorites + TuneIn** read-only access, so the agent can say
  "play the radio station I favorited."
- **ICY metadata parsing** so `now_playing` for radio streams returns
  the actual song title.
- ~~**`say` with snapshot/restore**~~ — **Done** (1.2.0).
- **Authenticated audio host** so speech and songs aren't fetchable by
  anyone on the LAN who knows the URL.
- **Multi-household support** — current code assumes one Sonos system
  per process. Multiple households would need scoping.

## Acknowledgements

- [SoCo](https://github.com/SoCo/SoCo) — the unofficial Sonos Python
  library, still going strong against current S2 firmware.
- [FastMCP](https://github.com/jlowin/fastmcp) — Pythonic MCP server.
- [Piper](https://github.com/rhasspy/piper) — fast, local neural TTS.
- [Kokoro](https://huggingface.co/hexgrad/Kokoro-82M) (Apache 2.0), run with
  [kokoro-onnx](https://github.com/thewh1teagle/kokoro-onnx). Voice grades are
  the model author's.
- [LibriSpeech](https://www.openslr.org/12) and
  [LibriTTS-R](https://www.openslr.org/141) (CC BY 4.0): the data behind the
  `libritts` voices and their speaker list.
- [LibriTTS-P](https://github.com/line/LibriTTS-P) by Masaya Kawamura,
  Ryuichi Yamamoto, Yuma Shirahata, Takuya Hasumi and Kentaro Tachibana
  ([paper](https://arxiv.org/abs/2406.07969),
  [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)): the source of the
  `libritts` voice descriptions. Changes made to its speaker annotations:
  "slightly" and "very" dropped; words that fewer than two of the three
  annotators chose dropped; limited to the model's speakers; the rest merged
  and reordered into one description per speaker.
- [svrooij/sonos-api-docs](https://github.com/svrooij/sonos-api-docs)
  — the best raw Sonos UPnP protocol reference.

## License

MIT, except `mcp_sonos/libritts_descriptions.json`, which is adapted from
LibriTTS-P and licensed [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)
(see [Acknowledgements](#acknowledgements)).
