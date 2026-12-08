"""Helpers for the Discord bot that don't need Discord: reading a timer, checking a quiz guess,
finding a requested song in the library."""
from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timedelta
from difflib import SequenceMatcher


def norm(text: str) -> str:
    """'Pokémon: The Movie!' -> 'pokemon the movie' (accents off, punctuation off, lowercase)."""
    t = unicodedata.normalize("NFKD", text or "")
    t = "".join(c for c in t if not unicodedata.combining(c)).lower()
    t = re.sub(r"[\s_]+", " ", re.sub(r"[^\w\s]", " ", t))
    return t.strip()


def similar(a: str, b: str) -> float:
    a, b = norm(a), norm(b)
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def _words(text: str) -> list[str]:
    return [w for w in norm(text).split() if w not in FILLER]


FILLER = {"the", "a", "an", "it", "its", "is", "s", "i", "think", "maybe", "guess", "it's", "e", "il", "lo", "la",
          "di", "by", "of", "from", "credo", "forse", "sia", "che", "è"}


# ---- quiz guesses ------------------------------------------------------------
def guess_matches(guess: str, answers: list[str], parts: bool = False) -> bool:
    """Is this guess the answer? Forgiving with typos, accents, articles and extra words
    ("is it pikachu?!" matches "Pikachu"; "Marine" matches "Houshou Marine" when parts=True)."""
    g = norm(guess)
    if not g:
        return False
    gw = set(_words(guess))
    for ans in answers:
        a = norm(ans)
        if not a:
            continue
        aw = [w for w in _words(ans)] or a.split()
        if g == a or similar(g, a) >= 0.82:
            return True
        if len(a) >= 4 and re.search(r"(^| )" + re.escape(a) + r"( |$)", g):
            return True  # the answer inside a longer sentence
        if aw and all(any(w == x or (len(w) >= 5 and SequenceMatcher(None, w, x).ratio() >= 0.8) for x in gw) for w in aw):
            return True  # every word of the answer, in any order, small typos allowed
        if parts and any(len(w) >= 4 and (w in gw or any(SequenceMatcher(None, w, x).ratio() >= 0.85 for x in gw))
                         for w in aw):
            return True  # a person by first or last name
    return False


# ---- timers ------------------------------------------------------------------
_UNITS = {"s": 1, "sec": 1, "secs": 1, "second": 1, "seconds": 1, "secondi": 1, "secondo": 1,
          "m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60, "minuti": 60, "minuto": 60, "'": 60,
          "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600, "ora": 3600, "ore": 3600}
_FILL = r"(?:at|alle|all'|in|tra|fra|for|per|a|@)"


def parse_timer(text: str, now: datetime) -> tuple[datetime, str] | None:
    """'19:00 pizza', '7:30pm', '25m tea', '1h30 laundry', 'in 10 minutes', 'tra 20 minuti' ->
    (when, label). A clock time already past today means tomorrow. None if there's no time in it."""
    t = " " + text.strip() + " "
    when = None
    # a clock time: 19:00, 19.30, 7pm, 7:30 pm, 19h30
    m = re.search(r"(?<![\w:])(\d{1,2})(?:[:.h](\d{2}))?\s*(am|pm)?(?![\w:])", t, re.I)
    clock_ok = m and (m.group(2) or m.group(3) or re.search(r"(?i)(?:\bat|\balle|@)\s*$", t[:m.start()]))
    dur = 0
    spans = []
    for d in re.finditer(r"(?<![\w:.])(\d+(?:[.,]\d+)?)\s*(" + "|".join(sorted(map(re.escape, _UNITS), key=len, reverse=True))
                         + r")(?:\s*(\d{1,2})(?![\w:]))?(?=[^\w]|$)", t, re.I):
        n = float(d.group(1).replace(",", "."))
        unit = _UNITS[d.group(2).lower()]
        dur += n * unit
        if d.group(3) and unit == 3600:  # "1h30"
            dur += int(d.group(3)) * 60
        spans.append(d.span())
    if dur:
        when = now + timedelta(seconds=dur)
    elif clock_ok:
        h, mi = int(m.group(1)), int(m.group(2) or 0)
        if m.group(3):
            h = h % 12 + (12 if m.group(3).lower() == "pm" else 0)
        if h > 23 or mi > 59:
            return None
        when = now.replace(hour=h, minute=mi, second=0, microsecond=0)
        if when <= now:
            when += timedelta(days=1)
        spans.append(m.span())
    if not when:
        return None
    label = t
    for a, b in sorted(spans, reverse=True):
        label = label[:a] + " " + label[b:]
    label = re.sub(r"(?i)(^|\s)" + _FILL + r"(?=\s|$)", " ", label)
    label = re.sub(r"\s+", " ", label).strip(" -–—:,.;")
    return when, label[:80]


# ---- song requests -----------------------------------------------------------
def split_request(text: str) -> tuple[str, str]:
    """'Bohemian Rhapsody - Queen' / 'Bohemian Rhapsody by Queen' -> (title, artist); else (text, '')."""
    for sep in (r"\s+[-–—|]\s+", r"\s+by\s+", r"\s+di\s+", r"\s*/\s*"):
        parts = re.split(sep, text.strip(), maxsplit=1, flags=re.I)
        if len(parts) == 2 and parts[0].strip() and parts[1].strip():
            return parts[0].strip(), parts[1].strip()
    return text.strip(), ""


def _title_sim(q: str, title: str) -> float:
    """How well q names this title: plain similarity, or all its words being there."""
    s = similar(q, title)
    qw, tw = set(_words(q)), _words(re.sub(r"\s*[\(\[].*?[\)\]]", "", title))
    if tw and all(w in qw for w in tw):
        s = max(s, 0.9 if len(tw) > 1 or len(tw[0]) > 3 else 0.75)
    return s


def find_songs(lib: list[dict], title: str, artist: str = "") -> dict:
    """Search the library for a request. Returns {"exact": song or None, "choices": [songs],
    "artist": the artist's name if the request named an artist (or only an artist)}."""
    title, artist = title.strip(), artist.strip()
    if title and not artist:
        title2, artist2 = split_request(title)
        whole = find_songs(lib, title, "-") if artist2 else None  # the query as one title first
        if whole and whole["exact"]:
            return whole
        if artist2:
            # "X - Y": either "title - artist" or "artist - title"; keep whichever reads better
            a = find_songs(lib, title2, artist2)
            b = find_songs(lib, artist2, title2)
            return a if a["exact"] or (not b["exact"] and len(a["choices"]) >= len(b["choices"])) else b
    if artist == "-":
        artist = ""
    artists = {}
    for s in lib:
        artists.setdefault(s["artist"], []).append(s)
    # the artist: named on its own, or the whole query is an artist's name
    who = None
    for name in artists:
        sc = similar(artist or title, name)
        if sc >= 0.86 or (len(norm(name)) >= 4 and norm(artist or title) == norm(name)):
            if not who or sc > who[1]:
                who = (name, sc)
    scored = []
    for s in lib:
        if title and artist:
            sc = 0.65 * _title_sim(title, s["title"]) + 0.35 * similar(artist, s["artist"])
        elif title:
            sc = max(_title_sim(title, s["title"]),
                     0.97 * _title_sim(title, f"{s['title']} {s['artist']}"),
                     0.97 * _title_sim(title, f"{s['artist']} {s['title']}"))
        else:
            sc = similar(artist, s["artist"]) * 0.8
        scored.append((sc, s))
    scored.sort(key=lambda x: -x[0])
    best = scored[0] if scored else (0, None)
    second = scored[1][0] if len(scored) > 1 else 0
    if best[1] and best[0] >= 0.86 and (best[0] - second >= 0.06 or norm(scored[1][1]["title"]) == norm(best[1]["title"])):
        return {"exact": best[1], "choices": [], "artist": best[1]["artist"]}
    choices = []
    best_title = max((_title_sim(title, s["title"]) for s in lib), default=0) if title else 0
    if who and (not title or artist or best_title < 0.75):  # only an artist: their songs to choose from
        choices = sorted(artists[who[0]], key=lambda s: norm(s["title"]))
        return {"exact": None, "choices": choices[:25], "artist": who[0]}
    seen = set()
    for sc, s in scored[:40]:
        if sc < 0.5 or len(choices) >= 10:
            break
        k = norm(s["title"]) + "|" + norm(s["artist"])
        if k not in seen:
            seen.add(k)
            choices.append(s)
    # the same artist's other songs, when the closest match's artist looks right
    if choices and artist and similar(artist, choices[0]["artist"]) >= 0.8:
        for s in sorted(artists[choices[0]["artist"]], key=lambda s: norm(s["title"])):
            if len(choices) >= 25:
                break
            if s not in choices:
                choices.append(s)
    return {"exact": None, "choices": choices, "artist": choices[0]["artist"] if choices and artist else ""}
