"""`_tags.read_tags` on hand-built files, including damaged and hostile ones."""

from __future__ import annotations

import os
import struct
import time

import pytest

from mcp_sonos._tags import MAX_TEXT_CHARS, TrackTags, read_tags
from tests import _media as m


@pytest.fixture
def read(tmp_path):
    def _read(data: bytes, name: str = "x.bin") -> TrackTags:
        path = tmp_path / name
        path.write_bytes(data)
        started = time.monotonic()
        tags = read_tags(path)
        assert time.monotonic() - started < 3, "reading must finish quickly"
        return tags

    return _read


def _all_fields(t: TrackTags):
    return (t.title, t.artist, t.album_artist, t.album, t.track, t.disc, t.year, t.genre)


EXPECTED = ("Tïtle", "Artist", "Band", "Album", 3, 2, 1999, "Rock")


# ---- MP3 ---------------------------------------------------------------------


@pytest.mark.parametrize("version,encoding", [(3, 1), (4, 3), (4, 2), (3, 0)])
def test_id3v2_text_frames(read, version, encoding):
    year = "TDRC" if version == 4 else "TYER"
    pairs = [("TIT2", "Tïtle"), ("TPE1", "Artist"), ("TPE2", "Band"), ("TALB", "Album"),
             ("TRCK", "3/12"), ("TPOS", "2/2"), (year, "1999"), ("TCON", "(17)")]
    frames = b"".join(m.id3_frame(i, v, version=version, encoding=encoding) for i, v in pairs)
    tags = read(m.id3v2(frames, version=version) + m.MP3_FRAME * 40)
    assert _all_fields(tags) == EXPECTED
    assert tags.error is None
    assert tags.duration == pytest.approx(40 * 417 * 8 / 128000)


def test_id3v22(read):
    pairs = [("TT2", "Tïtle"), ("TP1", "Artist"), ("TP2", "Band"), ("TAL", "Album"),
             ("TRK", "3"), ("TPA", "2"), ("TYE", "1999"), ("TCO", "17")]
    frames = b"".join(m.id3_frame(i, v, version=2, encoding=1) for i, v in pairs)
    tags = read(m.id3v2(frames, version=2) + m.MP3_FRAME * 4)
    assert _all_fields(tags) == EXPECTED


def test_id3v23_unsynchronised_tag(read):
    picture = m.id3_frame("APIC", b"\0\xff\xe0\xff\x00" * 40000)
    frames = picture + m.id3_frame("TIT2", "after the picture", encoding=1)
    unsynced = frames.replace(b"\xff\x00", b"\xff\x00\x00").replace(b"\xff\xe0", b"\xff\x00\xe0")
    unsynced = unsynced.replace(b"\xff\xfe", b"\xff\x00\xfe")
    tags = read(m.id3v2(unsynced, flags=0x80) + m.MP3_FRAME * 4)
    assert tags.title == "after the picture" and tags.error is None


def test_id3v24_unsynchronised_frame_and_plain_sizes(read):
    data = b"\x01\xff\xfeA\x00".replace(b"\xff\xfe", b"\xff\x00\xfe")
    unsynced = read(m.id3v2(m.id3_frame("TIT2", data, version=4, flags=0x02), version=4) + m.MP3_FRAME * 4)
    assert unsynced.title == "A"
    # A writer that put plain (not syncsafe) sizes in a v2.4 tag.
    long = b"\x03" + b"a" * 200
    frame = b"TIT2" + len(long).to_bytes(4, "big") + b"\0\0" + long
    tags = read(m.id3v2(frame + m.id3_frame("TALB", "Album", version=4), version=4) + m.MP3_FRAME * 4)
    assert tags.title == "a" * 200 and tags.album == "Album"


def test_id3_compressed_frame_is_ignored(read):
    frames = m.id3_frame("TIT2", "zzzz", flags=0x80) + m.id3_frame("TALB", "Album")
    tags = read(m.id3v2(frames) + m.MP3_FRAME * 4)
    assert tags.title is None and tags.album == "Album"


def test_id3v1_alone_and_as_fallback(read):
    v1 = m.id3v1("Old", "Old Artist", "Old Album", "1987", track=7, genre=17)
    tags = read(m.MP3_FRAME * 10 + v1)
    assert (tags.title, tags.artist, tags.album, tags.year, tags.track, tags.genre) == (
        "Old", "Old Artist", "Old Album", 1987, 7, "Rock")
    assert tags.duration == pytest.approx(10 * 417 * 8 / 128000)
    both = read(m.mp3(10, title="New") + v1)
    assert both.title == "New" and both.artist == "Old Artist"


@pytest.mark.parametrize("marker", [b"Xing", b"Info", b"VBRI"])
def test_mp3_frame_count_headers(read, marker):
    frame = bytearray(m.MP3_FRAME)
    if marker == b"VBRI":
        frame[36:54] = marker + struct.pack(">HHHII", 1, 0, 0, 0, 25)
    else:
        frame[36:48] = marker + struct.pack(">II", 1, 25)
    tags = read(bytes(frame) + m.MP3_FRAME * 30)
    assert tags.duration == pytest.approx(25 * 1152 / 44100)


def test_mp3_impossible_frame_count_falls_back_to_bitrate(read):
    frame = bytearray(m.MP3_FRAME)
    frame[36:48] = b"Xing" + struct.pack(">II", 1, 0xFFFFFFFF)
    tags = read(bytes(frame) + m.MP3_FRAME * 9)
    assert tags.duration == pytest.approx(10 * 417 * 8 / 128000)


# ---- FLAC, OGG, M4A, WAV ------------------------------------------------------

COMMENTS = ["TITLE=Tïtle", "artist=Artist", "ALBUMARTIST=Band", "ALBUM=Album",
            "TRACKNUMBER=3", "DISCNUMBER=2/2", "DATE=1999-05-01", "GENRE=Rock"]


def test_flac_and_id3_in_front_of_it(read):
    picture = m.flac_block(6, b"p" * 200_000)
    tags = read(m.flac(COMMENTS, extra=picture))
    assert _all_fields(tags) == EXPECTED and tags.duration == 10.0 and tags.error is None
    prefixed = read(m.id3v2(m.id3_frame("TIT2", "id3 title")) + m.flac(["ALBUM=Album"]))
    assert (prefixed.album, prefixed.title, prefixed.duration) == ("Album", "id3 title", 10.0)


def _ogg(head: bytes, magic: bytes, comments, granule: int) -> bytes:
    packet = magic + m.vorbis_comments(comments)
    cut = len(packet) // 255 * 255
    step = 255 * 200
    pages = [m.ogg_page(head, flags=2)]
    for start in range(0, cut, step):
        pages.append(m.ogg_page(packet[start : min(start + step, cut)], ends=False))
    pages.append(m.ogg_page(packet[cut:]))
    pages.append(m.ogg_page(b"audio" * 100, flags=4, granule=granule))
    return b"".join(pages)


def test_ogg_vorbis_picture_inside_comment_packet_keeps_later_tags(read):
    head = b"\x01vorbis" + struct.pack("<IBI", 0, 2, 44100) + b"\0" * 14
    comments = [b"METADATA_BLOCK_PICTURE=" + b"A" * 900_000, *COMMENTS]
    tags = read(_ogg(head, b"\x03vorbis", comments, 441000))
    assert _all_fields(tags) == EXPECTED
    assert tags.duration == 10.0 and tags.error is None


def test_opus_duration_subtracts_pre_skip(read):
    head = b"OpusHead" + struct.pack("<BBHIhB", 1, 2, 312, 48000, 0, 0)
    tags = read(_ogg(head, b"OpusTags", COMMENTS, 480312))
    assert _all_fields(tags) == EXPECTED and tags.duration == 10.0


def _m4a(*, quicktime_meta=False, timescale=1000, duration=10_000) -> bytes:
    def item(name: bytes, value: bytes, kind: int = 1) -> bytes:
        return m.atom(name, m.atom(b"data", struct.pack(">II", kind, 0) + value))

    ilst = m.atom(b"ilst", b"".join([
        item(b"covr", b"p" * 100_000, 13),
        item(b"\xa9nam", "Tïtle".encode()), item(b"\xa9ART", b"Artist"), item(b"aART", b"Band"),
        item(b"\xa9alb", b"Album"), item(b"trkn", struct.pack(">HHHH", 0, 3, 12, 0), 0),
        item(b"disk", struct.pack(">HHH", 0, 2, 2), 0), item(b"\xa9day", b"1999-01-01T00:00:00Z"),
        item(b"gnre", struct.pack(">H", 18), 0),
    ]))
    hdlr = m.atom(b"hdlr", b"\0" * 24)
    meta = m.atom(b"meta", (b"" if quicktime_meta else b"\0" * 4) + hdlr + ilst)
    mvhd = m.atom(b"mvhd", struct.pack(">IIIII", 0, 0, 0, timescale, duration))
    return (m.atom(b"ftyp", b"M4A \0\0\0\0") + m.atom(b"mdat", b"a" * 1000)
            + m.atom(b"moov", mvhd + m.atom(b"udta", meta)))


@pytest.mark.parametrize("quicktime", [False, True])
def test_m4a(read, quicktime):
    tags = read(_m4a(quicktime_meta=quicktime))
    assert _all_fields(tags) == EXPECTED and tags.duration == 10.0 and tags.error is None


def _info(**kv) -> bytes:
    body = b"INFO" + b"".join(m.wav_chunk(k.encode(), v.encode() + b"\0") for k, v in kv.items())
    return m.wav_chunk(b"LIST", body)


def test_wav_info_and_id3_chunk(read):
    tags = read(m.wav(_info(INAM="Tïtle", IART="Artist", IPRD="Album", IPRT="3", ICRD="1999", IGNR="Rock")))
    assert _all_fields(tags) == ("Tïtle", "Artist", None, "Album", 3, None, 1999, "Rock")
    assert tags.duration == 2.0 and tags.error is None
    frames = m.id3_frame("TIT2", "from id3") + m.id3_frame("TPE2", "Band")
    both = read(m.wav(_info(INAM="from info", IART="Artist"), m.wav_chunk(b"id3 ", m.id3v2(frames))))
    assert (both.title, both.album_artist, both.artist) == ("from id3", "Band", "Artist")


# ---- hostile and damaged -------------------------------------------------------


def test_text_is_cleaned_and_capped(read):
    tags = read(m.flac(["TITLE=a\x00b\x1b\n\ufffe c", "ALBUM=" + "x" * 100_000, "ARTIST=\x01\x02"]))
    assert tags.title == "ab c"
    assert len(tags.album) == MAX_TEXT_CHARS
    assert tags.artist is None


SAMPLES = {
    "mp3": m.mp3(20, title="T", album="A"),
    "flac": m.flac(COMMENTS),
    "ogg": _ogg(b"\x01vorbis" + struct.pack("<IBI", 0, 2, 44100) + b"\0" * 14, b"\x03vorbis", COMMENTS, 441000),
    "m4a": _m4a(),
    "wav": m.wav(_info(INAM="T"), seconds=0.1),
}


@pytest.mark.parametrize("name", SAMPLES)
def test_truncated_anywhere_never_raises(read, name):
    data = SAMPLES[name]
    for cut in sorted({*range(0, min(len(data), 200), 3), *range(0, len(data), max(len(data) // 40, 1))}):
        read(data[:cut])


@pytest.mark.parametrize("name", SAMPLES)
def test_overwritten_lengths_never_raise(read, name):
    data = SAMPLES[name]
    for at in range(0, min(len(data), 300), 5):
        read(data[:at] + b"\xff\xff\xff\x7f" + data[at + 4 :])
        read(data[:at] + b"\0\0\0\0" + data[at + 4 :])


@pytest.mark.parametrize(
    "data",
    [
        b"fLaC" + b"\x04\xff\xff\xff",  # block longer than the file
        b"fLaC" + m.flac_block(1, b"") * 50_000,  # never marked last
        b"fLaC" + m.flac_block(4, struct.pack("<II", 0xFFFFFFF0, 0), last=True),
        m.ogg_page(b"\x01vorbis" + b"\0" * 23, flags=2) + m.ogg_page(b"", serial=9) * 120_000,
        m.atom(b"ftyp", b"") + struct.pack(">I4s", 3, b"moov"),  # box smaller than header
        m.atom(b"ftyp", b"") + struct.pack(">I4sQ", 1, b"moov", 2**63),
        m.atom(b"ftyp", b"") * 20_000,
        b"RIFF\0\0\0\0WAVE" + m.wav_chunk(b"JUNK", b"") * 20_000,
        b"ID3\x03\0\0\x7f\x7f\x7f\x7f" + m.id3_frame("TIT2", "x"),  # size past the end
        m.id3v2(b"TIT2\xff\xff\xff\xff\0\0") + m.MP3_FRAME * 4,
        m.id3v2(b"") * 1000,
        b"\xff\xfb\x90\x00" * 100_000,
        b"",
        b"just some text",
    ],
)
def test_hostile_files_finish_with_a_note(read, data):
    tags = read(data)
    if data != b"\xff\xfb\x90\x00" * 100_000:
        assert tags.error


def test_one_item_budget_per_file(read):
    """Cost must not grow with the file: repeated structures share one budget."""
    later = m.flac_block(4, m.vorbis_comments(["ARTIST=second"] * 10))
    info = b"fLaC" + m.flac_block(0, b"\0" * 34) + m.flac_block(4, m.vorbis_comments(["TITLE=first"]))
    tags = read(info + later * 3000 + m.flac_block(1, b"", last=True))
    assert (tags.title, tags.artist, tags.error) == ("first", None, None)
    chunk = _info(**{"INAM": "T"})[8:] + m.wav_chunk(b"ICMT", b"") * 2000
    tags = read(m.wav(m.wav_chunk(b"LIST", chunk) * 60, seconds=0.1))
    assert tags.title == "T" and tags.error == "too many items"


def test_absurd_duration_is_dropped(read):
    head = b"\x01vorbis" + struct.pack("<IBI", 0, 2, 44100) + b"\0" * 14
    assert read(_ogg(head, b"\x03vorbis", COMMENTS, 2**62)).duration is None
    assert read(_m4a(timescale=1, duration=4_000_000_000)).duration is None


def test_damaged_tag_keeps_the_audio(read):
    tags = read(m.id3v2(b"\x01\x02\x03\x04\0\0\0\x01\0\0x") + m.MP3_FRAME * 10)
    assert tags.error and tags.duration


def test_non_regular_and_missing_files(tmp_path):
    fifo = tmp_path / "pipe.mp3"
    os.mkfifo(fifo)
    assert read_tags(fifo).error == "not a regular file"
    assert read_tags(tmp_path).error
    missing = read_tags(tmp_path / "gone.mp3")
    assert missing.read_failed and missing.error
