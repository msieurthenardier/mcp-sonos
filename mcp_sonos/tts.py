"""Offline TTS via Piper and Kokoro (neural, local).

Which voices exist is `_voices.py`; engines, models and the speech cache are
here. Models live in ~/.cache/mcp-sonos/voices/ (`PIPER_DATA_DIR`) and are
downloaded on first use, checked against pinned SHA-256 hashes. A model is
loaded once per process and stays loaded; an engine costs nothing until a
voice of its own is used.

Cache strategy: same (text, voice id, length_scale) → same WAV file.
Avoids re-synthesizing identical announcements.

Locks: one per model file for its check and download, one for loading Piper
models, one for all of Kokoro. A download is never made under an engine lock,
and none of them is `_speech.lock` or taken under the control lock.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import tempfile
import sys
import threading
import wave
from pathlib import Path
from typing import Callable, ClassVar
from urllib.request import urlopen

from piper import PiperVoice, SynthesisConfig

from . import _voices
from ._speech import use


log = logging.getLogger("mcp_sonos.tts")


# Raise whenever a release changes how an engine sounds, so that new speech is
# not served from a file the old way made. Saved files are found by name.
SOUND_VERSION = 1

# Where on Hugging Face the Piper voice files live. Path layout is
# en/<region>/<speaker>/<quality>/<file>. We parse the voice name to
# build the URL.
HF_BASE = "https://huggingface.co/rhasspy/piper-voices/resolve/main"

KOKORO_BASE = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0"
KOKORO_MODEL = "kokoro-v1.0.onnx"
KOKORO_VOICES = "voices-v1.0.bin"
KOKORO_GROUP_CHARS = 300  # about what is given to Kokoro at once
KOKORO_PAUSE_SECONDS = 0.25  # between groups: the library trims their ends

# SHA-256 by file name. The Piper .onnx hashes match what Hugging Face
# publishes; the .json fixes the speaker order the catalog relies on; GitHub
# publishes none for Kokoro, so those record what was tested. A file not listed
# is used with a warning that gives its hash.
PINNED_HASHES: dict[str, str] = {
    "en_US-libritts_r-medium.onnx": "10bb85e071d616fcf4071f369f1799d0491492ab3c5d552ec19fb548fac13195",
    "en_US-libritts_r-medium.onnx.json": "b471dc60d2d8335e819c393d196d6fbf792817f40051257b269878505bc9afb3",
    "en_US-lessac-medium.onnx": "5efe09e69902187827af646e1a6e9d269dee769f9877d17b16b1b46eeaaf019f",
    "en_US-lessac-medium.onnx.json": "efe19c417bed055f2d69908248c6ba650fa135bc868b0e6abb3da181dab690a0",
    KOKORO_MODEL: "7d5df8ecf7d4b1878015a32686053fd0eebe2bc377234608764cc0ef3636a6c5",
    KOKORO_VOICES: "bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d",
}


class DownloadError(RuntimeError):
    """A model that could not be fetched or does not match its hash. It is
    raised without the network error behind it, so that `_reach` never takes
    it for an unreachable speaker."""


# Files checked in this process, so each is hashed once; and one lock per file.
_verified: set[Path] = set()
_file_locks: dict[Path, threading.Lock] = {}


def _models_dir() -> Path:
    override = os.environ.get("PIPER_DATA_DIR", "").strip()
    base = Path(override) if override else Path.home() / ".cache" / "mcp-sonos" / "voices"
    base.mkdir(parents=True, exist_ok=True)
    return base


def _hf_url(voice: str, suffix: str) -> str:
    # voice: en_US-lessac-medium → en/en_US/lessac/medium/<voice><suffix>
    lang_full, speaker, quality = voice.split("-")
    lang_short = lang_full.split("_")[0]
    return (
        f"{HF_BASE}/{lang_short}/{lang_full}/{speaker}/{quality}/{voice}{suffix}"
    )


def _hash_voice_file(p: Path) -> str:
    """SHA-256 of file at `p`, computed in 64 KB chunks."""
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _verify_or_log(name: str, file: Path) -> None:
    """Check `file`, which is or will be the model file `name`, against its pin.

    - No pin: log a `warning` with the observed hash so the operator can pin it.
    - Mismatch: move it to `<name>.suspect` and raise DownloadError.
    """
    observed = _hash_voice_file(file)
    expected = PINNED_HASHES.get(name)
    if expected is None:
        log.warning(
            "model file %r has no pinned hash. Observed SHA-256: %s. "
            "Add to PINNED_HASHES to pin.",
            name,
            observed,
        )
    elif observed != expected:
        # Quarantine, don't delete — operator can inspect.
        quarantine = file.with_name(name + ".suspect")
        file.replace(quarantine)
        raise DownloadError(
            f"model file {name!r} hash mismatch. "
            f"Expected {expected[:16]}..., got {observed[:16]}.... "
            f"File moved to {quarantine}; investigate before retrying."
        )


def _download(url: str, dest: Path) -> None:
    """Download `url` to `dest`, checked before it takes that name. Nothing
    half-written stays behind, whatever goes wrong."""
    print(f"  Downloading {dest.name} ...", file=sys.stderr, flush=True)
    tmp = dest.with_name(dest.name + ".part")
    try:
        with urlopen(url, timeout=120) as resp, open(tmp, "wb") as f:
            total = int(resp.headers.get("Content-Length", 0))
            read = 0
            while True:
                b = resp.read(1 << 16)
                if not b:
                    break
                f.write(b)
                read += len(b)
                if total:
                    pct = read * 100 // total
                    print(
                        f"\r    {read/1e6:6.1f} MB / {total/1e6:6.1f} MB  ({pct}%)",
                        end="",
                        file=sys.stderr,
                        flush=True,
                    )
        print("", file=sys.stderr, flush=True)
        # A connection closed early ends the reads without an error.
        if total and read != total:
            raise DownloadError(f"download of {dest.name} stopped after {read} of {total} bytes")
        _verify_or_log(dest.name, tmp)
        tmp.replace(dest)
    except DownloadError:
        raise
    except Exception as e:
        raise DownloadError(
            f"could not download {dest.name} from {url}: {type(e).__name__}: {e}"
        ) from None
    finally:
        tmp.unlink(missing_ok=True)


def _ensure_file(name: str, url: str) -> Path:
    """The model file `name`, downloaded if it is missing, checked once per
    process."""
    path = _models_dir() / name
    if path in _verified and path.exists():
        return path
    with _file_locks.setdefault(path, threading.Lock()):
        # A stub of a model is downloaded again; the configs are small.
        least = 1 if name.endswith(".json") else 1024
        if not path.exists() or path.stat().st_size < least:
            _download(url, path)
        elif path not in _verified:
            _verify_or_log(name, path)  # raises on mismatch
        _verified.add(path)
    return path


def _ensure_piper(model: str) -> Path:
    """Both <model>.onnx and <model>.onnx.json. Returns the model's path."""
    onnx = _ensure_file(f"{model}.onnx", _hf_url(model, ".onnx"))
    _ensure_file(f"{model}.onnx.json", _hf_url(model, ".onnx.json"))
    return onnx


class _VoiceCache:
    """Process-wide Piper models. PiperVoice.load is the expensive bit. Kept
    per model: every libritts speaker shares one."""

    _lock: ClassVar[threading.Lock] = threading.Lock()
    _voices: ClassVar[dict[str, PiperVoice]] = {}

    @classmethod
    def get(cls, model: str) -> PiperVoice:
        voice = cls._voices.get(model)
        if voice is None:
            path = _ensure_piper(model)  # may download: not under the lock
            with cls._lock:
                voice = cls._voices.get(model)
                if voice is None:
                    voice = cls._voices[model] = PiperVoice.load(str(path))
        return voice


# Kokoro makes one synthesis at a time, loading included: its voice file fails
# when two threads read it at once, and one job at a time bounds memory.
_kokoro_lock = threading.Lock()
_kokoro = None


def _load_kokoro(model: Path, voices: Path):
    from kokoro_onnx import Kokoro  # only when somebody picks a Kokoro voice

    return Kokoro(str(model), str(voices))


def _sentence_groups(text: str) -> list[str]:
    """`text` in groups of whole sentences of up to about KOKORO_GROUP_CHARS.
    A longer sentence is a group of its own. One with nothing to say (no
    letters or digits) stays with its neighbor: alone, Kokoro would fail."""
    sentences: list[str] = []
    silent = ""  # nothing to say before the first sentence that has
    for part in re.split(r"(?:(?<=[.!?…])|(?<=[.!?…][\"'”’)\]]))\s+|\s*\n\s*", text.strip()):
        if any(c.isalnum() for c in part):
            sentences.append(f"{silent} {part}".strip())
            silent = ""
        elif sentences:
            sentences[-1] = f"{sentences[-1]} {part}".strip()
        else:
            silent = f"{silent} {part}".strip()
    if silent:
        sentences.append(silent)
    groups: list[str] = []
    for sentence in sentences:
        if groups and len(groups[-1]) + 1 + len(sentence) <= KOKORO_GROUP_CHARS:
            groups[-1] += " " + sentence
        else:
            groups.append(sentence)
    return groups


def _write_wav(out: Path, write: Callable[[wave.Wave_write], None]) -> None:
    # A temporary file of its own: the same text may be being synthesized by
    # another call right now.
    fd, part = tempfile.mkstemp(dir=out.parent, prefix=out.stem, suffix=".wav.part")
    os.close(fd)
    tmp = Path(part)
    try:
        with wave.open(str(tmp), "wb") as wav:
            write(wav)
        tmp.chmod(0o644)
        tmp.replace(out)
    finally:
        tmp.unlink(missing_ok=True)


def _speak_kokoro(text: str, voice: _voices.Voice, length_scale: float, out: Path) -> None:
    global _kokoro
    model = _ensure_file(KOKORO_MODEL, f"{KOKORO_BASE}/{KOKORO_MODEL}")
    styles = _ensure_file(KOKORO_VOICES, f"{KOKORO_BASE}/{KOKORO_VOICES}")
    with _kokoro_lock:
        if use(out):  # made while this call waited
            return
        import numpy as np

        if _kokoro is None:
            _kokoro = _load_kokoro(model, styles)

        def write(wav: wave.Wave_write) -> None:
            for index, group in enumerate(_sentence_groups(text)):
                samples, rate = _kokoro.create(
                    group,
                    voice=voice.name,
                    speed=1.0 / length_scale,
                    lang=voice.language.lower(),
                )
                if not index:
                    wav.setnchannels(1)
                    wav.setsampwidth(2)
                    wav.setframerate(rate)
                else:
                    wav.writeframes(bytes(2 * round(rate * KOKORO_PAUSE_SECONDS)))
                wav.writeframes((np.clip(samples, -1.0, 1.0) * 32767).astype("<i2").tobytes())

        _write_wav(out, write)


def _speak_piper(
    text: str, model: str, speaker: int | None, length_scale: float, out: Path
) -> None:
    pv = _VoiceCache.get(model)
    config = SynthesisConfig(speaker_id=speaker, length_scale=length_scale)
    _write_wav(out, lambda wav: pv.synthesize_wav(text, wav, syn_config=config))


def _cache_key(text: str, voice: str, length_scale: float) -> str:
    h = hashlib.sha1(
        f"{SOUND_VERSION}|{voice}|{length_scale}|{text}".encode("utf-8")
    ).hexdigest()[:16]
    return f"tts_{h}.wav"


def synthesize(
    text: str,
    cache_dir: Path,
    *,
    voice: str | None = None,
    length_scale: float = 1.0,
    # `lang` kept for API parity with the old gTTS-based synthesize.
    # Ignored — voice selection happens via the `voice` argument.
    lang: str | None = None,
    # Make a saved file again under its old name, whatever voice made it.
    name: str | None = None,
) -> Path:
    """Synthesize `text` to a WAV in `cache_dir`. Returns the path.

    `voice` is a voice id (`_voices.py`); None is the default, `PIPER_VOICE`.
    Re-uses an existing cached file when the (text, voice, length_scale)
    triple matches. A file that is there under `name` is returned whatever
    became of the voice. Output is mono 16-bit PCM (Piper 22050 Hz, Kokoro
    24000 Hz), which Sonos plays.
    """
    cache_dir.mkdir(parents=True, exist_ok=True)
    if name and use(cache_dir / name):
        return cache_dir / name

    voice_id = _voices.canonical(voice) if voice else _voices.default_voice()
    out = cache_dir / (name or _cache_key(text, voice_id, length_scale))
    if use(out):
        return out

    if voice_id.startswith("piper:"):
        _speak_piper(text, voice_id.removeprefix("piper:"), None, length_scale, out)
    else:
        entry = _voices.CATALOG[voice_id]
        if entry.engine == "kokoro":
            _speak_kokoro(text, entry, length_scale, out)
        else:
            _speak_piper(text, _voices.LIBRITTS_MODEL, entry.speaker, length_scale, out)
    return out
