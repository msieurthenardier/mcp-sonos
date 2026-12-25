"""The voice catalog: which voices exist, and how one is named.

A leaf: nothing from this package, no speech engine. Checking an id reads no
file and no network (the speaker list and descriptions are read once, at import).

`libritts` descriptions are from LibriTTS-P (CC BY 4.0; see the README).

Ids are `kokoro:<name>`, `libritts:<speaker>` (the dataset's own speaker id)
and `piper:<voice name>`, which exists only for `PIPER_VOICE` and for speech
saved with it.
"""

from __future__ import annotations

import difflib
import json
import logging
import os
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

log = logging.getLogger("mcp_sonos.voices")

DEFAULT_VOICE = "libritts:3922"
LIBRITTS_MODEL = "en_US-libritts_r-medium"

# Best first; the grades are the Kokoro model author's (VOICES.md).
GRADES = ("A", "A-", "B+", "B", "B-", "C+", "C", "C-", "D+", "D", "D-", "F+", "F", "F-")

_KOKORO = {
    "af_heart": "A", "af_alloy": "C", "af_aoede": "C+", "af_bella": "A-",
    "af_jessica": "D", "af_kore": "C+", "af_nicole": "B-", "af_nova": "C",
    "af_river": "D", "af_sarah": "C+", "af_sky": "C-",
    "am_adam": "F+", "am_echo": "D", "am_eric": "D", "am_fenrir": "C+",
    "am_liam": "D", "am_michael": "C+", "am_onyx": "D", "am_puck": "C+",
    "am_santa": "D-",
    "bf_alice": "D", "bf_emma": "B-", "bf_isabella": "C", "bf_lily": "D",
    "bm_daniel": "D", "bm_fable": "C", "bm_george": "C", "bm_lewis": "D+",
}

# <lang>-<speaker>-<quality>. Strict: the name becomes a file path and a URL.
_PIPER_NAME = re.compile(r"[a-z]{2,3}_[A-Z]{2}-[A-Za-z0-9_]+-[a-z_]+")
_GENDERS = {"F": "female", "M": "male"}


class UnknownVoice(ValueError):
    pass


@dataclass(frozen=True)
class Voice:
    id: str
    engine: str  # "kokoro" or "piper"
    name: str
    gender: str | None = None
    language: str | None = None
    grade: str | None = None
    description: str | None = None
    speaker: int | None = None  # index in the libritts model
    # The description's words that all three annotators chose; only for sorting.
    agreed: str = ""

    def to_dict(self) -> dict:
        fields = ("id", "engine", "name", "gender", "language", "grade", "description")
        return {f: getattr(self, f) for f in fields if getattr(self, f) is not None}


def _data(name: str):
    return json.loads((Path(__file__).parent / name).read_text(encoding="utf-8"))


def _build() -> dict[str, Voice]:
    voices = [
        Voice(
            id=f"kokoro:{name}",
            engine="kokoro",
            name=name,
            gender=_GENDERS[name[1].upper()],
            language="en-GB" if name[0] == "b" else "en-US",
            grade=grade,
        )
        for name, grade in _KOKORO.items()
    ]
    # [dataset speaker id, gender], in the model's index order.
    speakers = _data("libritts_speakers.json")
    # speaker id: [words all three annotators chose, words two chose].
    words = _data("libritts_descriptions.json")
    voices += [
        Voice(
            id=f"libritts:{speaker}",
            engine="piper",
            name=speaker,
            gender=_GENDERS[gender],
            language="en-US",
            description=", ".join(w for part in words.get(speaker, ()) for w in part) or None,
            speaker=index,
            agreed=" ".join(words.get(speaker, ((),))[0]),
        )
        for index, (speaker, gender) in enumerate(speakers)
    ]
    return {v.id: v for v in voices}


CATALOG: dict[str, Voice] = _build()
_BY_LOWER = {key.lower(): voice for key, voice in CATALOG.items()}


def _unknown(value: str) -> UnknownVoice:
    close = difflib.get_close_matches(value.lower(), _BY_LOWER, n=3, cutoff=0.6)
    hint = f" Did you mean {', '.join(_BY_LOWER[c].id for c in close)}?" if close else ""
    return UnknownVoice(f"unknown voice {value!r}.{hint} Call list_voices to find voice ids.")


def canonical(value: str) -> str:
    """The id of a catalog voice, `piper:` id or bare Piper name, whether or
    not tools may choose it (see `check`)."""
    text = value.strip()
    found = _BY_LOWER.get(text.lower())
    if found:
        return found.id
    name = text[len("piper:"):] if text.lower().startswith("piper:") else text
    if _PIPER_NAME.fullmatch(name):
        return DEFAULT_VOICE if name == LIBRITTS_MODEL else f"piper:{name}"
    raise _unknown(text)


def default_voice(value: str | None = None) -> str:
    """The default voice's id, from `PIPER_VOICE`. A bad value raises, naming
    the setting. Only its form is judged: a well-formed Piper name that does
    not exist fails at download."""
    if value is None:
        value = os.environ.get("PIPER_VOICE", "")
    if not value.strip():
        return DEFAULT_VOICE
    try:
        return canonical(value)
    except UnknownVoice as e:
        raise UnknownVoice(f"PIPER_VOICE is not a voice: {e}") from None


def check(value: str, default: str | None) -> str:
    """The id of a voice a caller may choose: a catalog voice, or the current
    default when that is a `piper:` voice."""
    text = value.strip()
    found = _BY_LOWER.get(text.lower())
    if found:
        return found.id
    if default and default.startswith("piper:") and text.lower() == default.lower():
        return default
    raise _unknown(text)


def resolve(chosen: str | None, inherited: str | None) -> str:
    """The voice new speech is made with: the caller's `chosen` one, else the
    one its playlist saved (`inherited`), else the default. The default is
    asked for only where it decides, so a bad `PIPER_VOICE` affects nothing
    else."""
    if chosen:
        try:
            default = default_voice()
        except UnknownVoice:
            default = None
        return check(chosen, default)
    if inherited:
        # Saved, not chosen now: a `piper:` voice stays usable.
        try:
            return canonical(inherited)
        except UnknownVoice as e:
            raise UnknownVoice(
                f"the playlist's saved voice is not one this release knows, so give "
                f"the segment its own voice: {e}"
            ) from None
    return default_voice()


def _current_default() -> tuple[str, str | None]:
    """(id, None), or (the setting's value, why it is bad)."""
    try:
        return default_voice(), None
    except UnknownVoice as e:
        return os.environ.get("PIPER_VOICE", "").strip(), str(e)


def parse_favorites(value: str) -> tuple[list[str], list[str]]:
    """`FAVORITE_VOICES` as (ids, unknown entries), each once, in order."""
    default, error = _current_default()
    favorites: dict[str, None] = {}
    unknown: dict[str, None] = {}
    for entry in (e.strip() for e in value.split(",")):
        if not entry:
            continue
        try:
            favorites[check(entry, None if error else default)] = None
        except UnknownVoice as e:
            log.warning("FAVORITE_VOICES: %s", e)
            unknown[entry] = None
    return list(favorites), list(unknown)


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


def _matches(voice: Voice, words: list[str]) -> bool:
    fields = (voice.id, voice.name, voice.gender, voice.language, voice.description)
    text = _fold(" ".join(f for f in fields if f))
    # A gender matches whole: "male" must not find "female".
    return all(
        word == voice.gender if word in ("female", "male") else word in text for word in words
    )


def search(
    favorites: Sequence[str] = (),
    unknown_favorites: Sequence[str] = (),
    *,
    query: str | None = None,
    gender: str | None = None,
    language: str | None = None,
    engine: str | None = None,
    favorites_only: bool = False,
    limit: int = 30,
    offset: int = 0,
) -> dict:
    """A page of voices: favorites as listed, the default, Kokoro by grade
    then name, then libritts by index; with a `query`, the libritts voices
    with more of its words among those all annotators chose come first. Never
    raises for a bad `PIPER_VOICE`."""
    default, error = _current_default()
    known = dict(CATALOG)
    if not error and default not in known:
        known[default] = Voice(id=default, engine="piper", name=default.removeprefix("piper:"))
    kokoro = sorted(
        (v for v in CATALOG.values() if v.engine == "kokoro"),
        key=lambda v: (GRADES.index(v.grade), v.name),
    )
    order = [*favorites, default, *(v.id for v in kokoro), *known]
    # Commas separate words too. Each once: a long query must stay cheap.
    words = list(dict.fromkeys(_fold(query or "").replace(",", " ").split()))
    found = [
        voice
        for voice in (known[i] for i in dict.fromkeys(order) if i in known)
        if (not favorites_only or voice.id in favorites)
        and (gender is None or voice.gender == gender.lower())
        and (language is None or (voice.language or "").lower() == language.lower())
        and (engine is None or voice.engine == engine.lower())
        and _matches(voice, words)
    ]
    first = {*favorites, default, *(v.id for v in kokoro)}

    def rank(voice: Voice) -> tuple[bool, int]:
        if voice.id in first:
            return False, 0
        agreed = _fold(voice.agreed)
        return True, -sum(w in agreed for w in words)

    # Stable: by index within equal counts, and all equal without a query.
    # Only what matched is ranked, so words nothing has cost nothing here.
    found.sort(key=rank)
    page = []
    for voice in found[offset : offset + limit]:
        entry = voice.to_dict()
        if voice.id in favorites:
            entry["favorite"] = True
        if not error and voice.id == default:
            entry["default"] = True
        page.append(entry)
    result = {"voices": page, "total": len(found), "default": default}
    if error:
        result["default_error"] = error
    if unknown_favorites:
        result["unknown_favorites"] = list(unknown_favorites)
    return result
