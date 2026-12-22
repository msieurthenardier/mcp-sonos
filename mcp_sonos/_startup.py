"""Startup configuration for the HTTP server: access token and bind address.

A cycle-free leaf module, like `_urls.py`. Everything here runs before
`SonosController` is built, so a bad setting stops startup before any port
opens. Error messages never contain token content.
"""

from __future__ import annotations

import hmac
import os
from pathlib import Path

from fastmcp.server.auth import AccessToken, TokenVerifier


TOKEN_FILE_VAR = "MCP_TOKEN_FILE"
MIN_TOKEN_CHARS = 32
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 9100  # outside the audio host's 8000-8999 range


class StartupError(RuntimeError):
    """A setting that must stop the server from starting."""


def load_token() -> str:
    """Read the bearer token from the file named by `MCP_TOKEN_FILE`."""
    path = os.environ.get(TOKEN_FILE_VAR, "").strip()
    if not path:
        raise StartupError(
            f"{TOKEN_FILE_VAR} is not set. Set it to a file holding a token of "
            f"at least {MIN_TOKEN_CHARS} characters "
            f"(for example from `openssl rand -hex 32`)."
        )
    try:
        raw = Path(path).read_bytes()
    except OSError as e:
        raise StartupError(
            f"{TOKEN_FILE_VAR}={path} cannot be read: {e.strerror}"
        ) from None
    raw = raw.strip()
    # Printable ASCII without spaces: anything else can never match a header.
    if not all(0x21 <= b <= 0x7E for b in raw):
        raise StartupError(
            f"{TOKEN_FILE_VAR}={path} holds whitespace, control, or non-ASCII "
            f"characters."
        )
    if len(raw) < MIN_TOKEN_CHARS:
        raise StartupError(
            f"{TOKEN_FILE_VAR}={path} holds fewer than {MIN_TOKEN_CHARS} characters."
        )
    return raw.decode("ascii")


def bind_address() -> tuple[str, int]:
    """Return `(MCP_HOST, MCP_PORT)`, defaulting to loopback on 9100."""
    host = os.environ.get("MCP_HOST", "").strip() or DEFAULT_HOST
    raw = os.environ.get("MCP_PORT", "").strip()
    if not raw:
        return host, DEFAULT_PORT
    if not (raw.isdecimal() and 1 <= int(raw) <= 65535):
        raise StartupError(f"MCP_PORT={raw!r} is not a port number (1-65535).")
    return host, int(raw)


class BearerTokenVerifier(TokenVerifier):
    """Accepts exactly one shared bearer token, compared in constant time."""

    def __init__(self, token: str):
        super().__init__()
        self._token = token.encode("utf-8")

    async def verify_token(self, token: str) -> AccessToken | None:
        if not hmac.compare_digest(token.encode("utf-8"), self._token):
            return None
        return AccessToken(token=token, client_id="mcp-sonos", scopes=[])
