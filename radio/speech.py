"""Turns numbers, times and dates into words, and picks varied phrases."""
from __future__ import annotations

import html
import random
import re
from datetime import datetime

_ONES = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
_TENS = "_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()
_ORD = {1: "first", 2: "second", 3: "third", 5: "fifth", 8: "eighth", 9: "ninth", 12: "twelfth"}
MONTHS = "January February March April May June July August September October November December".split()
DAYS = "Monday Tuesday Wednesday Thursday Friday Saturday Sunday".split()


def num(n: int) -> str:
    n = int(n)
    if n < 0:
        return "minus " + num(-n)
    if n < 20:
        return _ONES[n]
    if n < 100:
        t, o = divmod(n, 10)
        return _TENS[t] + ("-" + _ONES[o] if o else "")
    if n < 1000:
        h, r = divmod(n, 100)
        return _ONES[h] + " hundred" + (" and " + num(r) if r else "")
    return str(n)


def year(y: int) -> str:
    """1998 -> 'nineteen ninety-eight', 2010 -> 'twenty ten', 2005 -> 'two thousand and five'."""
    y = int(y)
    if 2000 <= y < 2010:
        return "two thousand" + (f" and {num(y - 2000)}" if y > 2000 else "")
    hi, lo = divmod(y, 100)
    if lo == 0:
        return f"{num(hi)} hundred"
    return f"{num(hi)} {'oh ' + num(lo) if lo < 10 else num(lo)}"


def ordinal(n: int) -> str:
    if n in _ORD:
        return _ORD[n]
    if n < 20:
        w = num(n)
        return w + "th"
    t, o = divmod(n, 10)
    if o == 0:
        return _TENS[t][:-1] + "ieth"
    return _TENS[t] + "-" + ordinal(o)


def decade(y: int) -> str:
    """1987 -> 'the eighties', 2004 -> 'the two-thousands', 2015 -> 'the twenty-tens'."""
    d = y // 10 * 10
    if d >= 2000:
        return {2000: "the two-thousands", 2010: "the twenty-tens", 2020: "the twenty-twenties",
                2030: "the twenty-thirties"}.get(d, f"the {num(d)}s")
    names = {1900: "the nineteen hundreds", 1910: "the nineteen-tens", 1920: "the twenties", 1930: "the thirties",
             1940: "the forties", 1950: "the fifties", 1960: "the sixties", 1970: "the seventies",
             1980: "the eighties", 1990: "the nineties"}
    return names.get(d, f"the {year(d)}s")


def clock(hour: int, minute: int, style: str = "24h") -> str:
    if style == "12h":
        suffix = "a.m." if hour < 12 else "p.m."
        h = hour % 12 or 12
        if minute == 0:
            return "midnight" if hour == 0 else "noon" if hour == 12 else f"{num(h)} {suffix}"
        mm = num(minute) if minute >= 10 else "oh " + num(minute)
        return f"{num(h)} {mm} {suffix}"
    # the way a host says it on air: "seven o'clock", "seven thirty", "seven oh two" (19:02),
    # "noon", "midnight" (never "nineteen hundred")
    if minute == 0:
        return "midnight" if hour == 0 else "noon" if hour == 12 else f"{num(hour % 12)} o'clock"
    mm = num(minute) if minute >= 10 else "oh " + num(minute)
    return f"{num(hour % 12 or 12)} {mm}"


def spoken_time(dt: datetime, style: str = "24h") -> str:
    return clock(dt.hour, dt.minute, style)


def spoken_date(dt: datetime) -> str:
    return f"{DAYS[dt.weekday()]}, {MONTHS[dt.month - 1]} the {ordinal(dt.day)}"


def duration(minutes: int) -> str:
    h, m = divmod(int(round(minutes)), 60)
    parts = []
    if h:
        parts.append(f"{num(h)} hour{'s' if h != 1 else ''}")
    if m:
        parts.append(f"{num(m)} minute{'s' if m != 1 else ''}")
    return " and ".join(parts) or "zero minutes"


def part_of_day(dt: datetime) -> str:
    h = dt.hour
    if 5 <= h < 12:
        return "morning"
    if 12 <= h < 18:
        return "afternoon"
    if 18 <= h < 23:
        return "evening"
    return "night"


_URL = re.compile(r"https?://\S+")
_TAG = re.compile(r"<[^>]+>")
_SPACE = re.compile(r"\s+")


_SYMBOLS = {
    "en": {"&": " and ", "%": " percent", "°C": " degrees", "°": " degrees"},
    "it": {"&": " e ", "%": " per cento", "°C": " gradi", "°": " gradi"},
}


_MARKED = re.compile(r"⟦([a-z]{2})\|([^⟧]*)⟧")


def clean(text: str, lang: str = "en") -> str:
    """Tidy text for the voice. Titles and names marked with their language (⟦it|Felicità⟧) are set
    aside and put back untouched, so their own letters and accents survive."""
    kept = []

    def keep(m):
        kept.append(m.group(0))
        return f"QXMARK{len(kept) - 1}QX"
    out = _clean(_MARKED.sub(keep, text), lang)
    return re.sub(r"QXMARK(\d+)QX", lambda m: kept[int(m.group(1))], out)


def _clean(text: str, lang: str = "en") -> str:
    """Strip markup and symbols that TTS reads badly."""
    t = html.unescape(_TAG.sub(" ", text or ""))
    t = _URL.sub("", t)
    t = re.sub(r"(\d)\s*[–—-]\s*(\$?\d)", r"\1 to \2", t)  # ranges: 300–400 -> 300 to 400
    for a, b in _SYMBOLS.get(lang, _SYMBOLS["en"]).items():
        t = t.replace(a, b)
    t = (t.replace("|", ",").replace("–", ",").replace("—", ",").replace("«", "\"").replace("»", "\"")
         .replace("\u2019", "'").replace("\u2018", "'").replace("“", "\"").replace("”", "\""))
    t = re.sub(r"[\[\]{}#*_~^]", "", t)
    t = "".join(ch for ch in t if ch.isprintable() and ord(ch) < 0x2600)  # drop emoji
    t = re.sub(r"([!?])\.", r"\1", t)            # "Angel Beats!." -> "Angel Beats!"
    t = re.sub(r"\.([\"'])\.", r".\1", t)        # 'Scab.".' -> 'Scab."'
    t = _SPACE.sub(" ", t).strip().rstrip(":;,").strip()
    if t and t[-1] not in ".!?" and not re.search(r"[.!?][\"')]$", t):
        t += "."
    return t


# A paragraph can ask for its own voice (e.g. Italian headlines inside an English segment).
_MARK = "\x00"


def with_voice(text: str, voice: str) -> str:
    return f"{_MARK}{voice}{_MARK}{text}"


def split_voice(paragraph: str) -> tuple[str | None, str]:
    if paragraph.startswith(_MARK):
        _, voice, text = paragraph.split(_MARK, 2)
        return voice, text
    return None, paragraph


def voice_lang(voice: str) -> str:
    """Kokoro voice names start with a language letter: a/b English, i Italian, e Spanish, f French..."""
    return {"b": "en-gb", "i": "it", "e": "es", "f": "fr-fr", "p": "pt-br", "h": "hi"}.get(
        voice.strip()[:1], "en-us")


# A paragraph that is a few seconds of a song instead of speech (the song corner's sample).
_CLIP = re.compile(r"^\[\[clip:([\w.-]+)@([\d.]+)(?:\+([\d.]+))?\]\]$")


def clip_marker(song_id: str, start: float, seconds: float = 5.0) -> str:
    return f"[[clip:{song_id}@{start:.1f}+{seconds:.1f}]]"


def parse_clip(paragraph: str) -> tuple[str, float, float] | None:
    m = _CLIP.match(paragraph.strip())
    return (m.group(1), float(m.group(2)), float(m.group(3) or 5)) if m else None


# A paragraph that is a whole recording (a listener's voice message).
_AUDIO = re.compile(r"^\[\[audio:([^\]]+)\]\]$")


def audio_marker(path: str) -> str:
    return f"[[audio:{path}]]"


def parse_audio(paragraph: str) -> str | None:
    m = _AUDIO.match(paragraph.strip())
    return m.group(1) if m else None


def plain(paragraphs: list[str]) -> str:
    """Script text for the web page and logs."""
    return "\n".join("♪ (a few seconds of the song)" if parse_clip(p) else "🎤 (voice message)" if parse_audio(p)
                      else "♪ (a song)" if p == "[[break]]" else "⏱ (time to think)" if p.startswith("[[jingle:")
                      else _MARKED.sub(lambda m: m.group(2), split_voice(p)[1])
                      for p in paragraphs if p != "[[results]]")


class Phrases:
    """Picks a random phrase for a key, avoiding the ones used recently (up to half the pool, max 8)."""

    def __init__(self, defaults: dict[str, list[str]], overrides: dict[str, list[str]], memory: dict):
        self.table = {**defaults, **(overrides or {})}
        self.memory = memory  # persisted: key -> recently used indexes, newest last

    def pick(self, key: str, **fmt) -> str:
        options = self.table.get(key) or [""]
        recent = self.memory.get(key)
        recent = [recent] if isinstance(recent, int) else list(recent or [])
        recent = [i for i in recent if 0 <= i < len(options)]
        keep = min(8, len(options) // 2)
        fresh = [i for i in range(len(options)) if i not in recent[-keep:]] if keep else list(range(len(options)))
        random.shuffle(fresh)
        order = fresh + [i for i in recent if i not in fresh]  # oldest repeats only if nothing else fits
        for i in order:  # a phrase needing a value we don't have is skipped, never read out as "{title}"
            try:
                text = options[i].format(**fmt)
            except (KeyError, IndexError, ValueError):
                continue
            self.memory[key] = ([x for x in recent if x != i] + [i])[-8:]
            return text
        return ""


_SONG_JUNK = re.compile(r"\s*[\(\[][^\)\]]*\b(remaster(ed)?|version|edit|mix|mono|stereo|explicit|clean|bonus|"
                        r"feat\.?|ft\.?|featuring|deluxe|single|official|audio|video|tv size)\b[^\)\]]*[\)\]]", re.I)
_SONG_DASH = re.compile(r"\s+-\s+(\d{4}\s+)?remaster(ed)?.*$", re.I)


def song_title(title: str) -> str:
    """'Bohemian Rhapsody (Remastered 2011)' -> 'Bohemian Rhapsody', for speaking."""
    t = _SONG_JUNK.sub("", title or "")
    t = _SONG_DASH.sub("", t)
    return t.strip() or (title or "").strip()
