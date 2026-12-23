"""Read tags and duration from MP3, FLAC, WAV, M4A, and OGG files.

A leaf module: standard library only, no imports from the package.

Files are untrusted input. Every declared length is checked against the file
size, text and block sizes are capped, loops are bounded, and pictures and
audio are skipped by seeking (or, inside an OGG comment packet, read past in
pieces). `read_tags` never raises for file content: a damaged file returns
what was read plus an `error` note.

The format is decided by content, never by extension.

Specifications followed: id3.org (ID3v1, v2.2, v2.3, v2.4), RFC 9639 (FLAC),
RFC 3533 (Ogg), RFC 7845 (Opus in Ogg), the Vorbis I specification, ISO/IEC
14496-12 (MP4 boxes) with Apple's `ilst` item list, and Microsoft RIFF/WAVE.
"""

from __future__ import annotations

import io
import os
import re
import stat
import struct
from dataclasses import dataclass


MAX_TEXT_BYTES = 8192  # longest tag value read
MAX_TEXT_CHARS = 1000  # longest tag value returned
# One budget per file, shared by everything counted while parsing: frames,
# blocks, atoms, chunks, comments, and pages. It bounds the time one file costs.
MAX_ITEMS = 50_000
# Longer, or more seconds than the file has bytes (under 8 bit/s), is false.
MAX_DURATION = 7 * 86400
MAX_MP3_SYNC_SCAN = 128 * 1024


@dataclass(frozen=True)
class TrackTags:
    title: str | None = None
    artist: str | None = None
    album_artist: str | None = None
    album: str | None = None
    track: int | None = None
    disc: int | None = None
    year: int | None = None
    genre: str | None = None
    duration: float | None = None  # seconds
    error: str | None = None  # why the file was only partly read
    read_failed: bool = False  # the OS refused the read; worth retrying


class _Damaged(Exception):
    """The file contradicts its own format; keep what was read so far."""


# ID3v1 genre numbers (also used by ID3v2 TCON references and MP4 `gnre`).
GENRES = (
    "Blues", "Classic Rock", "Country", "Dance", "Disco", "Funk", "Grunge",
    "Hip-Hop", "Jazz", "Metal", "New Age", "Oldies", "Other", "Pop", "R&B",
    "Rap", "Reggae", "Rock", "Techno", "Industrial", "Alternative", "Ska",
    "Death Metal", "Pranks", "Soundtrack", "Euro-Techno", "Ambient",
    "Trip-Hop", "Vocal", "Jazz+Funk", "Fusion", "Trance", "Classical",
    "Instrumental", "Acid", "House", "Game", "Sound Clip", "Gospel", "Noise",
    "AlternRock", "Bass", "Soul", "Punk", "Space", "Meditative",
    "Instrumental Pop", "Instrumental Rock", "Ethnic", "Gothic", "Darkwave",
    "Techno-Industrial", "Electronic", "Pop-Folk", "Eurodance", "Dream",
    "Southern Rock", "Comedy", "Cult", "Gangsta", "Top 40", "Christian Rap",
    "Pop/Funk", "Jungle", "Native American", "Cabaret", "New Wave",
    "Psychedelic", "Rave", "Showtunes", "Trailer", "Lo-Fi", "Tribal",
    "Acid Punk", "Acid Jazz", "Polka", "Retro", "Musical", "Rock & Roll",
    "Hard Rock", "Folk", "Folk-Rock", "National Folk", "Swing",
    "Fast Fusion", "Bebop", "Latin", "Revival", "Celtic", "Bluegrass",
    "Avantgarde", "Gothic Rock", "Progressive Rock", "Psychedelic Rock",
    "Symphonic Rock", "Slow Rock", "Big Band", "Chorus", "Easy Listening",
    "Acoustic", "Humour", "Speech", "Chanson", "Opera", "Chamber Music",
    "Sonata", "Symphony", "Booty Bass", "Primus", "Porn Groove", "Satire",
    "Slow Jam", "Club", "Tango", "Samba", "Folklore", "Ballad",
    "Power Ballad", "Rhythmic Soul", "Freestyle", "Duet", "Punk Rock",
    "Drum Solo", "A Cappella", "Euro-House", "Dance Hall", "Goa",
    "Drum & Bass", "Club-House", "Hardcore Techno", "Terror", "Indie", "BritPop",
    "Negerpunk", "Polsk Punk", "Beat", "Christian Gangsta Rap",
    "Heavy Metal", "Black Metal", "Crossover", "Contemporary Christian",
    "Christian Rock", "Merengue", "Salsa", "Thrash Metal", "Anime", "Jpop",
    "Synthpop", "Abstract", "Art Rock", "Baroque", "Bhangra", "Big Beat",
    "Breakbeat", "Chillout", "Downtempo", "Dub", "EBM", "Eclectic",
    "Electro", "Electroclash", "Emo", "Experimental", "Garage", "Global",
    "IDM", "Illbient", "Industro-Goth", "Jam Band", "Krautrock", "Leftfield",
    "Lounge", "Math Rock", "New Romantic", "Nu-Breakz", "Post-Punk",
    "Post-Rock", "Psytrance", "Shoegaze", "Space Rock", "Trop Rock",
    "World Music", "Neoclassical", "Audiobook", "Audio Theatre",
    "Neue Deutsche Welle", "Podcast", "Indie Rock", "G-Funk", "Dubstep",
    "Garage Rock", "Psybient",
)


# ---- shared helpers ---------------------------------------------------------


class _File:
    """Bounds-checked random access to one open file."""

    def __init__(self, f, size: int):
        self._f = f
        self.size = size
        self._items = 0

    def spend(self) -> None:
        """Count one structure against the file's budget."""
        self._items += 1
        if self._items > MAX_ITEMS:
            raise _Damaged("too many items")

    def read(self, offset: int, n: int) -> bytes:
        if offset < 0 or n < 0 or offset + n > self.size:
            raise _Damaged("a length points past the end of the file")
        self._f.seek(offset)
        data = self._f.read(n)
        if len(data) != n:
            raise _Damaged("the file ended early")
        return data


class _Region:
    """Sequential reader over a byte range of a `_File`. Skips by seeking."""

    def __init__(self, f: _File, start: int, end: int):
        self._f = f
        self.pos = start
        self.end = end

    def remaining(self) -> int:
        return self.end - self.pos

    def read(self, n: int) -> bytes:
        if n > self.remaining():
            raise _Damaged("a length exceeds its enclosing block")
        data = self._f.read(self.pos, n)
        self.pos += n
        return data

    def skip(self, n: int) -> None:
        if n > self.remaining():
            raise _Damaged("a length exceeds its enclosing block")
        self.pos += n


class _Unsynced:
    """Undo ID3v2 unsynchronisation (FF 00 -> FF) over a `_Region`, in pieces."""

    def __init__(self, region: _Region):
        self._region = region
        self._buf = b""
        self._after_ff = False

    def remaining(self) -> int:
        """Upper bound: decoding only ever shrinks."""
        return len(self._buf) + self._region.remaining()

    def _fill(self) -> bool:
        n = min(65536, self._region.remaining())
        if not n:
            return False
        chunk = self._region.read(n)
        if self._after_ff and chunk[:1] == b"\x00":
            chunk = chunk[1:]
        self._after_ff = chunk.endswith(b"\xff")
        self._buf += chunk.replace(b"\xff\x00", b"\xff")
        return True

    def read(self, n: int) -> bytes:
        while len(self._buf) < n:
            if not self._fill():
                raise _Damaged("a length exceeds its enclosing block")
        data, self._buf = self._buf[:n], self._buf[n:]
        return data

    def skip(self, n: int) -> None:
        while n > len(self._buf):
            n -= len(self._buf)
            self._buf = b""
            if not self._fill():
                raise _Damaged("a length exceeds its enclosing block")
        self._buf = self._buf[n:]


# Control characters, surrogates, noncharacters, and byte order marks.
_UNWANTED = re.compile("[\x00-\x1f\x7f-\x9f\ud800-\udfff\ufeff\ufffe\uffff]+")


def clean_text(value: str) -> str | None:
    """Strip control characters and anything XML or JSON cannot carry."""
    # The slice bounds the cost of a long value that cleans to nothing.
    value = _UNWANTED.sub("", value[: 4 * MAX_TEXT_CHARS]).strip()
    return value[:MAX_TEXT_CHARS].strip() or None


def _guess_text(data: bytes) -> str:
    """UTF-8 if it is valid, else Windows-1252 (for untyped byte strings)."""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as e:
        if e.reason == "unexpected end of data":  # cut off by a size cap
            return data[: e.start].decode("utf-8", "ignore")
        return data.decode("cp1252", "ignore")


def _number(value: str) -> int | None:
    """The leading number of "3" or "3/12"."""
    m = re.match(r"\s*([0-9]{1,6})", value)
    return int(m.group(1)) or None if m else None


def _year(value: str) -> int | None:
    m = re.match(r"\s*([0-9]{4})", value)
    return int(m.group(1)) or None if m else None


class _Tags(dict):
    """Collected fields. The first non-empty value of a field wins."""

    def put(self, key: str, value) -> None:
        if key in self:
            return
        if isinstance(value, str):
            value = clean_text(value)
            if value is None:
                return
            if key in ("track", "disc"):
                value = _number(value)
            elif key == "year":
                value = _year(value)
        if value is not None:
            self.setdefault(key, value)

    def fill_from(self, other: "_Tags") -> None:
        for key, value in other.items():
            self.setdefault(key, value)


# ---- ID3v2 and ID3v1 --------------------------------------------------------

_ID3_FRAMES = {
    b"TIT2": "title", b"TT2": "title",
    b"TPE1": "artist", b"TP1": "artist",
    b"TPE2": "album_artist", b"TP2": "album_artist",
    b"TALB": "album", b"TAL": "album",
    b"TRCK": "track", b"TRK": "track",
    b"TPOS": "disc", b"TPA": "disc",
    b"TDRC": "year", b"TYER": "year", b"TYE": "year",
    b"TCON": "genre", b"TCO": "genre",
}


def _syncsafe(b: bytes) -> int:
    n = 0
    for byte in b:
        n = (n << 7) | (byte & 0x7F)
    return n


def _id3_text(data: bytes) -> str:
    """First non-empty string of a text frame."""
    if not data:
        return ""
    encoding, body = data[0], data[1:]
    codec = {0: "latin-1", 1: "utf-16", 2: "utf-16-be", 3: "utf-8"}.get(encoding)
    if codec is None:
        return ""
    if encoding in (1, 2):
        body = body[: len(body) & ~1]
    text = body.decode(codec, "ignore").lstrip("\x00\ufeff \t\r\n")
    return text.split("\x00", 1)[0]


def _id3_genre(value: str) -> str:
    """Resolve "(17)", "(17)Refinement", "17", "RX", and "CR"."""
    refinement = value
    ref = None
    m = re.match(r"\((\d{1,3}|RX|CR)\)(.*)$", value, re.S)
    if m:
        ref, refinement = m.group(1), m.group(2)
    elif re.fullmatch(r"\d{1,3}|RX|CR", value):
        ref, refinement = value, ""
    if refinement.startswith("(("):
        refinement = refinement[1:]
    if refinement.strip() or ref is None:
        return refinement
    if ref in ("RX", "CR"):
        return "Remix" if ref == "RX" else "Cover"
    return GENRES[int(ref)] if int(ref) < len(GENRES) else value


def _plausible_frame_at(region: _Region, offset: int) -> bool:
    """Is `offset` the end of the tag, padding, or another v2.4 frame?"""
    if offset == region.end:
        return True
    if offset + 4 > region.end:
        return False
    ident = region._f.read(offset, 4)
    return ident == b"\x00\x00\x00\x00" or bool(re.fullmatch(rb"[A-Z0-9]{4}", ident))


def _id3v2(f: _File, start: int, limit: int, tags: _Tags) -> int:
    """Parse the ID3v2 tag at `start`; return the offset just past it.

    `limit` is where the enclosing structure ends.
    """
    header = f.read(start, 10)
    version, flags = header[3], header[5]
    size = _syncsafe(header[6:10])
    end = start + 10 + size
    if version == 4 and flags & 0x10:
        end += 10  # footer
    body_end = min(start + 10 + size, limit)
    if version not in (2, 3, 4) or (version == 2 and flags & 0x40):
        return end  # unknown version, or v2.2's undefined compression

    region = _Region(f, start + 10, body_end)
    stream = _Unsynced(region) if version < 4 and flags & 0x80 else region

    if version > 2 and flags & 0x40:  # extended header
        raw = stream.read(4)
        if version == 3:
            stream.skip(int.from_bytes(raw, "big"))
        else:
            stream.skip(max(_syncsafe(raw) - 4, 0))

    id_len, header_len = (3, 6) if version == 2 else (4, 10)
    while stream.remaining() >= header_len:
        f.spend()
        try:
            head = stream.read(header_len)
        except _Damaged:
            if stream is region:
                raise
            break  # unsynchronised padding shorter than a header
        ident = head[:id_len]
        if ident[:1] == b"\x00":
            break  # padding
        if not re.fullmatch(rb"[A-Z0-9 ]+", ident):
            raise _Damaged("bad ID3 frame")
        raw_size = head[id_len : id_len * 2]
        length = int.from_bytes(raw_size, "big")
        if version == 4 and not any(b & 0x80 for b in raw_size):
            safe = _syncsafe(raw_size)
            # Some writers put plain integers in v2.4 tags.
            if safe != length and not (
                not _plausible_frame_at(region, region.pos + safe)
                and _plausible_frame_at(region, region.pos + length)
            ):
                length = safe
        frame_flags = head[9] if version > 2 else 0

        field = _ID3_FRAMES.get(ident)
        compressed_or_encrypted = frame_flags & (0xC0 if version == 3 else 0x0C)
        if (
            field is None
            or field in tags
            or length > MAX_TEXT_BYTES
            or (version > 2 and compressed_or_encrypted)
        ):
            stream.skip(length)
            continue
        data = stream.read(length)
        if version == 3 and frame_flags & 0x20:
            data = data[1:]  # group id
        elif version == 4:
            if frame_flags & 0x40:
                data = data[1:]
            if frame_flags & 0x01:
                data = data[4:]  # data length indicator
            if frame_flags & 0x02 or flags & 0x80:
                data = data.replace(b"\xff\x00", b"\xff")
        text = _id3_text(data)
        if field == "genre":
            text = _id3_genre(text)
        tags.put(field, text)
    if start + 10 + size > limit:
        raise _Damaged("the ID3 tag is cut off")
    return end


def _id3v1(block: bytes, tags: _Tags) -> None:
    def text(raw: bytes) -> str:
        return raw.split(b"\x00")[0].decode("latin-1")

    tags.put("title", text(block[3:33]))
    tags.put("artist", text(block[33:63]))
    tags.put("album", text(block[63:93]))
    tags.put("year", text(block[93:97]))
    if block[125] == 0 and block[126]:
        tags.put("track", block[126])
    if block[127] < len(GENRES):
        tags.put("genre", GENRES[block[127]])


# ---- MP3 --------------------------------------------------------------------

# kbit/s by (MPEG-1?, layer), bitrate index 1..14.
_BITRATES = {
    (True, 1): (32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448),
    (True, 2): (32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384),
    (True, 3): (32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320),
    (False, 1): (32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256),
    (False, 2): (8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
    (False, 3): (8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
}
_SAMPLE_RATES = {3: (44100, 48000, 32000), 2: (22050, 24000, 16000), 0: (11025, 12000, 8000)}


@dataclass(frozen=True)
class _Frame:
    mpeg1: bool
    layer: int
    bitrate: int  # bit/s
    rate: int
    mono: bool
    samples: int
    length: int


def _mp3_frame(h: bytes) -> _Frame | None:
    if len(h) < 4 or h[0] != 0xFF or h[1] & 0xE0 != 0xE0:
        return None
    version, layer_bits = (h[1] >> 3) & 3, (h[1] >> 1) & 3
    bitrate_index, rate_index = h[2] >> 4, (h[2] >> 2) & 3
    if version == 1 or layer_bits == 0 or bitrate_index in (0, 15) or rate_index == 3:
        return None  # reserved values, and free-format streams
    mpeg1, layer = version == 3, 4 - layer_bits
    bitrate = _BITRATES[(mpeg1, layer)][bitrate_index - 1] * 1000
    rate = _SAMPLE_RATES[version][rate_index]
    padding = (h[2] >> 1) & 1
    if layer == 1:
        samples, length = 384, (12 * bitrate // rate + padding) * 4
    else:
        samples = 576 if layer == 3 and not mpeg1 else 1152
        length = samples // 8 * bitrate // rate + padding
    return _Frame(mpeg1, layer, bitrate, rate, (h[3] >> 6) == 3, samples, length)


def _find_mp3_frame(f: _File, start: int) -> tuple[int, _Frame] | None:
    """First frame header that is followed by a matching one (or by the end)."""
    buf = f.read(start, max(min(MAX_MP3_SYNC_SCAN, f.size - start), 0))
    i = buf.find(b"\xff")
    while i != -1 and i + 4 <= len(buf):
        frame = _mp3_frame(buf[i : i + 4])
        if frame is not None:
            after = start + i + frame.length
            if after + 4 > f.size:
                if after <= f.size + 4:
                    return start + i, frame
            else:
                nxt = _mp3_frame(f.read(after, 4))
                if nxt and (nxt.layer, nxt.rate, nxt.mpeg1) == (frame.layer, frame.rate, frame.mpeg1):
                    return start + i, frame
        i = buf.find(b"\xff", i + 1)
    return None


def _mp3_duration(f: _File, offset: int, frame: _Frame, end: int) -> float:
    head = f.read(offset, min(frame.length, f.size - offset))
    frames = None
    if frame.layer == 3:
        if frame.mpeg1:
            side = 17 if frame.mono else 32
        else:
            side = 9 if frame.mono else 17
        xing = head[4 + side : 4 + side + 12]
        if xing[:4] in (b"Xing", b"Info") and len(xing) == 12 and xing[7] & 1:
            frames = int.from_bytes(xing[8:12], "big")
        elif head[36:40] == b"VBRI" and len(head) >= 54:
            frames = int.from_bytes(head[50:54], "big")
    audio = max(end - offset, 0)
    # No frame is under 24 bytes: a count that could not fit is false.
    if frames and frames * 24 <= audio:
        return frames * frame.samples / frame.rate
    return audio * 8 / frame.bitrate


def _mp3(f: _File, start: int, tags: _Tags) -> None:
    end = f.size
    v1 = None
    if f.size - start >= 128:
        block = f.read(f.size - 128, 128)
        if block[:3] == b"TAG":
            v1, end = block, f.size - 128
    found = _find_mp3_frame(f, start)
    if found:
        tags.put("duration", _mp3_duration(f, found[0], found[1], end))
    if v1:
        _id3v1(v1, tags)
    if not found:
        raise _Damaged("no audio found" if start or v1 else "not a recognised audio file")


# ---- Vorbis comments, FLAC, Ogg ---------------------------------------------

_VORBIS_KEYS = {
    "TITLE": "title",
    "ARTIST": "artist",
    "ALBUMARTIST": "album_artist",
    "ALBUM ARTIST": "album_artist",
    "ALBUM_ARTIST": "album_artist",
    "ALBUM": "album",
    "TRACKNUMBER": "track",
    "TRACK": "track",
    "DISCNUMBER": "disc",
    "DISC": "disc",
    "DATE": "year",
    "YEAR": "year",
    "GENRE": "genre",
}


def _vorbis_comments(f: _File, stream, tags: _Tags) -> None:
    """Parse from any object with `read(n)` and `skip(n)`."""
    stream.skip(int.from_bytes(stream.read(4), "little"))  # vendor
    count = int.from_bytes(stream.read(4), "little")
    for _ in range(count):
        f.spend()
        length = int.from_bytes(stream.read(4), "little")
        prefix = stream.read(min(length, 32))
        rest = length - len(prefix)
        key, eq, value = prefix.partition(b"=")
        field = _VORBIS_KEYS.get(key.decode("ascii", "ignore").upper()) if eq else None
        if field is None or field in tags:
            stream.skip(rest)  # includes embedded pictures
            continue
        take = min(rest, MAX_TEXT_BYTES)
        value += stream.read(take)
        stream.skip(rest - take)
        tags.put(field, value.decode("utf-8", "ignore"))


def _flac(f: _File, start: int, tags: _Tags) -> None:
    pos = start + 4
    commented = False
    while True:
        f.spend()
        head = f.read(pos, 4)
        kind, length = head[0] & 0x7F, int.from_bytes(head[1:], "big")
        pos += 4
        if pos + length > f.size:
            raise _Damaged("a FLAC block is cut off")
        if kind == 0 and length >= 34:
            packed = int.from_bytes(f.read(pos + 10, 8), "big")
            rate, samples = packed >> 44, packed & 0xFFFFFFFFF
            if rate and samples:
                tags.put("duration", samples / rate)
        elif kind == 4 and not commented:  # the format allows only one
            commented = True
            _vorbis_comments(f, _Region(f, pos, pos + length), tags)
        pos += length
        if head[0] & 0x80:
            return


def _ogg_page(f: _File, pos: int) -> tuple[int, int, bytes, int]:
    """(flags, serial, segment table, data offset) of the page at `pos`."""
    head = f.read(pos, 27)
    if head[:4] != b"OggS" or head[4] != 0:
        raise _Damaged("bad Ogg page")
    table = f.read(pos + 27, head[26])
    return head[5], int.from_bytes(head[14:18], "little"), table, pos + 27 + len(table)


class _OggPacket:
    """One logical stream's next packet, read and skipped in pieces."""

    def __init__(self, f: _File, pos: int, serial: int):
        self._f = f
        self._next_page = pos
        self._serial = serial
        self._spans: list[list[int]] = []  # [offset, length] still unread
        self._ended = False

    def _more(self) -> None:
        while not self._spans:
            if self._ended:
                raise _Damaged("a length exceeds the Ogg packet")
            self._f.spend()
            _flags, serial, table, data = _ogg_page(self._f, self._next_page)
            self._next_page = data + sum(table)
            if serial != self._serial:
                continue
            length = 0
            for lace in table:
                length += lace
                if lace < 255:
                    self._ended = True
                    break
            if length:
                self._spans.append([data, length])

    def _take(self, n: int, keep: bool) -> bytes:
        out = []
        while n:
            self._more()
            span = self._spans[0]
            step = min(n, span[1])
            if keep:
                out.append(self._f.read(span[0], step))
            elif span[0] + step > self._f.size:
                raise _Damaged("the file ended early")
            span[0] += step
            span[1] -= step
            n -= step
            if not span[1]:
                self._spans.pop()
        return b"".join(out)

    def read(self, n: int) -> bytes:
        return self._take(n, True)

    def skip(self, n: int) -> None:
        self._take(n, False)


def _ogg_last_granule(f: _File, serial: int) -> int | None:
    n = min(f.size, 128 * 1024)
    tail = f.read(f.size - n, n)
    i = tail.rfind(b"OggS")
    for _ in range(1000):
        if i == -1:
            break
        head = tail[i : i + 27]
        if len(head) == 27 and head[4] == 0 and int.from_bytes(head[14:18], "little") == serial:
            granule = int.from_bytes(head[6:14], "little", signed=True)
            if granule >= 0:
                return granule
        i = tail.rfind(b"OggS", 0, i)
    return None


def _ogg(f: _File, start: int, tags: _Tags) -> None:
    pos = start
    stream = None
    # Each logical stream opens with its own page, all before any data.
    for _ in range(64):
        flags, serial, table, data = _ogg_page(f, pos)
        if not flags & 0x02:
            break
        first = f.read(data, min(sum(table), 30))
        if first.startswith(b"\x01vorbis") and len(first) >= 16:
            rate = int.from_bytes(first[12:16], "little")
            stream = (serial, b"\x03vorbis", rate, 0)
        elif first.startswith(b"OpusHead") and len(first) >= 12:
            stream = (serial, b"OpusTags", 48000, int.from_bytes(first[10:12], "little"))
        pos = data + sum(table)
        if stream:
            break
    if not stream:
        raise _Damaged("no Vorbis or Opus stream")
    serial, magic, rate, pre_skip = stream

    granule = _ogg_last_granule(f, serial)
    if rate and granule and granule > pre_skip:
        tags.put("duration", (granule - pre_skip) / rate)

    packet = _OggPacket(f, pos, serial)
    if packet.read(len(magic)) != magic:
        raise _Damaged("no comment packet")
    _vorbis_comments(f, packet, tags)


# ---- MP4 --------------------------------------------------------------------

_MP4_ITEMS = {
    b"\xa9nam": "title",
    b"\xa9ART": "artist",
    b"aART": "album_artist",
    b"\xa9alb": "album",
    b"trkn": "track",
    b"disk": "disc",
    b"\xa9day": "year",
    b"\xa9gen": "genre",
    b"gnre": "genre",
}


def _atoms(f: _File, pos: int, end: int):
    """Yield (type, body start, body end) of each box in [pos, end)."""
    while pos + 8 <= end:
        f.spend()
        head = f.read(pos, 8)
        size, kind, header = int.from_bytes(head[:4], "big"), head[4:], 8
        if size == 1:
            size, header = int.from_bytes(f.read(pos + 8, 8), "big"), 16
        elif size == 0:
            size = end - pos
        if size < header:
            raise _Damaged("bad MP4 box size")
        if pos + size > end:
            # Still hand over what exists: the box may only be cut off.
            yield kind, pos + header, end
            raise _Damaged("an MP4 box is cut off")
        yield kind, pos + header, pos + size
        pos += size


def _mp4_meta(f: _File, start: int, end: int, tags: _Tags) -> None:
    # ISO `meta` has 4 bytes of version and flags; QuickTime's does not.
    if end - start >= 8 and f.read(start + 4, 4) != b"hdlr":
        start += 4
    for kind, body, stop in _atoms(f, start, end):
        if kind != b"ilst":
            continue
        for item, item_start, item_end in _atoms(f, body, stop):
            field = _MP4_ITEMS.get(item)
            if field is None or field in tags:
                continue  # cover art and the rest: skipped by seeking
            for sub, value_start, value_end in _atoms(f, item_start, item_end):
                length = value_end - value_start - 8
                if sub != b"data" or not 0 <= length <= MAX_TEXT_BYTES:
                    continue
                type_code = int.from_bytes(f.read(value_start, 4), "big") & 0xFFFFFF
                value = f.read(value_start + 8, length)
                if item in (b"trkn", b"disk"):
                    tags.put(field, int.from_bytes(value[2:4], "big") or None)
                elif item == b"gnre":
                    n = int.from_bytes(value[:2], "big")
                    if 0 < n <= len(GENRES):
                        tags.put(field, GENRES[n - 1])
                elif type_code == 2:
                    tags.put(field, value[: length & ~1].decode("utf-16-be", "ignore"))
                else:
                    tags.put(field, value.decode("utf-8", "ignore"))
                break


def _mp4(f: _File, start: int, tags: _Tags) -> None:
    found = False
    # Every top-level box is walked, so that a cut-off one is reported.
    for kind, body, end in _atoms(f, start, f.size):
        if kind != b"moov":
            continue
        for sub, sub_start, sub_end in _atoms(f, body, end):
            if sub == b"mvhd":
                version = f.read(sub_start, 1)[0]
                if version == 1:
                    raw = f.read(sub_start + 20, 12)
                    scale, length = struct.unpack(">IQ", raw)
                    unknown = 2**64 - 1
                else:
                    raw = f.read(sub_start + 12, 8)
                    scale, length = struct.unpack(">II", raw)
                    unknown = 2**32 - 1
                if scale and 0 < length < unknown:
                    tags.put("duration", length / scale)
            elif sub == b"meta":
                _mp4_meta(f, sub_start, sub_end, tags)
            elif sub == b"udta":
                for inner, inner_start, inner_end in _atoms(f, sub_start, sub_end):
                    if inner == b"meta":
                        _mp4_meta(f, inner_start, inner_end, tags)
        found = True
    if not found:
        raise _Damaged("no moov box")


# ---- WAV --------------------------------------------------------------------

_INFO_KEYS = {
    b"INAM": "title",
    b"IART": "artist",
    b"IPRD": "album",
    b"ITRK": "track",
    b"IPRT": "track",
    b"ICRD": "year",
    b"IGNR": "genre",
}


def _wav(f: _File, start: int, tags: _Tags) -> None:
    info, id3 = _Tags(), _Tags()
    byte_rate = sample_rate = fact = data_size = None
    compressed = False
    truncated = False
    pos = start + 12
    try:
        while pos + 8 <= f.size:
            f.spend()
            head = f.read(pos, 8)
            kind, size = head[:4], int.from_bytes(head[4:], "little")
            body = pos + 8
            if body + size > f.size:
                truncated, size = True, f.size - body
            if kind == b"fmt " and size >= 16:
                fmt, _ch, sample_rate, byte_rate = struct.unpack("<HHII", f.read(body, 12))
                compressed = fmt not in (1, 3, 0xFFFE)
            elif kind == b"data":
                data_size = size
            elif kind == b"fact" and size >= 4:
                fact = int.from_bytes(f.read(body, 4), "little")
            elif kind == b"LIST" and size >= 4 and f.read(body, 4) == b"INFO":
                region = _Region(f, body + 4, body + size)
                while region.remaining() >= 8:
                    f.spend()
                    sub = region.read(8)
                    length = int.from_bytes(sub[4:], "little")
                    field = _INFO_KEYS.get(sub[:4])
                    if field in info:
                        field = None
                    take = min(length, MAX_TEXT_BYTES) if field else 0
                    value = region.read(take)
                    region.skip(length - take)
                    if length & 1 and region.remaining():
                        region.skip(1)
                    if field:
                        info.put(field, _guess_text(value.split(b"\x00")[0]))
            elif kind in (b"id3 ", b"ID3 ") and size >= 10 and f.read(body, 3) == b"ID3":
                _id3v2(f, body, body + size, id3)
            pos = body + size + (size & 1)
    finally:
        # ID3 is the richer of the two, so it wins over LIST/INFO.
        tags.fill_from(id3)
        tags.fill_from(info)
        if data_size is not None and compressed and fact and sample_rate:
            tags.put("duration", fact / sample_rate)
        elif data_size is not None and byte_rate:
            tags.put("duration", data_size / byte_rate)
    if truncated:
        raise _Damaged("a WAV chunk is cut off")
    if data_size is None:
        raise _Damaged("no audio data")


# ---- entry point ------------------------------------------------------------


def _parse(f: _File, tags: _Tags) -> None:
    start = 0
    id3 = _Tags()
    damaged_id3 = None
    try:
        for _ in range(8):  # a few files carry more than one leading tag
            if f.size - start < 10 or f.read(start, 3) != b"ID3":
                break
            header = f.read(start, 10)
            after = start + 10 + _syncsafe(header[6:10])
            if header[3] == 4 and header[5] & 0x10:
                after += 10  # footer
            try:
                _id3v2(f, start, f.size, id3)
            except _Damaged as e:
                damaged_id3 = e  # the audio after the tag may still be fine
            start = after
            if start > f.size:
                raise _Damaged("the ID3 tag is cut off")
        magic = f.read(start, min(12, f.size - start))
        if magic[:4] == b"fLaC":
            parser = _flac
        elif magic[:4] == b"OggS":
            parser = _ogg
        elif magic[:4] == b"RIFF" and magic[8:] == b"WAVE":
            parser = _wav
        elif magic[4:8] in (b"ftyp", b"moov", b"mdat", b"wide", b"free"):
            parser = _mp4
        else:
            parser = _mp3
        if parser is _mp3:
            tags.fill_from(id3)  # ID3v2 before ID3v1
        parser(f, start, tags)
        if damaged_id3:
            raise damaged_id3
    finally:
        # Elsewhere the container's own tags win; ID3 only fills gaps.
        tags.fill_from(id3)
        if tags.get("duration", 0) > min(MAX_DURATION, f.size):
            del tags["duration"]


def read_tags(path: str | os.PathLike) -> TrackTags:
    """Tags and duration of one file. Only regular files are opened."""
    tags = _Tags()
    error = None
    read_failed = False
    try:
        # Non-blocking, so that opening a pipe cannot hang the caller.
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                return TrackTags(error="not a regular file")
            with io.open(fd, "rb", closefd=False) as handle:
                _parse(_File(handle, info.st_size), tags)
        finally:
            os.close(fd)
    except _Damaged as e:
        error = str(e)
    except OSError as e:
        error, read_failed = f"cannot be read: {e.strerror or type(e).__name__}", True
    except Exception as e:  # a parsing slip must not end a scan
        error = f"could not be parsed ({type(e).__name__})"
    return TrackTags(**tags, error=error, read_failed=read_failed)
