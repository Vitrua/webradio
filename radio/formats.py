"""Daily features, each aired three times a day with the same subject and new content every time:

  pokemon_of_day   PokéAPI: who it is, then size/abilities/habitat, then evolution and rarity; Pokédex entries throughout
  anime_of_day     AniList: anime one day, manga the next; spoiler-free premise, details, then curiosities (Wikipedia)
  popculture       a game, film, cartoon, comic, band, J-pop or K-pop artist (rotating by day), from Wikidata
                   (famous ones) and Wikipedia (what it is, then curiosities, never the plot)
  holo             a hololive member of the day from the Virtual YouTuber Wiki: profile, trivia, latest happenings;
                   plus birthdays and a hololive headline

Subjects are chosen by date, so every airing of the day talks about the same one, and a restart changes nothing.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import aiohttp

from . import speech

log = logging.getLogger("radio.formats")
UA = {"User-Agent": "VitruaRadio/1.0 (personal internet radio; https://vitrua.top)"}
EPOCH = date(2026, 1, 1)

REGIONS = {"generation-i": "Kanto", "generation-ii": "Johto", "generation-iii": "Hoenn", "generation-iv": "Sinnoh",
           "generation-v": "Unova", "generation-vi": "Kalos", "generation-vii": "Alola", "generation-viii": "Galar",
           "generation-ix": "Paldea"}
STAT_NAMES = {"hp": "HP", "attack": "Attack", "defense": "Defense", "special-attack": "Special Attack",
              "special-defense": "Special Defense", "speed": "Speed"}
FORMAT_WORDS = {"TV": "TV series", "TV_SHORT": "short TV series", "MOVIE": "film", "SPECIAL": "special", "OVA": "OVA",
                "ONA": "web series", "MUSIC": "music video", "MANGA": "manga", "NOVEL": "light novel", "ONE_SHOT": "one-shot manga"}
SOURCE_WORDS = {"ORIGINAL": "an original story", "MANGA": "a manga", "LIGHT_NOVEL": "a light novel", "NOVEL": "a novel",
                "VISUAL_NOVEL": "a visual novel", "VIDEO_GAME": "a video game", "WEB_NOVEL": "a web novel",
                "GAME": "a game", "WEB_MANGA": "a web manga"}

# Pop culture categories, one per day in this order. Wikidata classes; min = how famous (Wikipedia languages).
POP_CATEGORIES = [  # one per airing, in this order: screen, games, books, comics, characters, ... (music only once)
    ("film", "a film", "?item wdt:P31 wd:Q11424 .", 60),
    ("game", "a video game", "?item wdt:P31 wd:Q7889 .", 40),
    ("tv", "a TV series", "?item wdt:P31 wd:Q5398426 .", 45),
    ("book", "a book", "VALUES ?cls { wd:Q7725634 wd:Q8261 } ?item wdt:P31 ?cls .", 70),
    ("comic", "a comic", "VALUES ?cls { wd:Q14406742 wd:Q21191134 wd:Q3297186 wd:Q725377 wd:Q1114461 } ?item wdt:P31 ?cls .", 25),
    ("character", "a famous character", "VALUES ?cls { wd:Q188784 wd:Q1569167 wd:Q15773347 wd:Q15711870 } "
                                        "?item wdt:P31 ?cls .", 30),
    ("tabletop", "a tabletop game", "VALUES ?cls { wd:Q1643932 wd:Q131436 } ?item wdt:P31 ?cls .", 15),
    ("filmseries", "a film saga", "?item wdt:P31 wd:Q24856 .", 30),
    ("gameseries", "a video game series", "?item wdt:P31 wd:Q7058673 .", 30),
    ("cartoon", "a cartoon", "?item wdt:P31 wd:Q117467246 .", 20),
    ("bookseries", "a book series", "?item wdt:P31 wd:Q277759 .", 30),
    ("band", "a band", "?item wdt:P31 wd:Q5741069 .", 22),
]

# Wikipedia sections never used for curiosities (spoilers, lists, references).
SKIP_SECTIONS = re.compile(r"plot|synopsis|story|summary|ending|episode|characters?|cast|chapters?|volumes?|track|"
                           r"discography|filmography|members|references|notes|see also|external|further|bibliography|"
                           r"sources|citations|personnel|awards and nominations|accolades|list", re.I)
INTERESTING = re.compile(r"\b(first|only|record|best[- ]selling|most|largest|longest|highest|million|billion|award|won|"
                         r"originally|inspired|named after|nicknamed|based on|famous|iconic|cameo|secret|accidentally|"
                         r"rejected|almost|nearly|unusual|banned|guinness|tribute|reference|easter egg|influenced|"
                         r"popular|sold|grossed|debut|youngest|oldest|fastest|biggest|legendary|cult)\b", re.I)
# Weaker hints of a good story: behind the scenes, how it was made, what it left behind.
STORY = re.compile(r"\b(designed|composed|recorded|filmed|shot on|wrote|written|created|voiced|adapted|parod\w*|homage|"
                   r"remake|sequel|spin-?off|museum|statue|stamp|asteroid|species|festival|fans?|crew|improvis\w*|"
                   r"dubbed|translated|censor\w*|controvers\w*|joke|prank|bet|mistake|delay\w*|scrapped|cut|"
                   r"real-life|true story|travel\w*|replica|exhibit\w*|anniversary|tour)\b", re.I)
# At most THEME_MAX curiosities about the same kind of thing.
THEMES = {
    "money": re.compile(r"\b(grossed|gross|box office|revenue|sales|sold|copies|units|earn\w*|budget|profit\w*|"
                        r"million|billion|dollars?|\$|€|£|¥|chart\w*|certified|platinum|gold)\b|[$€£¥]\s?\d", re.I),
    "awards": re.compile(r"\b(awards?|won|nominat\w*|oscars?|academy|grammy|emmy|prize|honou?r\w*)\b", re.I),
}
THEME_MAX = 2
PER_SECTION = 2



def day_number(d: date) -> int:
    return (d - EPOCH).days


def pick_of_day(items: list, d: date, salt: str):
    """Same item all day; no repeats until the whole list has been used (a fixed shuffled order)."""
    if not items:
        return None
    order = list(range(len(items)))
    random.Random(salt).shuffle(order)
    return items[order[day_number(d) % len(items)]]


def turn_of(rule: dict, when: datetime) -> int:
    """Which airing this is, counting every airing since the start: each one gets its own subject
    (4 airings a day = 4 different Pokémon), and none repeats until the whole list has been used."""
    minute = when.hour * 60 + when.minute
    times = sorted(rule.get("_at") or [])
    if not times:
        return day_number(when.date())
    i = max([k for k, m in enumerate(times) if m <= minute] or [0])
    if minute < times[0]:  # before the day's first airing (e.g. a late-night one belongs to yesterday)
        return day_number(when.date()) * len(times) - 1
    return day_number(when.date()) * len(times) + i


def pick_of_turn(items: list, n: int, salt: str):
    """The n-th pick from a fixed shuffled order: no repeats until the whole list has been used."""
    if not items:
        return None
    order = list(range(len(items)))
    random.Random(salt).shuffle(order)
    return items[order[n % len(items)]]


def airing(rule: dict, when: datetime) -> int:
    """0 for the day's first airing, 2 for its last (which says goodbye until tomorrow), 1 in between,
    however many airings the segment has."""
    minute = when.hour * 60 + when.minute
    times = sorted(rule.get("_at") or [])
    if not times:
        return 0
    i = max([k for k, m in enumerate(times) if m <= minute] or [0])
    return 2 if i == len(times) - 1 else 0 if i == 0 else 1


ABBREV = re.compile(r"\b(No|Nos|St|Mr|Mrs|Ms|Dr|Prof|Jr|Sr|vs|Vol|Ch|Ep|Feat|ft|Inc|Ltd|Co|Mt|U\.S|U\.K|e\.g|i\.e|approx|ca)\.$", re.I)


def unbracket(text: str) -> str:
    """Drop (asides): pronunciations, native spellings, dates, which don't work read aloud."""
    for _ in range(3):
        text = re.sub(r"\s*\([^()]*\)", "", text)
    return re.sub(r"\s+([,.;:!?])", r"\1", text)


def sentences(text: str) -> list[str]:
    text = re.sub(r"\s+", " ", text or "").strip()
    parts = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(])", text)
    out: list[str] = []
    for p in (p.strip() for p in parts):
        if not p:
            continue
        if out and ABBREV.search(out[-1]):
            out[-1] += " " + p  # "No. 1" is not the end of a sentence
        else:
            out.append(p)
    return out


def first_sentences(text: str, n: int = 2, max_chars: int = 380) -> str:
    out = ""
    for s in sentences(text)[:n]:
        if out and len(out) + len(s) > max_chars:
            break
        out = (out + " " + s).strip()
    return out


def clean_wikitext(t: str) -> str:
    """MediaWiki markup -> plain sentences."""
    t = re.sub(r"<ref[^>]*/>", "", t or "")
    t = re.sub(r"<ref[^>]*>.*?</ref>", "", t, flags=re.S)
    t = re.sub(r"<!--.*?-->", "", t, flags=re.S)

    def template(m):
        parts = [p.strip() for p in m.group(1).split("|")]
        name = parts[0].lower()
        if name == "height":
            cm = next((p.split("=", 1)[1] for p in parts[1:] if p.startswith("cm=")), "")
            return f"{cm} centimetres" if cm else ""
        if name in ("w", "wp", "wikipedia", "nihongo", "lang", "ruby"):
            plain = [p for p in parts[1:] if "=" not in p]
            return plain[-1] if plain else ""
        return ""
    for _ in range(6):  # innermost templates first, nested ones on later passes
        new = re.sub(r"\{\{([^{}]*)\}\}", template, t)
        if new == t:
            break
        t = new
    t = re.sub(r"\[\[(?:File|Image|Category):[^\]]*\]\]", "", t, flags=re.I)
    t = re.sub(r"\[\[(?:[^\]|]*\|)?([^\]]*)\]\]", r"\1", t)
    t = re.sub(r"\[https?://\S+\s+([^\]]+)\]", r"\1", t)
    t = re.sub(r"\[https?://\S+\]", "", t)
    t = re.sub(r"'{2,}", "", t)
    t = re.sub(r"<br\s*/?>", ", ", t, flags=re.I)
    t = re.sub(r"<[^>]+>", "", t)
    t = t.replace("&nbsp;", " ").replace("&amp;", "&")
    t = re.sub(r"[ \t]+", " ", t)
    return t.strip()


def wiki_section(wikitext: str, name: str) -> str:
    """Raw text of a == Section == (any level), up to the next heading of the same or higher level."""
    m = re.search(r"^(=+)\s*" + re.escape(name) + r"\s*\1\s*$", wikitext, re.M)
    if not m:
        return ""
    level = len(m.group(1))
    rest = wikitext[m.end():]
    nxt = re.search(r"^={1,%d}[^=].*?=+\s*$" % level, rest, re.M)
    return rest[:nxt.start()] if nxt else rest


def wiki_field(wikitext: str, name: str) -> str:
    m = re.search(r"^\|\s*" + re.escape(name) + r"\s*=\s*(.*)$", wikitext, re.M)
    return clean_wikitext(m.group(1)).strip(" ,") if m else ""


def readable(s: str, max_len: int = 260) -> bool:
    """Short enough to read aloud and free of leftover markup."""
    return (30 <= len(s) <= max_len and "http" not in s
            and s.count("(") == s.count(")") and s.count('"') % 2 == 0
            and not re.search(r"[{}\[\]|=]", s) and not re.search(r"[\u3040-\u30ff\u4e00-\u9fff\uac00-\ud7af]", s))


class Features:
    def __init__(self, cfg, sources, data_dir: str):
        self.cfg = cfg
        self.sources = sources
        self.data_dir = data_dir
        self.cache_file = Path(data_dir) / "features-cache.json"
        self._mem: dict[str, tuple[float, object]] = {}
        self._session: aiohttp.ClientSession | None = None
        self.nav = None   # the Navidrome client: the song quiz uses the library and the lyrics
        self.quiz: dict | None = None  # the last guessing game written: answers and which lines are clues
        self.pron = None
        try:
            self._disk = json.loads(self.cache_file.read_text())
        except Exception:
            self._disk = {}

    def _s(self) -> aiohttp.ClientSession:
        if self._session is None:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60), headers=UA)
        return self._session

    async def close(self):
        if self._session:
            await self._session.close()

    def _note_quiz(self, corner: str, answers: list[str], answer: str, q: list[str], n: int, parts: bool = False) -> None:
        """Remember the guessing game just written (for the Discord quiz): q is what _quiz returned."""
        reveal = q[-2] if q[-1] == RESULTS else q[-1]
        self.quiz = {"corner": corner, "answers": [x for x in answers if x], "answer": answer,
                     "clues": q[1:1 + n], "reveal": reveal, "parts": parts}

    async def _get(self, url: str, **params) -> dict:
        async with self._s().get(url, params=params or None) as r:
            r.raise_for_status()
            return await r.json(content_type=None)

    async def _post(self, url: str, body: dict) -> dict:
        async with self._s().post(url, json=body) as r:
            r.raise_for_status()
            return await r.json(content_type=None)

    async def _cached(self, key: str, ttl: float, fetch, disk: bool = False):
        hit = self._mem.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        if disk and key in self._disk and time.time() - self._disk[key][0] < ttl:
            self._mem[key] = tuple(self._disk[key])
            return self._disk[key][1]
        value = await fetch()
        self._mem[key] = (time.time(), value)
        if disk:
            self._disk[key] = [time.time(), value]
            try:
                self.cache_file.write_text(json.dumps(self._disk))
            except Exception as e:
                log.warning("couldn't save the features cache: %s", e)
        return value

    # ---- Wikipedia helpers (shared) ------------------------------------
    async def wiki_article(self, title: str) -> dict:
        """{'title', 'lead', 'sections': {name: text}} from the plain-text extract of an English Wikipedia page."""
        async def fetch():
            d = await self._get("https://en.wikipedia.org/w/api.php", action="query", prop="extracts", explaintext="1",
                                exsectionformat="wiki", redirects="1", titles=title, format="json")
            page = next(iter(d.get("query", {}).get("pages", {}).values()), {})
            text = page.get("extract") or ""
            parts = re.split(r"\n(={2,})\s*(.*?)\s*\1\n", "\n" + text)
            out = {"title": page.get("title", title), "lead": parts[0].strip(), "sections": {}}
            current = ""
            for i in range(1, len(parts) - 2, 3):
                level, name, body = parts[i], parts[i + 1], parts[i + 2]
                if len(level) == 2:
                    current = name
                key = name if len(level) == 2 else f"{current} / {name}"
                out["sections"][key] = body.strip()
            return out
        return await self._cached(f"wiki:{title}", 86400, fetch)

    @staticmethod
    def curiosities(article: dict, limit: int = 6) -> list[str]:
        """Interesting, short, spoiler-free sentences from outside the plot/cast/list sections.

        Spread across the article: at most two per top-level section (production, reception,
        legacy...), the best of every section first, and only a couple about money or sales,
        so a box-office-heavy article doesn't turn into six revenue facts."""
        by_section: dict[str, list[tuple[float, int, str]]] = {}
        order = 0
        for name, body in article.get("sections", {}).items():
            if SKIP_SECTIONS.search(name):
                continue
            top = name.split(" / ")[0]
            for s in sentences(unbracket(body)):
                if not readable(s, 240):
                    continue
                score = (len(INTERESTING.findall(s)) + 0.5 * min(2, len(STORY.findall(s)))
                         + (0.5 if re.search(r"\d", s) else 0) - (0.5 if THEMES["money"].search(s) else 0))
                if score >= 1:
                    order += 1
                    by_section.setdefault(top, []).append((score, order, s))
        for found in by_section.values():
            found.sort(key=lambda x: (-x[0], x[1]))
        out, seen, theme = [], set(), {}

        def allowed(s: str) -> bool:
            return s[:40] not in seen and all(theme.get(k, 0) < THEME_MAX for k, rx in THEMES.items() if rx.search(s))

        # rounds: every section gives its best allowed sentence, best sections first; then a second round
        for _ in range(PER_SECTION):
            picks = []
            for top, found in by_section.items():
                best = next((x for x in found if allowed(x[2])), None)
                if best:
                    picks.append((best, top))
            picks.sort(key=lambda p: (-p[0][0], p[0][1]))
            for (score, _, s), top in picks:
                if not allowed(s):  # an earlier pick in this round used up its theme
                    continue
                seen.add(s[:40])
                for k, rx in THEMES.items():
                    if rx.search(s):
                        theme[k] = theme.get(k, 0) + 1
                by_section[top] = [x for x in by_section[top] if x[2] != s]
                out.append(s)
                if len(out) >= limit:
                    return out
        return out

    async def wiki_search(self, query: str, must_contain: str) -> str:
        d = await self._get("https://en.wikipedia.org/w/api.php", action="query", list="search",
                            srsearch=query, srlimit="5", format="json")
        want = set(re.findall(r"[a-z0-9]+", must_contain.lower()))
        for hit in d.get("query", {}).get("search", []):
            words = set(re.findall(r"[a-z0-9]+", hit["title"].lower()))
            if want and len(want & words) >= max(1, len(want) // 2):
                return hit["title"]
        return ""

    # ---- Pokémon of the day ---------------------------------------------
    async def pokemon_data(self, turn: int) -> dict:
        async def fetch():
            count = (await self._get("https://pokeapi.co/api/v2/pokemon-species", limit="1")).get("count", 1025)
            n = pick_of_turn(list(range(1, count + 1)), turn, "pokemon")
            sp = await self._get(f"https://pokeapi.co/api/v2/pokemon-species/{n}")
            pk = await self._get(f"https://pokeapi.co/api/v2/pokemon/{n}")
            chain = await self._get(sp["evolution_chain"]["url"]) if sp.get("evolution_chain") else {}
            names = {x["language"]["name"]: x["name"] for x in sp.get("names", [])}
            pretty = lambda s: s.replace("-", " ").title()  # noqa: E731
            entries, seen = [], set()
            for f in sp.get("flavor_text_entries", []):
                if f["language"]["name"] != "en":
                    continue
                t = re.sub(r"­\s*", "", f["flavor_text"])
                t = re.sub(r"\s+", " ", t).replace("POKéMON", "Pokémon").replace("POKé BALL", "Poké Ball").strip()
                t = re.sub(r"\b([A-Z]{3,})\b", lambda m: m.group(1).title(), t)  # old games wrote names in CAPS
                if t.lower() not in seen:
                    seen.add(t.lower())
                    entries.append(t)
            random.Random(f"entries-{turn}").shuffle(entries)
            prev = sp.get("evolves_from_species") or {}
            nxt: list[str] = []

            def walk(node):
                if node["species"]["name"] == sp["name"]:
                    nxt.extend(pretty(c["species"]["name"]) for c in node.get("evolves_to", []))
                for c in node.get("evolves_to", []):
                    walk(c)
            if chain.get("chain"):
                walk(chain["chain"])
            stats = {s["stat"]["name"]: s["base_stat"] for s in pk.get("stats", [])}
            best = max(stats, key=stats.get) if stats else ""
            return {
                "number": n, "name": names.get("en") or pretty(sp["name"]),
                "japanese": names.get("roomaji") or names.get("ja-Hrkt") or "",
                "genus": next((g["genus"] for g in sp.get("genera", []) if g["language"]["name"] == "en"), ""),
                "types": [t["type"]["name"] for t in pk.get("types", [])],
                "region": REGIONS.get(sp.get("generation", {}).get("name", ""), ""),
                "height": pk.get("height", 0) / 10, "weight": pk.get("weight", 0) / 10,
                "abilities": [pretty(a["ability"]["name"]) for a in pk.get("abilities", []) if not a["is_hidden"]],
                "hidden": [pretty(a["ability"]["name"]) for a in pk.get("abilities", []) if a["is_hidden"]],
                "habitat": (sp.get("habitat") or {}).get("name", "").replace("-", " "),
                "legendary": sp.get("is_legendary"), "mythical": sp.get("is_mythical"), "baby": sp.get("is_baby"),
                "capture_rate": sp.get("capture_rate"), "prev": pretty(prev["name"]) if prev else "", "next": nxt,
                "best_stat": STAT_NAMES.get(best, best), "best_value": stats.get(best, 0), "entries": entries,
                "facts": await self._pokemon_facts(names.get("en") or pretty(sp["name"])),
            }
        return await self._cached(f"pokemon3:{turn}", 2 * 86400, fetch, disk=True)

    async def _pokemon_facts(self, name: str) -> list[str]:
        """Design, history and trivia from the Pokémon's own Wikipedia article, when it has one."""
        try:
            title = await self.wiki_search(f"{name} Pokémon species", name)
            if not title or name.lower() not in title.lower() or title.lower().startswith("list of"):
                return []
            art = await self.wiki_article(title)
            facts = [f for f in self.curiosities(art, 6) if name.lower() in f.lower() or f.lower().startswith(("it ", "its ", "the "))]
            lead = [x for x in sentences(unbracket(art["lead"]))[1:4] if readable(x, 240)]
            return (lead[:1] + facts)[:5]
        except Exception as e:
            log.info("pokemon facts for %s: %s", name, e)
            return []

    async def pokemon(self, P, when: datetime, part: int, ctx: dict, turn: int | None = None) -> list[str]:
        """A guessing game first (three clues, vague to revealing), then the whole story."""
        p = await self.pokemon_data(day_number(when.date()) if turn is None else turn)
        a = {**ctx, "name": p["name"], "number": _num(p["number"]), "genus": p["genus"] or "Pokémon",
             "types": _and([t.title() for t in p["types"]]), "region": p["region"]}
        a["a_types"] = ("an " if a["types"][:1] in "AEIOU" else "a ") + a["types"]
        entries = list(p["entries"] or [])
        hide = [p["name"], p.get("japanese") or ""]
        size = {"height": _measure(p["height"], "metre"), "weight": _measure(p["weight"], "kilogram")}
        # ---- the clues
        c1 = P.pick("clue_pkm_type" if p["region"] else "clue_pkm_type_noregion", **a)
        middle = [("size", lambda: P.pick("clue_pkm_size", **size, **a))]
        if p["abilities"]:
            middle.append(("abilities", lambda: P.pick("clue_pkm_ability", abilities=_and(p["abilities"]), **a)))
        if p["habitat"]:
            middle.append(("habitat", lambda: P.pick("clue_pkm_habitat", habitat=p["habitat"], **a)))
        masked = [m for m in (_mask(e.rstrip("."), hide, "this Pokémon") for e in entries[:3]) if m]
        if masked:
            middle.append(("entry", lambda: _clue(P, "clue_pkm_entry", "entry", masked[0], a)))
        if len(masked) > 1:
            middle.append(("entry2", lambda: _clue(P, "clue_pkm_entry", "entry", masked[1], a)))
        strong = []
        if p["genus"]:
            strong.append(("genus", lambda: P.pick("clue_pkm_genus", **a)))
        if p["prev"]:
            strong.append(("prev", lambda: P.pick("clue_pkm_prev", prev=p["prev"], **a)))
        if p["next"]:
            strong.append(("next", lambda: P.pick("clue_pkm_next", next=_or(p["next"]), **a)))
        if masked:
            strong.append(("entry", lambda: _clue(P, "clue_pkm_entry", "entry", masked[0], a)))
        rest, used = _choose([middle, strong], [2, 1])
        clues = [c1] + rest
        told = [masked[0]] if "entry" in used else []
        told += [masked[1]] if "entry2" in used else []
        if told:  # don't read the same Pokédex entry twice
            entries = [e for e in entries if _mask(e.rstrip("."), hide, "this Pokémon") not in told] or entries
        q = _quiz(P, "pokemon", clues, a)
        self._note_quiz("Pokémon", [p["name"], p.get("japanese") or ""], p["name"], q, len(clues))
        self.quiz["types"] = list(p["types"])  # for type puns after the reveal
        out = [P.pick("pokemon_title", **a)] + q
        # ---- the story
        out.append(P.pick("pokemon_intro" if p["region"] else "pokemon_intro_short", **a))
        if p["legendary"] or p["mythical"]:
            out.append(P.pick("pokemon_mythical" if p["mythical"] else "pokemon_legendary", **a))
        if entries:
            out.append(P.pick("pokemon_entry", entry=entries[0].rstrip("."), **a))
        if "size" not in used:
            out.append(P.pick("pokemon_size", **size, **a))
        if p["abilities"] and "abilities" not in used:
            line = P.pick("pokemon_abilities", abilities=_and(p["abilities"]), **a)
            if p["hidden"]:
                line += " " + P.pick("pokemon_hidden", hidden=_and(p["hidden"]), **a)
            out.append(line)
        elif p["hidden"]:
            out.append(P.pick("pokemon_hidden", hidden=_and(p["hidden"]), **a))
        if p["habitat"] and "habitat" not in used:
            out.append(P.pick("pokemon_habitat", habitat=p["habitat"], **a))
        if p["prev"] and "prev" not in used:
            out.append(P.pick("pokemon_evolves_from", prev=p["prev"], **a))
        if p["next"] and "next" not in used:
            out.append(P.pick("pokemon_evolves_into", next=_or(p["next"]), **a))
        if not p["prev"] and not p["next"]:
            out.append(P.pick("pokemon_no_evolution", **a))
        if p["best_stat"]:
            out.append(P.pick("pokemon_stat", stat=p["best_stat"], value=_num(p["best_value"]), **a))
        if p["capture_rate"] is not None and p["capture_rate"] <= 10:
            out.append(P.pick("pokemon_rare", **a))
        if p["japanese"] and p["japanese"].lower() != p["name"].lower() and p["japanese"].isascii():
            out.append(P.pick("pokemon_japanese", japanese=p["japanese"], **a))
        facts = p.get("facts") or []
        for e in entries[1:1 + max(1, 4 - len(facts))]:
            out.append(P.pick("pokemon_entry_more", entry=e.rstrip("."), **a))
        out += _facts(P, facts, "pokemon_curiosity", a)
        out.append(P.pick("pokemon_outro" if part == 2 else "pokemon_close", **a))
        return out

    # ---- Anime / manga of the day ---------------------------------------
    async def anime_data(self, turn: int) -> dict:
        kind = "ANIME" if turn % 2 == 0 else "MANGA"  # anime and manga take turns

        async def fetch():
            idx = pick_of_turn(list(range(600)), turn // 2, f"anilist-{kind}")
            query = """query ($page:Int,$type:MediaType){ Page(page:$page, perPage:50){ media(type:$type,
              sort:POPULARITY_DESC, isAdult:false, genre_not_in:["Ecchi","Hentai"]){ id title{romaji english}
              format episodes chapters volumes status startDate{year} source genres averageScore popularity
              studios(isMain:true){nodes{name}} staff(perPage:6, sort:RELEVANCE){edges{role node{name{full}}}}
              tags{name rank isGeneralSpoiler isMediaSpoiler isAdult} description(asHtml:false) } } }"""
            data = await self._post("https://graphql.anilist.co",
                                    {"query": query, "variables": {"page": idx // 50 + 1, "type": kind}})
            media = data["data"]["Page"]["media"]
            m = media[idx % 50] if len(media) > idx % 50 else media[0]
            title = m["title"].get("english") or m["title"]["romaji"]
            desc = m.get("description") or ""
            desc = re.sub(r"~!.*?!~", "", desc, flags=re.S)  # AniList's own spoiler markup
            desc = re.sub(r"\(Source:[^)]*\)|\[Written by[^\]]*\]|Note:.*", "", desc, flags=re.S)
            desc = re.sub(r"<br\s*/?>", "\n", desc)
            desc = re.sub(r"<[^>]+>", "", desc)
            first_para = next((x.strip() for x in desc.split("\n") if len(x.strip()) > 40), desc.strip())
            maker = ""
            for e in (m.get("staff") or {}).get("edges", []):
                if re.search(r"original creator|story|^original", e["role"], re.I):
                    maker = e["node"]["name"]["full"]
                    break
            tags = [t["name"] for t in m.get("tags", []) if t["rank"] >= 60 and not t["isGeneralSpoiler"]
                    and not t["isMediaSpoiler"] and not t.get("isAdult")][:3]
            wiki = await self.wiki_search(f'"{title}" {"anime" if kind == "ANIME" else "manga"}', title)
            facts = self.curiosities(await self.wiki_article(wiki), 6) if wiki else []
            return {"kind": kind, "title": title, "titles": [t for t in (m["title"].get("english"), m["title"].get("romaji")) if t],
                    "synopsis": first_sentences(unbracket(first_para), 4, 560),
                    "format": FORMAT_WORDS.get(m.get("format") or "", "series"), "year": (m.get("startDate") or {}).get("year"),
                    "episodes": m.get("episodes"), "chapters": m.get("chapters"), "volumes": m.get("volumes"),
                    "studio": ((m.get("studios") or {}).get("nodes") or [{}])[0].get("name", ""), "maker": maker,
                    "source": SOURCE_WORDS.get(m.get("source") or "", ""), "genres": m.get("genres") or [],
                    "tags": tags, "score": m.get("averageScore"), "status": m.get("status"), "facts": facts}
        return await self._cached(f"anime3:{turn}", 2 * 86400, fetch, disk=True)

    async def anime(self, P, when: datetime, part: int, ctx: dict, turn: int | None = None) -> list[str]:
        """A guessing game first (three clues, vague to revealing), then the whole story."""
        x = await self.anime_data(day_number(when.date()) if turn is None else turn)
        kw = "anime" if x["kind"] == "ANIME" else "manga"
        a = {**ctx, "title": x["title"], "kind": kw, "format": x["format"], "year": speech.year(x["year"]) if x["year"] else "",
             "genres": _and([g.lower() for g in x["genres"][:3]])}
        a["a_format"] = ("an " if a["format"][:1].lower() in "aeiou" else "a ") + a["format"]
        hide = [x["title"]]
        it = "this manga" if kw == "manga" else "this show"
        facts = list(x["facts"])
        # ---- the clues
        c1 = P.pick("clue_anime_basic" if x["year"] and x["genres"] else "clue_anime_basic_short", **a)
        middle = []
        if x["tags"]:
            middle.append(("tags", lambda: P.pick("clue_anime_tags", tags=_and([t.lower() for t in x["tags"]]), **a)))
        if kw == "anime" and x["studio"]:
            count = f"{_num(x['episodes'])} episodes" if x["episodes"] and x["episodes"] > 1 else ""
            middle.append(("studio", lambda: P.pick("clue_anime_studio_eps" if count else "clue_anime_studio",
                                                    studio=x["studio"], episodes=count, **a)))
        if x["score"]:
            middle.append(("score", lambda: P.pick("clue_anime_score", score=_num(x["score"]), **a)))
        mfacts = [(f, m) for f, m in ((f, _mask(f.rstrip("."), hide, it)) for f in facts) if m]
        for i, (f, m) in enumerate(mfacts[:2]):
            middle.append((f"fact{i}", lambda m=m: _clue(P, "clue_fact", "fact", m, a)))
        strong = []
        syn = _mask(first_sentences(x["synopsis"] or "", 1, 260).rstrip("."), hide, it) if x["synopsis"] else None
        if syn:
            strong.append(("synopsis", lambda: _clue(P, "clue_anime_synopsis", "synopsis", syn, a)))
        if kw == "manga" and x["maker"]:
            strong.append(("maker", lambda: P.pick("clue_manga_author", author=x["maker"], **a)))
        rest, used = _choose([middle, strong], [2, 1])
        clues = [c1] + rest
        told = {mfacts[int(k[4:])][0] for k in used if k.startswith("fact")}
        facts = [f for f in facts if f not in told]
        q = _quiz(P, "anime", clues, a)
        self._note_quiz(kw, [x["title"]] + list(x.get("titles") or []), x["title"], q, len(clues))
        out = [P.pick(f"{kw}_title", **a)] + q
        # ---- the story
        out.append(P.pick("anime_intro" if x["year"] else "anime_intro_short", **a))
        if x["synopsis"]:
            out.append(P.pick("anime_synopsis", synopsis=x["synopsis"].rstrip("."), **a))
        if kw == "anime" and x["studio"] and "studio" not in used:
            count = f"{_num(x['episodes'])} episodes" if x["episodes"] and x["episodes"] > 1 else ""
            out.append(P.pick("anime_studio" if not count else "anime_studio_eps", studio=x["studio"], episodes=count, **a))
        elif kw == "manga" and x["maker"] and "maker" not in used:
            out.append(P.pick("manga_author", author=x["maker"], **a))
        if x["source"] and kw == "anime":
            key = "anime_original" if x["source"] == SOURCE_WORDS["ORIGINAL"] else "anime_source"
            out.append(P.pick(key, source=x["source"], **a))
        if x["tags"] and "tags" not in used:
            out.append(P.pick("anime_tags", tags=_and([t.lower() for t in x["tags"]]), **a))
        if x["score"] and "score" not in used:
            out.append(P.pick("anime_score", score=_num(x["score"]), **a))
        out += _facts(P, facts, "anime_curiosity", a)
        if not facts:
            out.append(P.pick("anime_recap", **a))
        out.append(P.pick("anime_recommend", **a))
        out.append(P.pick("anime_outro" if part == 2 else "anime_close", **a))
        return out

    # ---- Pop culture corner ---------------------------------------------
    async def pop_list(self, cat: tuple) -> list[str]:
        key, _, where, minimum = cat

        async def fetch():
            q = (f"SELECT DISTINCT ?article ?links WHERE {{ {where} ?item wikibase:sitelinks ?links . "
                 f"FILTER(?links >= {minimum}) ?article schema:about ?item ; schema:isPartOf <https://en.wikipedia.org/> . }} "
                 f"ORDER BY DESC(?links) LIMIT 150")
            d = await self._get("https://query.wikidata.org/sparql", query=q, format="json")
            titles = []
            for b in d["results"]["bindings"]:
                t = b["article"]["value"].split("/wiki/", 1)[1]
                titles.append(re.sub(r"%([0-9A-F]{2})", lambda m: bytes.fromhex(m.group(1)).decode("latin-1"), t)
                              .encode("latin-1").decode("utf-8", "replace").replace("_", " "))
            return titles
        return await self._cached(f"pop:{key}", 7 * 86400, fetch, disk=True)

    async def pop_data(self, turn: int) -> dict:
        n = len(POP_CATEGORIES)

        async def fetch():
            # this airing's category; if its list can't be read, the next one
            for k in range(n):
                cat = POP_CATEGORIES[(turn + k) % n]
                try:
                    titles = await self.pop_list(cat)
                except Exception as e:
                    log.info("pop culture list %s: %s", cat[0], e)
                    titles = []
                if len(titles) >= 10:
                    break
            else:
                raise RuntimeError("no pop culture list could be read")
            title = pick_of_turn(titles, turn // n, f"pop-{cat[0]}")
            art = await self.wiki_article(title)
            lead = first_sentences(unbracket(art["lead"]), 4, 620)
            return {"category": cat[1], "title": re.sub(r"\s*\(.*\)$", "", art["title"]),
                    "summary": lead, "facts": self.curiosities(art, 7)}
        return await self._cached(f"pop4:{turn}", 2 * 86400, fetch, disk=True)

    async def popculture(self, P, when: datetime, part: int, ctx: dict, turn: int | None = None) -> list[str]:
        """A guessing game first (three clues, vague to revealing), then the whole story."""
        x = await self.pop_data(day_number(when.date()) if turn is None else turn)
        a = {**ctx, "title": x["title"], "category": x["category"]}
        hide = [x["title"]]
        it = "this " + re.sub(r"^an? ", "", x["category"])
        facts = list(x["facts"])
        masked = [(f, m) for f, m in ((f, _mask(f.rstrip("."), hide, it)) for f in facts) if m]
        summary = _mask(first_sentences(x["summary"] or "", 1, 300).rstrip("."), hide, it) if x["summary"] else None
        middle = [(f"fact{i}", lambda m=m: _clue(P, "clue_fact", "fact", m, a)) for i, (f, m) in enumerate(masked[:4])]
        strong = [("summary", lambda: _clue(P, "clue_pop_summary", "summary", summary, a))] if summary else []
        rest, keys = _choose([middle, strong], [2, 1])
        clues = [P.pick("clue_pop_category", **a)] + rest
        used = [masked[int(k[4:])][0] for k in keys if k.startswith("fact")]
        if "summary" not in keys:
            summary = None
        q = _quiz(P, "pop", clues, a)
        self._note_quiz("pop culture", [x["title"]], x["title"], q, len(clues))
        out = [P.pick("pop_title", **a)] + q
        out.append(P.pick("pop_intro", **a))
        rest = x["summary"] or ""
        if summary:  # its first sentence was the last clue: go on from there
            rest = " ".join(sentences(rest)[1:])
        if rest:
            out.append(P.pick("pop_summary", summary=rest.rstrip("."), **a))
        out += _facts(P, [f for f in facts if f not in used], "pop_curiosity", a)
        out.append(P.pick("pop_outro" if part == 2 else "pop_close", **a))
        return out

    # ---- Holo corner ------------------------------------------------------
    async def holo_members(self) -> list[dict]:
        """Current hololive members with their profile, read from the Virtual YouTuber Wiki. Cached a week."""
        base = "https://virtualyoutuber.fandom.com/api.php"

        async def fetch():
            titles, cont = [], {}
            while True:
                d = await self._get(base, action="query", generator="categorymembers", gcmtitle="Category:Hololive",
                                    gcmnamespace="0", gcmlimit="100", prop="categories", cllimit="max", format="json", **cont)
                for p in d.get("query", {}).get("pages", {}).values():
                    cats = {c["title"].split(":", 1)[1] for c in p.get("categories", [])}
                    if ("Hololive" in cats and "Female" in cats and "Retired" not in cats
                            and any(c.startswith("Debuted in") for c in cats)):
                        titles.append(p["title"])
                if "continue" not in d:
                    break
                cont = {k: v for k, v in d["continue"].items()}
            members = []
            year = str(datetime.now().year)
            for t in sorted(set(titles)):
                try:
                    wt = (await self._get(base, action="parse", page=t, prop="wikitext", format="json"))["parse"]["wikitext"]["*"]
                except Exception as e:
                    log.info("holo profile %s: %s", t, e)
                    continue
                profile = clean_wikitext(wiki_section(wt, "Profile"))
                profile = re.sub(r'^"[^"]*"\s*', "", profile).strip()  # the greeting quote
                trivia = [clean_wikitext(m) for m in re.findall(r"^\*(?!\*)\s*(.+)$", wiki_section(wt, "Trivia"), re.M)]
                events = [clean_wikitext(x) for x in re.split(r"\n\s*\n", wiki_section(wt, year)) if x.strip()]
                members.append({
                    "name": t, "birthday": wiki_field(wt, "birthday"), "fans": wiki_field(wt, "fan_name"),
                    "debut": re.sub(r"^[A-Za-z]+:\s*", "", wiki_field(wt, "debut_date")),
                    "profile": first_sentences(profile, 2, 300),
                    "personality": first_sentences(unbracket(clean_wikitext(wiki_section(wt, "Personality"))), 2, 320),
                    "trivia": [first_sentences(unbracket(x), 2, 260) for x in trivia],
                    "events": [first_sentences(unbracket(x), 2, 280) for x in events],
                })
                await asyncio.sleep(0.3)  # be gentle with the wiki
            return members
        return await self._cached("holo:members", 7 * 86400, fetch, disk=True)

    async def holo(self, P, when: datetime, part: int, ctx: dict, item: dict, turn: int | None = None) -> list[str]:
        """A guessing game first (three clues, vague to revealing), then the whole story."""
        members = await self.holo_members()
        if not members:
            return []
        today = f"{when.day} {when.strftime('%B')}"
        born_today = [m["name"] for m in members if m["birthday"].strip().lower() == today.lower()]
        turn = day_number(when.date()) if turn is None else turn
        m = pick_of_turn(members, turn, "holomem")
        a = {**ctx, "name": m["name"]}
        good = lambda xs: [x for x in xs if x and readable(x, 300)]  # noqa: E731
        hide = [m["name"]]
        trivia = good(m["trivia"])
        random.Random(f"trivia-{turn}").shuffle(trivia)
        # ---- the clues
        weak, middle, strong = [], [], []
        if m["debut"]:
            weak.append(("debut", lambda: P.pick("clue_holo_debut", debut=_date_words(m["debut"]), **a)))
        if m["birthday"]:
            weak.append(("birthday", lambda: P.pick("clue_holo_birthday", birthday=m["birthday"], **a)))
        pers = _mask(m["personality"].rstrip("."), hide, "she") if m["personality"] and readable(m["personality"], 340) else None
        if pers:
            middle.append(("personality", lambda: _clue(P, "clue_holo_personality", "text", pers, a)))
        mtriv = [(t, mm) for t, mm in ((t, _mask(t.rstrip("."), hide, "she")) for t in trivia) if mm]
        for i, (t, mm) in enumerate(mtriv[:2]):
            middle.append((f"trivia{i}", lambda mm=mm: _clue(P, "clue_holo_fact", "fact", mm, a)))
        prof = _mask(m["profile"].rstrip("."), hide, "she") if m["profile"] and readable(m["profile"], 300) else None
        if prof:
            strong.append(("profile", lambda: _clue(P, "clue_holo_profile", "profile", prof, a)))
        fans = re.sub(r"\s*\(.*?\)", "", m["fans"]) if m["fans"] else ""
        if fans and _mask(fans, hide, "") == fans:
            strong.append(("fans", lambda: P.pick("clue_holo_fans", fans=fans, **a)))
        clues, used = _choose([weak, middle, strong], [1, 2, 1])
        told = {mtriv[int(k[6:])][0] for k in used if k.startswith("trivia")}
        trivia = [t for t in trivia if t not in told]
        out = [P.pick("holo_title", **a)]
        if born_today:
            out.append(P.pick("holo_birthday_today", who=_and(born_today), **a))
        if len(clues) >= 2:
            q = _quiz(P, "holo", clues, a)
            self._note_quiz("hololive", [m["name"]], m["name"], q, len(clues), parts=True)
            out += q
        # ---- the story
        out.append(P.pick("holo_member", **a))
        if m["profile"] and readable(m["profile"], 300) and "profile" not in used:
            out.append(P.pick("holo_profile", profile=m["profile"].rstrip("."), **a))
        if m["personality"] and readable(m["personality"], 340) and "personality" not in used:
            out.append(P.pick("holo_personality", text=m["personality"].rstrip("."), **a))
        if m["debut"] and "debut" not in used:
            out.append(P.pick("holo_debut", debut=_date_words(m["debut"]), **a))
        if m["fans"] and "fans" not in used:
            out.append(P.pick("holo_fans", fans=re.sub(r"\s*\(.*?\)", "", m["fans"]), **a))
        if m["birthday"] and "birthday" not in used:
            out.append(P.pick("holo_birthday_info", birthday=m["birthday"], **a))
        out += _facts(P, trivia[:4], "holo_trivia", a)
        events = good(m["events"])[-3:]
        out += [P.pick("holo_event", event=e.rstrip("."), **a) for e in events]
        feeds = (self.cfg["feeds"].get(item.get("feed", "hololive")) or {}).get("feeds")
        if feeds and self.sources:
            heads = await self.sources.headlines(feeds, 2, {}, 72)
            for h in heads:
                out.append(P.pick("holo_news", headline=speech.clean(h["title"]).rstrip("."), **a))
        out.append(P.pick("holo_outro" if part == 2 else "holo_close", **a))
        return out


    # ---- Song corner --------------------------------------------------------
    MUSIC_WORDS = re.compile(r"\b(singer|songwriter|band|musician|rapper|group|duo|trio|composer|dj|producer|"
                             r"vocalist|guitarist|pianist|idol|musical|artist|unit|orchestra|ensemble)\b", re.I)

    async def song_info(self, song: dict) -> dict:
        """What Wikipedia knows about a song and its artist (cached a month per song)."""
        title, artist = speech.song_title(song["title"]), song["artist"]

        async def fetch():
            out = {"article": "", "lead": [], "facts": [], "artist_lead": "", "artist_facts": []}
            try:
                hit = await self.wiki_search(f'"{title}" {artist} song', title)
                if hit and _norm(re.sub(r"\s*\(.*\)$", "", hit)) == _norm(title):
                    art = await self.wiki_article(hit)
                    lead = art["lead"]
                    if any(w in lead.lower() for w in _name_words(artist)):  # the right song, not a namesake
                        out["article"] = hit
                        out["lead"] = [x for x in sentences(unbracket(lead))[:4] if readable(x, 280)]
                        out["facts"] = self.curiosities(art, 6)
            except Exception as e:
                log.info("song article for %s: %s", title, e)
            try:
                hit = await self.wiki_search(f"{artist} music", artist)
                if hit:
                    art = await self.wiki_article(hit)
                    first = (sentences(unbracket(art["lead"])) or [""])[0]
                    if self.MUSIC_WORDS.search(first) and any(w in first.lower() for w in _name_words(artist)):
                        out["artist_lead"] = first if readable(first, 300) else ""
                        out["artist_facts"] = self.curiosities(art, 3)
            except Exception as e:
                log.info("artist article for %s: %s", artist, e)
            return out
        return await self._cached(f"song:{song['id']}", 30 * 86400, fetch, disk=True)

    async def artist_profile(self, artist: str) -> dict:
        """Who the artist is, from MusicBrainz: person or group, where from, since when, tags.
        Cached a month; {} when unknown."""
        async def fetch():
            d = await self._get("https://musicbrainz.org/ws/2/artist/", query=f'artist:"{artist}"', fmt="json", limit="5")
            for x in d.get("artists") or []:
                if int(x.get("score") or 0) < 90:
                    continue
                names = {_norm(x.get("name", "")), _norm(x.get("sort-name", ""))}
                names |= {_norm(al.get("name", "")) for al in x.get("aliases") or []}
                if _norm(artist) not in names:
                    continue
                tags = sorted(x.get("tags") or [], key=lambda t: -int(t.get("count") or 0))
                area = (x.get("area") or {}).get("name") or (x.get("begin-area") or {}).get("name") or ""
                return {"type": x.get("type") or "", "gender": x.get("gender") or "", "area": area,
                        "begin": ((x.get("life-span") or {}).get("begin") or "")[:4],
                        "ended": bool((x.get("life-span") or {}).get("ended")),
                        "tags": [t["name"] for t in tags if t.get("name")][:4],
                        "about": x.get("disambiguation") or ""}
            return {}
        try:
            return await self._cached(f"mbartist:{_norm(artist)}", 30 * 86400, fetch, disk=True)
        except Exception as e:
            log.info("musicbrainz for %s: %s", artist, e)
            return {}

    async def _library_clues(self, song: dict, title: str) -> dict:
        """What the library says: how many songs by this artist, and another one of theirs."""
        if not self.nav:
            return {}
        try:
            lib = await self.nav.library()
        except Exception as e:
            log.info("library for the song quiz: %s", e)
            return {}
        artist = _norm(song["artist"])
        mine = [x for x in lib if _norm(x.get("artist", "")) == artist]
        others = sorted({speech.song_title(x.get("title", "")) for x in mine
                         if _norm(speech.song_title(x.get("title", ""))) != _norm(title)
                         and _mask(speech.song_title(x.get("title", "")), [title], "") is not None
                         and readable(speech.song_title(x.get("title", "")), 60)})
        albums = {x.get("album") for x in mine if x.get("album")}
        return {"count": len(mine), "others": others, "albums": len(albums)}

    async def _lyric_line(self, song: dict, title: str) -> str:
        """One line from the middle of the lyrics that doesn't give the title or the artist away."""
        if not self.nav:
            return ""
        try:
            ly = await self.nav.lyrics(song)
        except Exception:
            return ""
        lines = [re.sub(r"\s+", " ", x["text"]).strip() for x in (ly or {}).get("lines", [])]
        good = [x for x in lines if 18 <= len(x) <= 90 and not re.search(r"[\[\]{}<>]|^\(|:$", x)
                and _mask(x, [title, song["artist"]], "") is not None]
        if not good:
            return ""
        middle = good[len(good) // 4: max(len(good) // 4 + 1, 3 * len(good) // 4)]
        return random.choice(middle or good).rstrip(",;.")

    async def song_story(self, P, song: dict, ctx: dict) -> list[str]:
        """Guess the song first (several clues, vague to revealing, some of them little stories, then
        a five-second sample), the reveal, its story, then the song."""
        info = await self.song_info(song)
        year = int(song.get("year") or 0)
        album = (song.get("album") or "").strip()
        if album.lower() in (song["title"].lower(), song["artist"].lower()) or re.search(r"unknown|^\[", album, re.I):
            album = ""
        genre = re.split(r"[;/,|]", song.get("genre") or "")[0].strip()
        title = speech.song_title(song["title"])
        pron = getattr(self, "pron", None)
        said_title = pron.title(song, title) if pron else title
        said_artist = pron.artist(song) if pron else song["artist"]
        a = {**ctx, "title": said_title, "artist": said_artist,
             "album": (pron.title(song, speech.song_title(album)) if pron else speech.song_title(album)) if album else "", "year": speech.year(year) if year > 1900 else "",
             "decade": speech.decade(year) if year > 1900 else "",
             "genre": genre.lower() if genre.istitle() and "-" not in genre else genre}

        def hidden(text: str) -> str | None:
            """The song's title and its artist taken out of a sentence (None if they'd slip through)."""
            t = _mask(text.rstrip("."), [title], "this song")
            t = re.sub(r"[\"“”'‘’]this song[\"“”'‘’]", "this song", t, flags=re.I) if t else None
            t = t[:1].upper() + t[1:] if t else None
            t = _mask(t, [song["artist"]], "the artist", parts=True) if t else None
            if not t:
                return None
            t = re.sub(r"\b(the artist) are\b", r"\1 is", t, flags=re.I)
            t = re.sub(r"^This song is (an? )", r"It's \1", t)   # "This song is a song by..." -> "It's a song by..."
            t = re.sub(r"\b(band|singer|rapper|group|duo|trio|musician|singer-songwriter|idol|artist|producer|DJ) the artist\b",
                       r"\1 whose name I'm keeping secret", t, flags=re.I)
            return t

        prof, lib, line = await asyncio.gather(self.artist_profile(song["artist"]),
                                               self._library_clues(song, title), self._lyric_line(song, title))
        spoken = pron.spoken(song) if pron else ""

        # ---- the clues, vague to revealing
        weak, middle, strong = [], [], []
        if a["decade"] and a["genre"]:
            weak.append(("era", lambda: P.pick("song_clue_decade_genre", **a)))
        elif a["decade"]:
            weak.append(("era", lambda: P.pick("song_clue_decade", **a)))
        elif a["genre"]:
            weak.append(("era", lambda: P.pick("song_clue_genre", **a)))
        if spoken:
            weak.append(("lang", lambda: P.pick("song_clue_lang", language=spoken, **a)))
        dur = float(song.get("duration") or 0)
        if dur > 30:
            length = ("a short one, under three minutes" if dur < 170 else "a long one, over six minutes" if dur > 360
                      else f"about {speech.num(int(round(dur / 60)))} minutes long")
            weak.append(("length", lambda: P.pick("song_clue_length", length=length, **a)))
        tags = [t for t in prof.get("tags", []) if _mask(t, [title, song["artist"]], "") is not None
                and t.lower() != (genre or "").lower()][:3]
        if tags and not a["genre"]:
            weak.append(("tags", lambda: P.pick("song_clue_tags", tags=_and(tags), **a)))
        who = _who(prof)
        if who and _mask(who, [title, song["artist"]], "") is not None:
            middle.append(("who", lambda: P.pick("song_clue_who", who=who, **a)))
        if a["year"] and a["decade"]:
            middle.append(("year", lambda: P.pick("song_clue_year", **a)))
        if lib.get("count"):
            if lib["count"] == 1:
                middle.append(("count", lambda: P.pick("song_clue_only", **a)))
            else:
                middle.append(("count", lambda: P.pick("song_clue_count", count=_num(lib["count"]), **a)))
        if album and _mask(album, [title, song["artist"]], "") is not None:
            middle.append(("album", lambda: P.pick("song_clue_album", **a)))
        sfacts = [(f, m) for f, m in ((f, hidden(f)) for f in info["facts"]) if m and len(m) < 300]
        afacts = [(f, m) for f, m in ((f, hidden(f)) for f in info["artist_facts"]) if m and len(m) < 300]
        for i, (f, m) in enumerate(sfacts[:2]):
            middle.append((f"story{i}", lambda m=m: _clue(P, "song_clue_story", "fact", m, a)))
        for i, (f, m) in enumerate(afacts[:1]):
            middle.append((f"astory{i}", lambda m=m: _clue(P, "song_clue_artist_story", "fact", m, a)))
        lead0 = hidden(info["lead"][0]) if info["lead"] else None
        artist0 = hidden(info["artist_lead"]) if info["artist_lead"] else None
        if lead0 and len(lead0) < 260:
            strong.append(("lead", lambda: _clue(P, "song_clue_about", "about", lead0, a)))
        if artist0 and len(artist0) < 300:
            strong.append(("artist_lead", lambda: _clue(P, "song_clue_artist", "about", artist0, a)))
        if lib.get("others"):
            other = random.choice(lib["others"])
            said_other = pron.title(song, other) if pron else other
            strong.append(("other", lambda: P.pick("song_clue_other", other=said_other, **a)))
        if line:
            said_line = pron.title(song, line) if pron else line
            strong.append(("lyric", lambda: P.pick("song_clue_lyric", line=said_line, **a)))
        clues, used = _choose([weak, middle, strong], [2, 3, 1], prefer={1: "story"})

        start = float(song.get("start_at", 0)) + max(20.0, float(song.get("duration", 180)) * 0.35)
        out = [P.pick("song_corner_title", **a), P.pick("song_quiz_intro", **a)]
        for i, clue in enumerate(clues):
            out.append(_led(P, "quiz_first" if i == 0 else "quiz_second" if i == 1 else "quiz_next", clue))
        out.append(P.pick("song_sample_intro", **a))
        out.append(speech.clip_marker(song["id"], start, SAMPLE_SECONDS))
        out.append(P.pick("song_sample_suspense", **a))
        out.append(P.pick("song_think", **a))   # then a few seconds of ticking: time to think, and to type
        out.append("[[jingle:think]]")
        more = P.pick("song_suspense_more", **a)
        out.append(more + " " + P.pick("song_suspense_last", **a))
        out.append(P.pick("song_reveal", **a))
        self.quiz = {"corner": "song", "answers": [title], "answer": f"{title} by {song['artist']}",
                     "artist": song["artist"], "clues": out[2:2 + len(clues)] + [x for x in out if x.startswith("[[clip:")][:1],
                     "reveal": out[-1]}
        # ---- the song itself, then (after it) the story and who guessed it on Discord
        out.append(P.pick("song_corner_listen", **a))
        out.append(BREAK)
        out.append(P.pick("song_back", **a))
        # ---- the story (what the clues already told isn't told again)
        if info["lead"]:
            rest = info["lead"][1:3] if "lead" in used else info["lead"][:3]
            if "lead" not in used:
                out.append(_clue(P, "song_corner_about", "about", rest[0].rstrip("."), a))
                rest = rest[1:]
            out += rest
        else:
            if a["album"] and a["year"]:
                out.append(P.pick("song_corner_album_year", **a))
            elif a["album"]:
                out.append(P.pick("song_corner_album", **a))
            elif a["year"]:
                out.append(P.pick("song_corner_year", **a))
        if info["artist_lead"] and "artist_lead" not in used:
            out.append(_clue(P, "song_corner_artist", "about", info["artist_lead"].rstrip("."), a))
        told = {sfacts[int(k[5:])][0] for k in used if k.startswith("story")}
        told |= {afacts[int(k[6:])][0] for k in used if k.startswith("astory")}
        facts = [f for f in info["facts"] if f not in told]
        out += _facts(P, facts, "song_corner_fact", a)
        if len(facts) < 3 and info["artist_facts"]:
            more = [f for f in info["artist_facts"] if f not in told][:3 - len(facts)]
            out += _facts(P, more, "song_corner_artist_fact", a)
        if not info["lead"] and not info["facts"] and not info["artist_lead"]:
            out.append(P.pick("song_corner_noinfo", **a))
        out.append(RESULTS)
        out.append(P.pick("song_close", **a))
        return [x[:1].upper() + x[1:] if x and not x.startswith("[[") else x for x in out]

    # ---- Riddle corner ----------------------------------------------------
    @property
    def riddle_bank(self):
        if getattr(self, "_riddle_bank", None) is None:
            from .riddlebank import RiddleBank
            self._riddle_bank = RiddleBank(self.data_dir)
        return self._riddle_bank

    def riddles(self) -> list[dict]:
        """The hand-written riddles, your own (config/riddles.yaml) and the big downloaded bank."""
        import hashlib
        from .riddles import RIDDLES
        items = [dict(x, src="builtin") for x in RIDDLES]
        extra = (self.cfg.data.get("riddle") or {}).get("extra_file") or ""
        if extra and os.path.exists(extra):
            try:
                import yaml
                more = yaml.safe_load(open(extra, encoding="utf-8")) or []
                items += [{"q": str(x["q"]), "a": str(x["a"]), "alt": [str(y) for y in x.get("alt") or []],
                           "why": str(x.get("why") or ""), "src": "yours"} for x in more if x.get("q") and x.get("a")]
            except Exception as e:
                log.warning("riddles in %s: %s", extra, e)
        items = [dict(x, id=hashlib.sha1(x["q"].encode()).hexdigest()[:10]) for x in items]
        ids = {x["id"] for x in items}
        return items + [x for x in self.riddle_bank.bank() if x["id"] not in ids]

    async def refresh_riddles(self, force: bool = False) -> str:
        """Build the big riddle bank (in the background, at most an attempt an hour)."""
        if not force and time.time() - getattr(self, "_riddle_try", 0) < 3600:
            return ""
        self._riddle_try = time.time()
        from .riddles import RIDDLES
        return await self.riddle_bank.refresh([dict(x, src="builtin") for x in RIDDLES], force=force)

    def riddle_by_id(self, rid: str) -> dict | None:
        return next((x for x in self.riddles() if x["id"] == rid), None)

    def riddle_ask(self, P, when: datetime, turn: int, ctx: dict, after_minutes: int, discord: bool) -> list[str]:
        """The riddle, said twice; the answer comes about an hour later. Never one asked before."""
        r = self.riddle_bank.pick(self.riddles())
        self.riddle_bank.mark(r["id"])
        a = {**ctx, "riddle": r["q"], "minutes": speech.duration(after_minutes),
             "at": (lambda t: speech.clock(t.hour, t.minute))(when + timedelta(minutes=after_minutes + 2))}
        out = [P.pick("riddle_title", **a), P.pick("riddle_intro", **a), r["q"], P.pick("riddle_repeat", **a),
               P.pick("riddle_later", **a)]
        if discord:
            out.append(P.pick("riddle_discord", **a))
        self.quiz = {"corner": "riddle-ask", "answers": [r["a"]] + list(r.get("alt") or []), "answer": r["a"],
                     "riddle": r["id"], "question": r["q"], "clues": [out[2]], "reveal": out[2]}
        return out

    def riddle_answer(self, P, rid: str, ago_minutes: int, ctx: dict) -> list[str]:
        """The riddle again, a moment to think, then the answer and why."""
        r = self.riddle_by_id(rid)
        if not r:
            return []
        answer = r["a"][:1].upper() + r["a"][1:]
        a = {**ctx, "riddle": r["q"], "ago": speech.duration(max(1, ago_minutes)), "answer": r["a"],
             "Answer": answer}
        out = [P.pick("riddle_answer_title", **a), P.pick("riddle_back", **a), r["q"],
               P.pick("riddle_think", **a), P.pick("riddle_reveal", **a)]
        if r.get("why"):
            out.append(r["why"])
        out.append(P.pick("riddle_close", **a))
        self.quiz = {"corner": "riddle", "answers": [r["a"]] + list(r.get("alt") or []), "answer": r["a"], "riddle": r["id"],
                     "question": r["q"], "clues": [out[2]], "reveal": out[4]}
        return out

    # ---- Horror corner ----------------------------------------------------
    # Stories from the Creepypasta Wiki (creepypasta.fandom.com): the user stories are CC BY-SA, so they
    # can be read with credit to the author and the wiki; the archive also holds public-domain classics.
    HORROR_API = "https://creepypasta.fandom.com/api.php"
    HORROR_CATEGORIES = ["Reddit Pastas", "Ghosts", "Monsters", "Places", "Dreams/Sleep", "Disappearances",
                         "Beings", "Weird", "Reality", "Ritual", "Mental Illness", "Crime", "Items/Objects",
                         "Demon/Devil", "Lovecraftian", "Animals", "Nature", "Computers and Internet",
                         "Diary/Journal", "Mirrors", "Historical Archive/PD"]
    HORROR_SKIP = ["Poetry", "Videos", "Theory"]  # these don't work read aloud

    async def horror_list(self) -> list[str]:
        """Titles of stories that read well aloud (about 3 to 10 minutes). Cached a week."""
        async def members(cat: str) -> dict[str, int]:
            out, cont = {}, {}
            while True:
                d = await self._get(self.HORROR_API, action="query", generator="categorymembers",
                                    gcmtitle=f"Category:{cat}", gcmnamespace="0", gcmlimit="500", prop="info",
                                    format="json", **cont)
                for pg in d.get("query", {}).get("pages", {}).values():
                    out[pg["title"]] = int(pg.get("length", 0))
                if "continue" not in d or len(out) > 6000:
                    return out
                cont = {k: v for k, v in d["continue"].items()}

        async def fetch():
            titles: dict[str, int] = {}
            for cat in self.HORROR_CATEGORIES:
                try:
                    titles.update(await members(cat))
                except Exception as e:
                    log.info("horror category %s: %s", cat, e)
            for cat in self.HORROR_SKIP:
                try:
                    for t in await members(cat):
                        titles.pop(t, None)
                except Exception:
                    pass
            return sorted(t for t, n in titles.items() if HORROR_MIN_BYTES <= n <= HORROR_MAX_BYTES)
        return await self._cached("horror:list", 7 * 86400, fetch, disk=True)

    async def horror_data(self, night: date) -> dict:
        """The story of the night: {title, author, paragraphs}. Tries the next candidates if one doesn't read well."""
        async def fetch():
            titles = await self.horror_list()
            if not titles:
                return {}
            order = list(range(len(titles)))
            random.Random("horror").shuffle(order)
            start = day_number(night)
            for k in range(8):
                title = titles[order[(start * 8 + k) % len(titles)]]
                try:
                    wt = (await self._get(self.HORROR_API, action="parse", page=title, prop="wikitext",
                                          format="json"))["parse"]["wikitext"]["*"]
                except Exception as e:
                    log.info("horror story %s: %s", title, e)
                    continue
                story = horror_text(wt)
                words = sum(len(x.split()) for x in story["paragraphs"])
                if HORROR_MIN_WORDS <= words <= HORROR_MAX_WORDS and "<poem" not in wt.lower():
                    return {"title": title, "author": story["author"], "paragraphs": story["paragraphs"],
                            "words": words}
            return {}
        return await self._cached(f"horror:{night}", 2 * 86400, fetch, disk=True)

    async def horror(self, P, when: datetime, rule: dict, ctx: dict) -> list[str]:
        """The whole story every airing; the night's story runs from the evening into the small hours."""
        night, last = horror_night(rule, when)
        x = await self.horror_data(night)
        if not x:
            return []
        a = {**ctx, "title": x["title"], "author": x["author"]}
        out = [P.pick("horror_title", **a), P.pick("horror_intro" if x["author"] else "horror_intro_anon", **a),
               P.pick("horror_setup", **a)]
        out += x["paragraphs"]
        out.append(P.pick("horror_credit" if x["author"] else "horror_credit_anon", **a))
        out.append(P.pick("horror_last" if last else "horror_close", **a))
        return out


def horror_night(rule: dict, when: datetime) -> tuple[date, bool]:
    """Which night a horror airing belongs to (an evening and the small hours after it are one night),
    and whether it's that night's last airing."""
    night = (when - timedelta(hours=12)).date()
    shifted = lambda m: (m - 720) % 1440  # noqa: E731  minutes since noon
    times = sorted(shifted(m) for m in rule.get("_at") or [])
    now = shifted(when.hour * 60 + when.minute)
    return night, bool(times) and now >= times[-1]


SAMPLE_SECONDS = 5.0   # the song corner's taste of the song, before the reveal
HORROR_MIN_BYTES, HORROR_MAX_BYTES = 2500, 9000
HORROR_MIN_WORDS, HORROR_MAX_WORDS = 400, 1500   # about 3 to 10 minutes read aloud


def horror_text(wt: str) -> dict:
    """Creepypasta Wiki markup -> {'author', 'paragraphs'}: the story as plain paragraphs to read."""
    author = ""
    m = re.search(r"\{\{\s*by(?:-user|-reddituser)?\s*\|\s*([^|}]+)", wt, re.I)
    if m:
        author = m.group(1).strip()
    m = re.search(r"\|\s*author\s*=\s*([^|}\n]+)", wt)
    if m and not author:
        author = m.group(1).strip()
    if re.search(r"\{\{\s*by-unknown", wt, re.I):
        author = ""
    t = re.sub(r"\{\|.*?\|\}", "", wt, flags=re.S)          # tables
    t = re.sub(r"^\s*-{4,}\s*$", "", t, flags=re.M)            # horizontal rules
    t = re.sub(r"\[\[(?:File|Image):[^\]]*\]\]", "", t, flags=re.I)
    t = re.sub(r"<br\s*/?>", "\n", t, flags=re.I)
    t = re.sub(r"^=+\s*(.*?)\s*=+\s*$", r"\n\n\1.\n\n", t, flags=re.M)  # headings: their own short paragraph
    t = re.sub(r"^[*#:;]+\s*", "", t, flags=re.M)               # list and indent markers
    paragraphs = []
    for block in re.split(r"\n\s*\n", t):
        text = clean_wikitext(block.replace("\n", " "))
        text = re.sub(r"\s+", " ", text).strip(" ,")
        if text and re.search(r"[A-Za-z]", text):
            paragraphs.append(text)
    # long paragraphs are split so each one is a comfortable chunk for the voice
    out = []
    for p in paragraphs:
        while len(p) > 900:
            cut = p.rfind(". ", 0, 700)
            if cut < 200:
                break
            out.append(p[:cut + 1])
            p = p[cut + 2:]
        out.append(p)
    return {"author": author, "paragraphs": out}

# ---- small speech helpers -------------------------------------------------
def _facts(P, facts: list[str], first_key: str, a: dict) -> list[str]:
    """Curiosities in a row: the first with its corner's own lead-in, then 'and another thing...',
    and the last as 'one last thing'."""
    out = []
    for i, f in enumerate(facts):
        key = first_key if i == 0 else "corner_last" if i == len(facts) - 1 and len(facts) > 2 else "corner_more"
        line = P.pick(key, fact="\x00", **a)
        f = f.rstrip(".")
        if re.search(r"(,|\bthat|\bthis:?) \x00", line):  # mid-sentence: "Plus, in 2008...", not "Plus, In 2008..."
            f = _lower_first(f)
        out.append(line.replace("\x00", f))
    return out


def _clue(P, key: str, field: str, value: str, a: dict) -> str:
    """Pick a clue sentence around a piece of free text, lowercasing its first word when the text
    lands mid-sentence ('On stream, she is...', not 'On stream, She is...')."""
    line = P.pick(key, **{**a, field: "\x00"})
    if re.search(r"(,|:|\b(?:that|where|this|like|is|are|says)) \x00", line):
        value = _lower_first(value)
    return line.replace("\x00", value)


def _norm(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", text.lower()))


def _name_words(name: str) -> list[str]:
    """The words that identify an artist in a text: 'The Beatles' -> ['beatles']."""
    words = [w for w in re.findall(r"[\w'-]+", name.lower()) if len(w) >= 3 and w not in _STOP]
    return words or [name.lower()]


def _choose(groups: list[list], counts: list[int], prefer: dict | None = None) -> tuple[list[str], set[str]]:
    """Clues vague to revealing: counts[i] of them from groups[i] (each a list of (key, make_text)).
    What a short group can't give is taken from the next one, and anything still missing from what's
    left, just before the last (strongest) clue. prefer = {group index: key prefix} puts those first."""
    used: set[str] = set()
    picked, carry = [], 0
    for i, (group, n) in enumerate(zip(groups, counts)):
        opts = [o for o in group if o[0] not in used]
        random.shuffle(opts)
        if prefer and i in prefer:
            first = [o for o in opts if o[0].startswith(prefer[i])][:1]
            opts = first + [o for o in opts if o not in first]
        take = opts[:n + carry]
        carry = n + carry - len(take)
        for k, f in take:
            used.add(k)
            picked.append((k, f))
    if carry:
        rest = [o for g in groups for o in g if o[0] not in used]
        random.shuffle(rest)
        extra = rest[:carry]
        used |= {k for k, _ in extra}
        picked = picked[:-1] + extra + picked[-1:] if picked else extra
    texts = [t for t in (f() for _, f in picked) if t]
    return texts, used


def _who(prof: dict) -> str:
    """'a band from Japan, formed in 1999' / 'a female solo artist from Italy, born in 1987'."""
    kind = {"Group": "band", "Person": "solo artist", "Orchestra": "orchestra", "Choir": "choir",
            "Character": "virtual singer"}.get(prof.get("type") or "", "")
    if not kind:
        return ""
    if kind == "solo artist" and prof.get("gender") in ("Female", "Male"):
        kind = prof["gender"].lower() + " " + kind
    area = prof.get("area") or ""
    if re.match(r"(United|Netherlands|Philippines|Czech Republic|Dominican Republic)\b", area):
        area = "the " + area
    out = ("an " if kind[0] in "aeiou" else "a ") + kind + (f" from {area}" if area else "")
    year = prof.get("begin") or ""
    if year.isdigit() and int(year) > 1900:
        out += (", formed in " if kind in ("band", "orchestra", "choir") else
                ", born in " if "solo" in kind else ", around since ") + speech.year(int(year))
        if prof.get("ended") and kind == "band":
            out += ", and no longer together"
    return out


def _led(P, lead: str, clue: str) -> str:
    """'Second clue: it's sung in Japanese.' A clue with its own opening ('Some backstory: ...') goes
    without one, so it never sounds like 'Next hint: A bit of history: ...'."""
    clue = clue[:1].upper() + clue[1:]
    if re.match(r"[^:.!?]{3,50}:\s", clue) or re.match(r"[^.!?]{3,40}\?\s", clue):
        return clue
    return f"{P.pick(lead)} {clue}"


def _quiz(P, corner: str, clues: list[str], a: dict) -> list[str]:
    """'Can you guess today's Pokémon? First clue: ... Second clue: ... Last clue: ... Got it? It's Pikachu!'"""
    n = len(clues)
    leads = ["quiz_first", "quiz_second"] + ["quiz_next"] * (n - 3) + ["quiz_last"] if n >= 3 else ["quiz_first", "quiz_last"]
    out = [P.pick(f"quiz_intro_{corner}", **a)]
    for lead, clue in zip(leads, clues):
        out.append(_led(P, lead, clue))
    # a song before the answer: the writer fills in the song ("[[breakline]]"), the planner splits the
    # corner there ("[[break]]"), and the Discord results go right after the reveal ("[[results]]")
    out += [BREAK_LINE, BREAK, P.pick(f"quiz_back_{corner}", **a), P.pick(f"quiz_reveal_{corner}", **a), RESULTS]
    return out


BREAK_LINE, BREAK, RESULTS = "[[breakline]]", "[[break]]", "[[results]]"
MARKERS = (BREAK_LINE, BREAK, RESULTS)


_DET = r"(?:\b(?:these|those|the|a|an|this|that)\s+)?"
_STOP = {"the", "and", "of", "no", "to", "a", "an", "in", "on", "for", "with", "wa", "ga", "de", "la", "le", "el"}


def _mask(text: str, names: list[str], instead: str, parts: bool = False) -> str | None:
    """Hide a name in a clue: 'Pikachu stores electricity' -> 'This Pokémon stores electricity'.
    With instead="" it only checks. None if the name (or a word of it) would still slip through:
    better no clue than a spoiled one."""
    if not text:
        return None
    out, tokens = text, set()
    for name in filter(None, names):
        tokens |= {w for w in re.findall(r"[\w'-]+", name.lower()) if len(w) >= 3 and w not in _STOP}
        if instead:
            out = re.sub(_DET + re.escape(name) + r"\b", instead, out, flags=re.I)
    if parts or instead.lower() in ("she", "he", "they"):  # a person: "Marine loves pirates" -> "She loves pirates"
        for tok in sorted(tokens, key=len, reverse=True):
            out = re.sub(_DET + r"\b" + re.escape(tok) + r"\b", instead, out, flags=re.I)
        out = re.sub(r"\b(" + re.escape(instead) + r")(?:\s+" + re.escape(instead) + r")+\b", r"\1", out, flags=re.I)
    if instead:  # sentence starts get a capital: "This Pokémon stores..."
        out = re.sub(r"(^|[.!?]\s+)" + re.escape(instead),
                     lambda m: m.group(1) + instead[:1].upper() + instead[1:], out, flags=re.I)
    if any(re.search(r"\b" + re.escape(t) + r"\b", out, re.I) for t in tokens):
        return None
    return out


COMMON_STARTS = {"the", "in", "it", "its", "it's", "she's", "he's", "they're", "there's", "a", "an", "this", "these", "those", "during", "after", "before", "when",
                 "according", "on", "at", "as", "for", "one", "some", "many", "while", "although", "since", "unlike",
                 "with", "by", "from", "despite", "originally", "early", "later", "both", "each", "her", "his", "their",
                 "she", "he", "they", "there", "several", "most", "all", "another", "following", "between", "over", "only"}


def _lower_first(text: str) -> str:
    word = text.split(" ", 1)[0]
    return text[0].lower() + text[1:] if word.lower() in COMMON_STARTS and not word.isupper() else text


def _num(n) -> str:
    n = int(n)
    if n < 1000:
        return speech.num(n)
    th, rest = divmod(n, 1000)
    return speech.num(th) + " thousand" + (" " + speech.num(rest) if rest else "")


def _measure(x: float, unit: str) -> str:
    whole, dec = int(x), int(round((x - int(x)) * 10))
    if dec == 10:
        whole, dec = whole + 1, 0
    if whole == 0 and dec:
        return f"zero point {speech.num(dec)} {unit}s"
    words = speech.num(whole) + (f" point {speech.num(dec)}" if dec else "")
    return f"{words} {unit}" + ("" if whole == 1 and not dec else "s")


def _and(items: list[str]) -> str:
    items = [i for i in items if i]
    if len(items) <= 2:
        return " and ".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


def _or(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " or " + items[-1]


def _date_words(s: str) -> str:
    """'2019/07/17' -> 'July 2019'."""
    m = re.match(r"(\d{4})[/-](\d{1,2})", s.strip())
    if m:
        return f"{speech.MONTHS[int(m.group(2)) - 1]} {m.group(1)}"
    return s
