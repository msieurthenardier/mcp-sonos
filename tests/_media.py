"""Hand-built audio files for tag, library, and audio host tests."""

from __future__ import annotations

import struct


def syncsafe(n: int) -> bytes:
    return bytes((n >> shift) & 0x7F for shift in (21, 14, 7, 0))


def id3_frame(ident: str, text: str | bytes, *, version: int = 3, encoding: int = 3, flags: int = 0) -> bytes:
    if isinstance(text, str):
        codec = {0: "latin-1", 1: "utf-16", 2: "utf-16-be", 3: "utf-8"}[encoding]
        data = bytes([encoding]) + text.encode(codec)
    else:
        data = text
    if version == 2:
        return ident.encode() + len(data).to_bytes(3, "big") + data
    size = syncsafe(len(data)) if version == 4 else len(data).to_bytes(4, "big")
    return ident.encode() + size + bytes([0, flags]) + data


def id3v2(frames: bytes, *, version: int = 3, flags: int = 0) -> bytes:
    return b"ID3" + bytes([version, 0, flags]) + syncsafe(len(frames)) + frames


def id3v1(title="", artist="", album="", year="", track=0, genre=255) -> bytes:
    def pad(value: str, n: int) -> bytes:
        return value.encode("latin-1")[:n].ljust(n, b"\0")

    comment = b"\0" * 28 + bytes([0, track])
    return b"TAG" + pad(title, 30) + pad(artist, 30) + pad(album, 30) + pad(year, 4) + comment + bytes([genre])


# MPEG-1 layer III, 128 kbit/s, 44.1 kHz, stereo: 417 bytes, 1152 samples.
MP3_HEADER = b"\xff\xfb\x90\x00"
MP3_FRAME = MP3_HEADER + b"\0" * 413


def mp3(frames: int = 40, **tags) -> bytes:
    """A CBR MP3 with an ID3v2.3 tag built from keyword text frames."""
    names = {
        "title": "TIT2", "artist": "TPE1", "album": "TALB", "album_artist": "TPE2",
        "track": "TRCK", "disc": "TPOS", "year": "TYER", "genre": "TCON",
    }
    body = b"".join(id3_frame(names[k], str(v)) for k, v in tags.items())
    return (id3v2(body) if body else b"") + MP3_FRAME * frames


def vorbis_comments(comments: list[str | bytes]) -> bytes:
    out = struct.pack("<I", 6) + b"vendor" + struct.pack("<I", len(comments))
    for c in comments:
        raw = c.encode() if isinstance(c, str) else c
        out += struct.pack("<I", len(raw)) + raw
    return out


def flac_block(kind: int, body: bytes, *, last: bool = False) -> bytes:
    return bytes([kind | (0x80 if last else 0)]) + len(body).to_bytes(3, "big") + body


def flac(comments: list[str], *, rate: int = 44100, samples: int = 441000, extra: bytes = b"") -> bytes:
    packed = (rate << 44) | (1 << 41) | (15 << 36) | samples
    info = b"\x10\x00\x10\x00" + b"\0" * 6 + packed.to_bytes(8, "big") + b"\0" * 16
    return (
        b"fLaC"
        + flac_block(0, info)
        + extra
        + flac_block(4, vorbis_comments(comments), last=True)
        + b"\xff\xf8" + b"\0" * 64
    )


def ogg_page(packet_part: bytes, *, serial: int = 1, flags: int = 0, granule: int = 0, ends: bool = True) -> bytes:
    if not ends:
        assert len(packet_part) % 255 == 0
    lacing = [255] * (len(packet_part) // 255) + ([len(packet_part) % 255] if ends else [])
    return (
        b"OggS\0" + bytes([flags]) + granule.to_bytes(8, "little", signed=True)
        + serial.to_bytes(4, "little") + b"\0" * 8 + bytes([len(lacing)]) + bytes(lacing) + packet_part
    )


def atom(kind: bytes, body: bytes) -> bytes:
    return struct.pack(">I", len(body) + 8) + kind + body


def wav_chunk(kind: bytes, body: bytes) -> bytes:
    return kind + struct.pack("<I", len(body)) + body + b"\0" * (len(body) & 1)


def wav(*chunks: bytes, seconds: float = 2.0, rate: int = 8000) -> bytes:
    fmt = struct.pack("<HHIIHH", 1, 1, rate, rate * 2, 2, 16)
    body = wav_chunk(b"fmt ", fmt) + b"".join(chunks) + wav_chunk(b"data", b"\0" * int(rate * 2 * seconds))
    return b"RIFF" + struct.pack("<I", len(body) + 4) + b"WAVE" + body
