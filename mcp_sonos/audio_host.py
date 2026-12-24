"""Persistent threaded HTTP server hosting audio files for Sonos to fetch.

Two kinds of URL, one response path (ranges, `HEAD`, content types):

- `/<name>`: a file in the cache folder (synthesized speech).
- `/m/<id>.<ext>`: a file registered with `register()`, served from
  where it is. The id is an HMAC of the file's path, so the URL is the same
  after a restart and cannot be guessed without the secret. It must still resolve inside a music folder at each request.

Nothing else is reachable and nothing is listed. The registry lock is shared
by tool threads and request threads.

Lifecycle is owned by SonosController: started once on first use,
stopped at process exit. Pinned to a port in PORT_RANGE so the
Windows Firewall rule (TCP 8000-8999) actually covers it.
"""

from __future__ import annotations

import contextlib
import hmac
import http.server
import os
import re
import secrets
import socket
import stat
import sys
import threading
import urllib.parse
from pathlib import Path
from typing import Callable

from ._speech import use
from ._urls import is_mcp_hosted


PORT_RANGE = (8000, 8999)

SOCKET_TIMEOUT_SECONDS = 60.0
_CHUNK = 64 * 1024

# Explicit, because the image's Python knows none of FLAC, M4A, or OGG.
CONTENT_TYPES = {
    ".mp3": "audio/mpeg",
    ".wav": "audio/x-wav",
    ".flac": "audio/flac",
    ".m4a": "audio/mp4",
    ".ogg": "audio/ogg",
}


def _validate_port(p: int) -> int:
    if not (PORT_RANGE[0] <= p <= PORT_RANGE[1]):
        raise ValueError(
            f"AUDIO_PORT={p} is outside the {PORT_RANGE[0]}-{PORT_RANGE[1]} "
            f"range. The default Windows Firewall / iptables rule scopes "
            f"inbound traffic to this range; out-of-range ports will be "
            f"silently dropped by the firewall, with speakers transitioning "
            f"then stopping. Set AUDIO_PORT within {PORT_RANGE[0]}-{PORT_RANGE[1]} "
            f"or update the firewall rule."
        )
    return p


def _pick_port(preferred: int | None = None) -> int:
    if preferred is not None:
        return _validate_port(preferred)
    env = os.environ.get("AUDIO_PORT", "").strip()
    if env:
        return _validate_port(int(env))
    lo, hi = PORT_RANGE
    # Walk linearly; pick the first free. Deterministic is nicer for
    # logs than random.
    for p in range(lo, hi + 1):
        with contextlib.closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as s:
            try:
                s.bind(("0.0.0.0", p))
                return p
            except OSError:
                continue
    raise RuntimeError(f"No free port in {PORT_RANGE}")


def _parse_range(header: str | None, size: int) -> tuple[int, int] | None | bool:
    """(first, last) for one satisfiable range, False if unsatisfiable, and
    None to send the whole file (no header, several ranges, or malformed)."""
    m = re.fullmatch(r"\s*bytes\s*=\s*([0-9]{0,19})\s*-\s*([0-9]{0,19})\s*", header or "", re.I)
    if not m or not (m.group(1) or m.group(2)):
        return None
    first, last = m.group(1), m.group(2)
    if not first:  # suffix: the final N bytes
        n = int(last)
        return (max(size - n, 0), size - 1) if n and size else False
    start = int(first)
    if last and int(last) < start:
        return None
    if start >= size:
        return False
    return start, min(int(last), size - 1) if last else size - 1


class _Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def handle_error(self, request, client_address):
        # Speakers drop requests routinely.
        if not isinstance(sys.exc_info()[1], OSError):
            super().handle_error(request, client_address)


class AudioHost:
    """Long-lived HTTP server at http://<host_ip>:<port>/.

    `root` is the cache folder; `contains` says whether a registered file
    still lies inside a music folder (without it nothing can be registered).
    """

    def __init__(
        self,
        root: Path,
        host_ip: str,
        port: int | None = None,
        *,
        contains: Callable[[Path], bool] | None = None,
        timeout: float = SOCKET_TIMEOUT_SECONDS,
        secret: bytes | None = None,
    ):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.host_ip = host_ip
        self.port = _pick_port(port)
        self.timeout = timeout
        self._contains = contains
        self._secret = secret or secrets.token_bytes(32)
        self._lock = threading.Lock()
        self._files: dict[str, Path] = {}  # "<id>.<ext>" -> file
        self._httpd: http.server.HTTPServer | None = None
        self._thread: threading.Thread | None = None

    def register(self, path: str | os.PathLike) -> str:
        """URL for a file inside a music folder; the same one for the same file."""
        source = Path(path).resolve()
        if self._contains is None or not self._contains(source):
            raise ValueError(f"path {source} is outside the music folders")
        digest = hmac.digest(self._secret, os.fsencode(source), "sha256")
        name = digest[:16].hex() + source.suffix.lower()
        with self._lock:
            self._files[name] = source
        return f"http://{self.host_ip}:{self.port}/m/{name}"

    def identify(self, url: str) -> tuple[str, Path] | None:
        """What a URL on this host names: `("song", file)` or `("speech",
        file)`; None for a URL elsewhere. Raises ValueError if it is ours but
        names nothing."""
        if not is_mcp_hosted(url, self.host_ip, self.port):
            return None
        path = urllib.parse.urlparse(url).path
        if path.startswith("/m/"):
            with self._lock:
                source = self._files.get(path[3:])
            if source is not None:
                return "song", source
        else:
            target = self._lookup(path)
            if target and target.parent == self.root and target.suffix == ".wav" and use(target):
                return "speech", target
        raise ValueError(
            f"{url} is on this service's audio host but names no song or speech file; "
            "add a song by `file` or `album`, and speech by `text`"
        )

    def _lookup(self, url_path: str) -> Path | None:
        """The file behind a request path, or None for a 404."""
        if url_path.startswith("/m/"):
            with self._lock:
                source = self._files.get(url_path[3:])
            if source is None or self._contains is None or not self._contains(source):
                return None
            return source
        try:
            target = (self.root / urllib.parse.unquote(url_path).lstrip("/")).resolve()
        except (OSError, RuntimeError, ValueError):
            return None
        return target if target.is_relative_to(self.root) else None

    def start(self) -> None:
        if self._httpd is not None:
            return
        host = self

        class Handler(http.server.BaseHTTPRequestHandler):
            # HTTP/1.0 (the default): speakers send `Connection: close`.
            timeout = host.timeout

            def log_message(self, fmt, *args):  # silence per-request noise
                return

            def do_GET(self):
                self._serve(body=True)

            def do_HEAD(self):
                self._serve(body=False)

            def _serve(self, body: bool) -> None:
                url_path = self.path.split("?", 1)[0].split("#", 1)[0]
                target = host._lookup(url_path)
                if target is not None and not url_path.startswith("/m/"):
                    use(target)  # speech being served is in use
                fd = None
                if target is not None:
                    try:
                        fd = os.open(target, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
                    except (OSError, ValueError):
                        pass
                if fd is None:
                    self.send_error(404)
                    return
                try:
                    info = os.fstat(fd)
                    if not stat.S_ISREG(info.st_mode):
                        self.send_error(404)
                        return
                    with os.fdopen(fd, "rb", closefd=False) as handle:
                        self._send(handle, info.st_size, target.suffix.lower(), body)
                finally:
                    os.close(fd)

            def _send(self, handle, size: int, suffix: str, body: bool) -> None:
                # Range applies to GET only (RFC 9110).
                wanted = _parse_range(self.headers.get("Range"), size) if body else None
                if wanted is False:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if wanted is None:
                    start, length = 0, size
                    self.send_response(200)
                else:
                    start, length = wanted[0], wanted[1] - wanted[0] + 1
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {wanted[0]}-{wanted[1]}/{size}")
                self.send_header("Content-Type", CONTENT_TYPES.get(suffix, "application/octet-stream"))
                self.send_header("Content-Length", str(length))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                if not body:
                    return
                handle.seek(start)
                while length:
                    chunk = handle.read(min(_CHUNK, length))
                    if not chunk:
                        return  # the file shrank; closing signals the short body
                    self.wfile.write(chunk)
                    length -= len(chunk)

            def handle(self):
                try:
                    super().handle()
                except OSError:
                    pass  # disconnects and timeouts are routine

        self._httpd = _Server(("0.0.0.0", self.port), Handler)
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            name=f"audio-host-{self.port}",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        if self._httpd is None:
            return
        self._httpd.shutdown()
        self._httpd.server_close()
        self._httpd = None
        self._thread = None

    def url_for(self, filename: str) -> str:
        safe = urllib.parse.quote(filename)
        return f"http://{self.host_ip}:{self.port}/{safe}"
