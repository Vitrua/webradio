"""Writes the script of a spoken segment. Each block returns paragraphs of plain text."""
from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from datetime import datetime, timedelta

from . import speech
from .sources import WMO
from .phrases import DEFAULT_PHRASES
from .speech import Phrases


def _weather_topics(code: int, temp: float, units: dict) -> list[str]:
    """Which weather jokes fit: the sky (rain, snow, sun...) and how cold or hot it is."""
    c = int(code)
    sky = ("sun" if c <= 1 else "cloud" if c <= 3 else "fog" if c in (45, 48) else "rain" if 51 <= c <= 67 or 80 <= c <= 82
           else "snow" if 71 <= c <= 77 or c in (85, 86) else "storm" if c >= 95 else "")
    t = temp if units.get("temperature") != "fahrenheit" else (temp - 32) * 5 / 9
    feel = "cold" if t <= 3 else "hot" if t >= 28 else ""
    return [x for x in (sky, feel) if x]


def _cond(code) -> str:
    return WMO.get(int(code or 0), "mixed conditions")

log = logging.getLogger("radio.segments")
ON_TIME_CHANCE = 0.4
LATE_CHANCE = 0.25       # how often a segment that waited for the song says it's a few minutes late
LATE_CHANCE_LONG = 0.6   # ... when it's ten minutes or more
PLAIN_CHANCE = 0.5       # otherwise, how often it opens with a plain "here's ..." line
SONGS_IN_COMMON_CHANCE = 0.6


def _tidy(ref: str) -> str:
    """'the great The Beatles' -> 'the great Beatles', "The Beatles's" -> "The Beatles'"."""
    ref = re.sub(r"\b(the great|a little|the legendary) The ", r"\1 ", ref)
    return re.sub(r"(\w)s's\b", r"\1s'", ref)  # how often "coming up" points out what the next songs share, when they share something  # how often a segment that waited for the song but is still on time says so



class SegmentWriter:
    def __init__(self, cfg, sources, state: dict):
        self.cfg = cfg
        self.sources = sources
        self.state = state
        self.sports = None  # set by __main__ when live football is configured
        self.personal = None  # calendar, set by __main__
        self.kugo = None  # Kugo's journey, set by __main__
        self.features = None  # daily features (Pokémon, anime, pop culture, holo), set by __main__
        self.quiz: dict | None = None  # the guessing game in the last segment written, if any

    def phrases(self) -> Phrases:
        return Phrases(DEFAULT_PHRASES, self.cfg["phrases"], self.state.setdefault("phrase_memory", {}))

    def _ctx(self, when: datetime) -> dict:
        style = self.cfg["station"]["clock"]
        return {
            "station": self.cfg["station"]["name"],
            "time": speech.spoken_time(when, style),
            "date": speech.spoken_date(when),
            "weekday": speech.DAYS[when.weekday()],
            "part": speech.part_of_day(when),
        }

    async def write(self, rule: dict, when: datetime, prev_song=None, next_song=None,
                    upcoming: list[dict] | None = None, next_segment: dict | None = None,
                    opening: dict | None = None) -> tuple[list[str], list[str]]:
        """Returns (paragraphs, headline keys to mark as read).

        `opening` = {"mode": "duck" | "after_song", "start": datetime}: how the segment comes on air,
        so it can say "we interrupt this song..." or "we're two minutes late...". The time it
        speaks is the real one (start), not the scheduled one."""
        P = self.phrases()
        ctx = self._ctx(opening["start"] if opening else when)
        self.quiz = None
        quiz = None
        self._lyrics = {}
        if any(i["type"] in ("coming_up", "back_announce") for i in rule["_items"]):
            await self._fetch_lyrics([prev_song, next_song] + list(upcoming or [])[:4])
        if self.features:
            self.features.quiz = None
        paragraphs: list[str] = []
        used_keys: list[str] = []
        self._used = used_keys  # so one segment never reads the same story in two blocks
        self._used_titles: list[str] = []
        self._quips = 0
        content = 0  # blocks with real content (not just greetings)
        has_coming_up = any(i["type"] == "coming_up" for i in rule["_items"])
        news_left = sum(1 for i in rule["_items"] if i["type"] == "news")
        for item in rule["_items"]:
            kind = item["type"]
            if random.random() > float(item.get("chance", 1.0)):  # a block can be "sometimes"
                continue
            try:
                if kind == "greeting":
                    line = P.pick("greeting", **ctx)
                    q = self._quip(P, f"{ctx['part']}_{ctx['weekday'].lower()}", ctx["weekday"].lower(), ctx["part"], **ctx)
                    paragraphs.append(f"{line} {q}".strip())
                elif kind == "time":
                    paragraphs.append(P.pick("time", **ctx))
                elif kind == "time_signal":
                    # the time at the moment it's said: after the chime, a few seconds into the segment
                    start = opening["start"] if opening else when
                    at = start + timedelta(seconds=float(item.get("lead_seconds", 4)))
                    targs = {**self._ctx(at), "station": ctx["station"]}
                    key = "time_signal_hour" if at.minute == 0 else "time_signal"
                    line = P.pick(key, **targs)
                    paragraphs.append(line[:1].upper() + line[1:])
                    content += 1
                elif kind == "station_id":
                    paragraphs.append(P.pick("station_id", **ctx))
                elif kind == "text":
                    paragraphs.append(str(item.get("text", "")).format(**ctx))
                    content += 1
                elif kind == "weather":
                    paragraphs += await self._weather(P, when, item)
                    content += 1
                elif kind == "sun":
                    paragraphs += await self._sun(P, when, item)
                    content += 1
                elif kind == "news":
                    news_left -= 1
                    paras, keys = await self._news(P, item, ctx, last=news_left == 0)
                    paragraphs += paras
                    used_keys += keys
                    content += bool(keys)
                elif kind == "matches":
                    if self.sports:
                        lines = self.sports.today_lines(P, when)
                        if lines:
                            paragraphs += [P.pick("sport_matches_intro", **ctx)] + lines
                            q = self._quip(P, "sport", **ctx)
                            if q:
                                paragraphs.append(q)
                            content += 1
                elif kind == "back_announce":
                    if prev_song:
                        line = P.pick("back_announce", title=self._title(prev_song),
                                      artist=self._artist(prev_song), **ctx)
                        lyric = self._lyrics.get(prev_song.get("id"))
                        if lyric and random.random() < 0.3:  # a line of what just played
                            line += " " + P.pick("back_lyric", line=lyric, title=self._title(prev_song),
                                                 artist=self._artist(prev_song), **ctx)
                        q = self._quip(P, "music", **ctx) if random.random() < 0.5 and not lyric else ""
                        if q:
                            line += " " + q
                        if next_song and not has_coming_up and random.random() < item.get("up_next_chance", 0.5):
                            line += " " + P.pick("up_next", title=self._title(next_song),
                                                 artist=self._artist(next_song), **ctx)
                        paragraphs.append(line)
                        content += 1
                elif kind == "countdown":
                    paragraphs.append(self._countdown(P, item, when, ctx))
                    content += 1
                elif kind == "alarm":
                    paragraphs += self._alarm(P, item, ctx)
                    content += 1
                elif kind == "sunset":
                    line = await self._time_to_sunset(P, when, item, ctx)
                    if line:
                        paragraphs.append(line)
                elif kind in ("pokemon_of_day", "anime_of_day", "popculture", "holo"):
                    if self.features:
                        from .formats import airing, turn_of
                        part = int(item["part"]) if "part" in item else airing(rule, when)
                        turn = turn_of(rule, when)  # every airing its own Pokémon, anime, ...
                        if kind == "holo":
                            lines = await self.features.holo(P, when, part, ctx, item, turn=turn)
                        else:
                            fn = {"pokemon_of_day": self.features.pokemon, "anime_of_day": self.features.anime,
                                  "popculture": self.features.popculture}[kind]
                            lines = await fn(P, when, part, ctx, turn=turn)
                        quiz = self._place_quiz(quiz, len(paragraphs), lines)
                        lines = self._quip_after_reveal(P, lines, ctx, {
                            "pokemon_of_day": ["pokemon"], "anime_of_day": ["anime"], "popculture": ["pop"],
                            "holo": ["holo"]}[kind])
                        paragraphs += lines
                        content += bool(lines)
                elif kind == "song_story":
                    if self.features and next_song:
                        lines = await self.features.song_story(P, next_song, ctx)
                        quiz = self._place_quiz(quiz, len(paragraphs), lines)
                        lines = self._quip_after_reveal(P, lines, ctx, ["song", "music"])
                        paragraphs += lines
                        content += bool(lines)
                elif kind == "riddle":
                    if self.features:
                        from .formats import turn_of
                        rc = self.cfg.data.get("riddle") or {}
                        dc = self.cfg.data.get("discord") or {}
                        lines = self.features.riddle_ask(P, when, turn_of(rule, when), ctx,
                                                         int(rc.get("answer_after_minutes", 60)),
                                                         bool(dc.get("enabled")) and (dc.get("quiz") or {}).get("enabled", True))
                        quiz = self._place_quiz(quiz, len(paragraphs), lines)
                        paragraphs += lines
                        content += bool(lines)
                elif kind == "riddle_answer":
                    if self.features:
                        lines = self.features.riddle_answer(P, item["riddle"], int(item.get("ago", 60)), ctx)
                        quiz = self._place_quiz(quiz, len(paragraphs), lines)
                        q = self._quip(P, "riddle", **ctx) if lines else ""
                        if q:
                            lines = lines[:-1] + [q] + lines[-1:]  # a groan before the goodbye
                        paragraphs += lines
                        content += bool(lines)
                elif kind == "horror":
                    if self.features:
                        lines = await self.features.horror(P, when, rule, ctx)
                        q = self._quip(P, "horror", **ctx) if lines else ""
                        if q:
                            lines = lines + [q]
                        paragraphs += lines
                        content += bool(lines)
                elif kind in ("kugo", "kugo_arrival"):
                    if self.kugo:
                        memory = self.state.setdefault("kugo", {})
                        lines = (await self.kugo.compose(P, when, item, ctx, memory) if kind == "kugo"
                                 else await self.kugo.arrival(P, when, ctx, memory))
                        q = self._quip(P, "kugo", **ctx) if lines else ""
                        if q:
                            lines = lines + [q]
                        paragraphs += lines
                        content += bool(lines)
                elif kind == "calendar":
                    lines = await self._calendar(P, item, when, ctx)
                    paragraphs += lines
                    content += bool(lines)
                elif kind == "birthdays":
                    lines = await self._birthdays(P, item, when, ctx)
                    paragraphs += lines
                    content += bool(lines)
                elif kind == "coming_up":
                    line = self._coming_up(P, item, ctx, upcoming or [], next_segment)
                    q = self._quip(P, "music", **ctx) if line and random.random() < 0.4 else ""
                    if q:
                        line = f"{q} {line}"
                    if line:
                        paragraphs.append(line)
                        content += 1
                else:
                    log.warning("segment '%s': unknown block type '%s'", rule["name"], kind)
            except Exception as e:
                log.warning("segment '%s': block '%s' failed: %s", rule["name"], kind, e)
        if opening and content and not any(i["type"] == "time_signal" for i in rule["_items"]):
            line = self._opening(P, rule, when, opening, ctx, says_time=any(
                i["type"] in ("greeting", "time") for i in rule["_items"]))
            if line:
                paragraphs.insert(0, line[:1].upper() + line[1:])
                if quiz:
                    quiz["clue_par"] = [i + 1 for i in quiz["clue_par"]]
                    quiz["reveal_par"] += 1
        if "[[breakline]]" in paragraphs:
            # a corner's song before the answer: say which song it is (no song: no break)
            if next_song:
                line = P.pick("quiz_break", title=self._title(next_song), artist=self._artist(next_song), **ctx)
            else:
                line = P.pick("quiz_suspense", **ctx)
            paragraphs = [line if p == "[[breakline]]" else p for p in paragraphs]
            if not next_song:
                paragraphs = ["" if p in ("[[break]]", "[[results]]") else p for p in paragraphs]
        keep = [i for i, p in enumerate(paragraphs) if p and speech.split_voice(p)[1].strip()]
        paragraphs = [self._clean(paragraphs[i]) for i in keep]
        if not content:
            return [], []
        if quiz and quiz["reveal_par"] in keep:
            new = {old: n for n, old in enumerate(keep)}
            quiz["clue_par"] = [new[i] for i in quiz["clue_par"] if i in new]
            quiz["reveal_par"] = new[quiz["reveal_par"]]
            self.quiz = quiz if quiz["clue_par"] else None
        return paragraphs, used_keys

    def _quip(self, P: Phrases, *topics: str, **args) -> str:
        """Sometimes, a pun or a little joke about the topic (the first pool that exists). Never more
        than voice.max_quips in one segment, and never after the news."""
        v = self.cfg["voice"]
        if self._quips >= int(v.get("max_quips", 2)) or random.random() > float(v.get("wit", 0.5)):
            return ""
        pools = [t for t in topics if t and f"quip_{t}" in P.table]
        random.shuffle(pools)
        for t in pools:
            line = P.pick(f"quip_{t}", **args)
            if line:
                self._quips += 1
                return line
        return ""

    def _quip_after_reveal(self, P: Phrases, lines: list[str], ctx: dict, topics: list[str]) -> list[str]:
        """A pun right after a corner's big reveal (Pokémon by type: electric ones get shocking puns)."""
        q = getattr(self, "_last_quiz", None) or {}
        reveal = q.get("reveal")
        types = [f"pkm_{t}" for t in q.get("types", [])]
        name = q.get("answer", "")
        line = self._quip(P, *(random.sample(types, len(types)) + topics), name=name, **ctx)
        if not line:
            return lines
        i = lines.index(reveal) + 1 if reveal in lines else max(1, len(lines) // 2)
        if "[[break]]" in lines and lines.index("[[break]]") >= i:
            i = lines.index("[[break]]") + 2  # answer before the song: the joke after it, after "that was…"
        if i < len(lines) and lines[i] == "[[results]]":
            i += 1  # who got it on Discord first, then the joke
        return lines[:i] + [line] + lines[i:]

    def _place_quiz(self, quiz: dict | None, base: int, lines: list[str]) -> dict | None:
        """Where the corner's guessing game sits among the segment's paragraphs."""
        q = self.features.quiz if self.features else None
        self._last_quiz = q
        if quiz or not q or q.get("reveal") not in lines:
            return quiz
        self.features.quiz = None
        clue_par = [base + lines.index(c) for c in q["clues"] if c in lines]
        return {**q, "clue_par": clue_par, "reveal_par": base + lines.index(q["reveal"])}

    @staticmethod
    def _clean(p: str) -> str:
        if speech.parse_clip(p) or speech.parse_audio(p) or p in ("[[break]]", "[[results]]") or p.startswith("[[jingle:"):
            return p  # a song sample, a recording, or where the planner splits a corner
        voice, text = speech.split_voice(p)
        if voice is None:
            return speech.clean(text)
        return speech.with_voice(speech.clean(text, speech.voice_lang(voice)[:2]), voice)

    def _countdown(self, P: Phrases, item: dict, when: datetime, ctx: dict) -> str:
        """'An hour and twenty-eight minutes to the dentist: time to get ready.' Ruder as it gets closer."""
        minutes = max(1, round((item["at"] - when.timestamp()) / 60))
        band = ("countdown_calm" if minutes > 60 else "countdown_nudge" if minutes > 30 else
                "countdown_tease" if minutes > 15 else "countdown_push" if minutes > 5 else "countdown_panic")
        at = datetime.fromtimestamp(item["at"], self.cfg.tz)
        name = item.get("event") or ""
        args = {**ctx, "left": speech.duration(minutes), "at": speech.clock(at.hour, at.minute, self.cfg["station"]["clock"]),
                "event": name or "your appointment", "Event": (name or "your appointment")}
        line = P.pick(band, **args)
        return line[:1].upper() + line[1:]

    def _alarm(self, P: Phrases, item: dict, ctx: dict) -> list[str]:
        name = item.get("event") or "your appointment"
        args = {**ctx, "event": name}
        return [P.pick("alarm_shout", **args), P.pick("alarm_now", **args), P.pick("alarm_go", **args)]

    @staticmethod
    def segment_name(rule: dict) -> str:
        return rule.get("announce_as") or (rule["name"] if rule["name"].lower().startswith("the ")
                                           else "the " + rule["name"].lower())

    def _opening(self, P: Phrases, rule: dict, when: datetime, opening: dict, ctx: dict, says_time: bool) -> str:
        """First line of a scheduled segment: cutting into the song on time, or late after waiting for it."""
        args = {**ctx, "segment": self.segment_name(rule)}
        suffix = "" if says_time else "_time"  # a greeting or time check will give the time anyway
        if opening["mode"] == "duck":
            return P.pick("opening_interrupt" + suffix, **args)
        late = int((opening["start"] - when).total_seconds() // 60)
        if late >= 1:
            # waiting for the song to end is normal: say so only now and then (more often when it's long)
            if random.random() < (LATE_CHANCE_LONG if late >= 10 else LATE_CHANCE):
                args["late"] = "a minute" if late == 1 else speech.duration(late)
                args["late_adj"] = "one-minute" if late == 1 else (speech.num(late) + "-minute" if late < 60 else "long")
                return P.pick("opening_late" + suffix, **args)
            return P.pick("opening_plain" + suffix, **args) if random.random() < PLAIN_CHANCE else ""
        if random.random() < ON_TIME_CHANCE:
            return P.pick("opening_on_time" + suffix, **args)
        return ""

    # ---- blocks --------------------------------------------------------
    def _song_list(self, P: Phrases, songs: list[dict], details: bool = False) -> str:
        """'Gurenge by LiSA, then Idol from YOASOBI, and finally Blinding Lights by The Weeknd'.
        With details, now and then a song comes with its album or its year."""
        parts = []
        extra = 0
        for i, s in enumerate(songs):
            name = None
            if details and extra < 2:
                name = self._song_detail(P, s)
                extra += bool(name)
            name = _tidy(name or P.pick("song_ref", title=self._title(s), artist=self._artist(s)))
            if i == 0:
                parts.append(name)
            elif i == len(songs) - 1 and len(songs) > 2:
                parts.append(f"{P.pick('song_join_last')} {name}")
            else:
                parts.append(f"{P.pick('song_join')} {name}")
        return ", ".join(parts)

    pron = None  # Pronunciation: titles and names in their own language (set by the app)

    def _title(self, s: dict) -> str:
        t = speech.song_title(s["title"])
        return self.pron.title(s, t) if self.pron else t

    def _artist(self, s: dict) -> str:
        return self.pron.artist(s) if self.pron else s["artist"]

    @staticmethod
    def _album(s: dict) -> str:
        album = (s.get("album") or "").strip()
        if not album or album.lower() in (s["title"].lower(), s["artist"].lower(), "unknown album", "[unknown album]",
                                          "single", "singles") \
                or re.search(r"\b(single|ep)\b|^\[|unknown", album, re.I):
            return ""
        return speech.song_title(album)

    @staticmethod
    def _year(s: dict) -> int:
        y = int(s.get("year") or 0)
        return y if 1900 < y <= datetime.now().year + 1 else 0

    async def _fetch_lyrics(self, songs: list) -> None:
        """A short line of each song's lyrics (from Navidrome), for 'the one that goes...'."""
        nav = getattr(self.features, "nav", None) if self.features else None
        if not nav:
            return
        songs = [x for x in songs if x and x.get("id") and x["id"] not in self._lyrics]

        async def one(song):
            try:
                ly = await asyncio.wait_for(nav.lyrics(song), 5)
            except Exception:
                return
            lines = [re.sub(r"\s+", " ", x["text"]).strip() for x in (ly or {}).get("lines", [])]
            good = [x for x in lines if 15 <= len(x) <= 60 and not re.search(r"[\[\]{}<>()]|:$|^\W", x)]
            if good:
                pick = random.choice(good[len(good) // 5: max(len(good) // 5 + 1, 4 * len(good) // 5)] or good)
                pick = pick.rstrip(",;.!?")
                self._lyrics[song["id"]] = self.pron.title(song, pick) if self.pron else pick
        await asyncio.gather(*(one(x) for x in songs))

    def _song_detail(self, P: Phrases, s: dict) -> str | None:
        """'Gurenge by LiSA, from the album Lit' or 'Idol, a 2023 hit by YOASOBI', sometimes."""
        title, artist = self._title(s), self._artist(s)
        album, year = self._album(s), self._year(s)
        if album and self.pron:
            album = self.pron.title(s, album)
        r = random.random()
        if album and year and r < 0.07:
            return P.pick("song_ref_year_album", title=title, artist=artist, album=album, year=speech.year(year))
        if album and r < 0.27:
            return P.pick("song_ref_album", title=title, artist=artist, album=album)
        if year and 0.27 <= r < 0.47:
            return P.pick("song_ref_year", title=title, artist=artist, year=speech.year(year))
        line = getattr(self, "_lyrics", {}).get(s.get("id"))
        if line and 0.47 <= r < 0.65:  # a piece of its lyrics
            return P.pick("song_ref_lyric", title=title, artist=artist, line=line)
        return None

    def _songs_in_common(self, P: Phrases, songs: list[dict]) -> str:
        """Something the next songs share: a decade, a genre, an artist, or a trip through time."""
        if len(songs) < 2:
            return ""
        years = [self._year(s) for s in songs]
        genres = [re.split(r"[;/,|]", s.get("genre") or "")[0].strip() for s in songs]
        artists = [s["artist"].strip().lower() for s in songs]
        options = []
        if all(years):
            if len(set(years)) == 1:
                options.append(("upnext_same_year", {"year": speech.year(years[0])}))
            elif len({y // 10 for y in years}) == 1:
                options.append(("upnext_same_decade", {"decade": speech.decade(years[0])}))
            if max(years) - min(years) >= 20:
                old = songs[years.index(min(years))]
                options.append(("upnext_span", {"old": speech.year(min(years)), "new": speech.year(max(years)),
                                                "old_title": self._title(old)}))
            if len(songs) >= 3 and len({y // 10 for y in years}) == len(songs):
                options.append(("upnext_decades", {"count": speech.num(len(songs))}))
        elif any(years) and min(y for y in years if y) < 1985:
            y = min(y for y in years if y)
            old = songs[years.index(y)]
            options.append(("upnext_oldie", {"year": speech.year(y), "old_title": self._title(old),
                                             "decade": speech.decade(y)}))
        if all(genres) and len({g.lower() for g in genres}) == 1 and genres[0].lower() not in ("other", "unknown", "misc"):
            g = genres[0]
            g = g.lower() if g.istitle() and "-" not in g else g  # "pop", "rock", but "J-Pop", "EDM"
            options.append(("upnext_same_genre", {"genre": g}))
        dup = [a for a in set(artists) if artists.count(a) >= 2]
        if dup:
            who = self._artist(songs[artists.index(dup[0])])
            options.append(("upnext_same_artist", {"artist": who, "count": speech.num(artists.count(dup[0]))}))
        if not options or random.random() > SONGS_IN_COMMON_CHANCE:
            return ""
        key, args = random.choice(options)
        line = P.pick(key, **args)
        return line[:1].upper() + line[1:]

    # ---- your day --------------------------------------------------------
    async def _calendar(self, P: Phrases, item, when: datetime, ctx) -> list[str]:
        if not self.personal:
            return []
        style = self.cfg["station"]["clock"]
        events = await self.personal.on_day(when.date(), types=("event",))
        if item.get("upcoming_only", True):  # in the afternoon, skip what's already over
            events = [e for e in events if e["all_day"] or e["end"] > when]
        moon = await self.personal.on_day(when.date(), types=("moon",)) if item.get("moon", True) else []
        out = []
        if not events:
            if item.get("say_if_empty", True):
                out.append(P.pick("calendar_empty", **ctx))
        else:
            out.append(P.pick("calendar_intro", count=speech.num(len(events)), **ctx))
            for i, e in enumerate(events[:int(item.get("max", 8))]):
                if e["all_day"]:
                    line = P.pick("calendar_all_day", title=e["title"], **ctx)
                else:
                    t = e["start"]
                    key = "calendar_training" if e["category"] == "training" else "calendar_event"
                    line = P.pick(key, title=e["title"], at=speech.clock(t.hour, t.minute, style), **ctx)
                line = line[0].upper() + line[1:]
                if i == len(events) - 1 and len(events) > 1:
                    line = P.pick("calendar_last") + " " + line[0].lower() + line[1:]
                out.append(line)
        for m in moon:
            out.append(P.pick("calendar_moon", title=m["title"], **ctx))
        return out

    async def _birthdays(self, P: Phrases, item, when: datetime, ctx) -> list[str]:
        if not self.personal:
            return []
        out = []
        if item.get("today", True):
            for e in await self.personal.on_day(when.date(), types=("birthday",)):
                out.append(P.pick("birthday_today", title=e["title"], **ctx))
        days = int(item.get("days_ahead", 1))
        for d in range(1, days + 1):
            for e in await self.personal.on_day(when.date() + timedelta(days=d), types=("birthday",)):
                key = "birthday_tomorrow" if d == 1 else "birthday_soon"
                out.append(P.pick(key, title=e["title"], days=speech.num(d), **ctx))
        return out

    def _coming_up(self, P: Phrases, item: dict, ctx: dict, songs: list[dict], seg: dict | None) -> str:
        songs = songs[:int(item.get("count", 3))]
        if not songs:
            return ""
        if seg and item.get("mention_segments", True):
            rule = seg["rule"]
            name = self.segment_name(rule)
            t = datetime.fromtimestamp(seg["time"], self.cfg.tz)
            args = {**ctx, "segment": name, "seg_time": speech.clock(t.hour, t.minute, self.cfg["station"]["clock"])}
            k = seg["songs_before"]
            if k <= 0:
                return P.pick("coming_up_segment_first", list=self._song_list(P, songs[:2]), **args)
            before = songs[:k]
            key = "coming_up_one_then_segment" if k == 1 else "coming_up_then_segment"
            return P.pick(key, list=self._song_list(P, before, details=True), count=speech.num(k).capitalize(), **args)
        key = "coming_up_one" if len(songs) == 1 else "coming_up"
        line = P.pick(key, list=self._song_list(P, songs, details=True), **ctx)
        common = self._songs_in_common(P, songs)
        return f"{line} {common}" if common else line


    def _cities(self, item) -> list:
        return item.get("cities") or self.cfg["cities"]

    async def _weather(self, P: Phrases, when: datetime, item) -> list[str]:
        units = self.cfg["units"]
        wind_unit = "miles per hour" if units.get("wind") == "mph" else "kilometers per hour"
        windy = 40 if units.get("wind") != "mph" else 25
        evening = when.hour >= 17
        joked = False
        out = [P.pick("weather_intro")]
        for city in self._cities(item):
            w = await self.sources.weather(city, units)
            cur, daily = w["current"], w["daily"]
            temp = round(cur["temperature_2m"])
            feels = round(cur["apparent_temperature"])
            lines = [P.pick("weather_now", city=w["city"], temp=speech.num(temp),
                            cond=_cond(cur["weather_code"]))]
            if abs(feels - temp) >= 3:
                lines.append(P.pick("weather_feels", feels=speech.num(feels)))
            if cur.get("wind_speed_10m", 0) >= windy:
                lines.append(P.pick("weather_wind", wind=speech.num(round(cur["wind_speed_10m"])), wind_unit=wind_unit))
            day = 1 if evening else 0
            hi, lo = round(daily["temperature_2m_max"][day]), round(daily["temperature_2m_min"][day])
            if evening:
                lines.append(P.pick("weather_tomorrow", cond=_cond(daily["weather_code"][1]),
                                    high=speech.num(hi), low=speech.num(lo)))
            else:
                lines.append(P.pick("weather_today", high=speech.num(hi), low=speech.num(lo)))
            pop = (daily.get("precipitation_probability_max") or [None, None])[day]
            if pop is not None and pop >= 30:
                lines.append(P.pick("weather_rain", pop=speech.num(round(pop))))
            if not joked:  # one weather joke at most, about the sky right now
                q = self._quip(P, *_weather_topics(cur["weather_code"], temp, units), city=w["city"])
                if q:
                    lines.append(q)
                    joked = True
            out.append(" ".join(lines))
        return out

    async def _time_to_sunset(self, P: Phrases, when: datetime, item, ctx) -> str:
        """By day: 'Sunset in Lugano is in two hours and fifteen minutes.'
        By night: the same for the sunrise, 'The sun comes up in Lugano in five hours.'"""
        city = (item.get("cities") or self.cfg["cities"])[0]
        w = await self.sources.weather(city, self.cfg["units"])
        rises = [datetime.fromisoformat(x) for x in w["daily"]["sunrise"]]
        sset = datetime.fromisoformat(w["daily"]["sunset"][0])
        local = when.replace(tzinfo=None)
        if rises[0] <= local < sset:
            target, soon, later = sset, "sunset_soon", "sunset_in"
        else:
            target = rises[0] if local < rises[0] else (rises[1] if len(rises) > 1 else None)
            if target is None:
                return ""
            soon, later = "sunrise_soon", "sunrise_in"
        minutes = (target - local).total_seconds() / 60
        if minutes > 60:
            minutes = round(minutes / 5) * 5  # "two hours and fifteen minutes", not "...and thirteen"
        t = speech.clock(target.hour, target.minute, self.cfg["station"]["clock"])
        key = soon if minutes <= 30 else later
        line = P.pick(key, city=w["city"], left=speech.duration(max(1, minutes)), at=t, **ctx)
        return line[0].upper() + line[1:]

    async def _sun(self, P: Phrases, when: datetime, item) -> list[str]:
        style = self.cfg["station"]["clock"]
        out = []
        for i, city in enumerate(self._cities(item)):
            w = await self.sources.weather(city, self.cfg["units"])
            d = w["daily"]
            rise = [datetime.fromisoformat(x) for x in d["sunrise"]]
            sets = [datetime.fromisoformat(x) for x in d["sunset"]]
            local = when.replace(tzinfo=None)
            t = lambda x: speech.clock(x.hour, x.minute, style)  # noqa: E731
            if local >= sets[0]:
                out.append(P.pick("sun_night", city=w["city"], rise=t(rise[1])))
                continue
            key = "sun_morning" if local < rise[0] else "sun_day"
            line = P.pick(key, city=w["city"], rise=t(rise[0]), set=t(sets[0]))
            if i == 0 and d.get("daylight_duration"):
                line += " " + P.pick("sun_daylight", daylight=speech.duration(d["daylight_duration"][0] / 60))
            out.append(line)
        return out

    async def _news(self, P: Phrases, item, ctx, last: bool = True) -> tuple[list[str], list[str]]:
        feed = item["feed"]
        meta = self.cfg["feeds"][feed]
        topic = item.get("topic") or meta.get("topic") or feed.replace("_", " ")
        style = item.get("style") or meta.get("style")
        count = int(item.get("count", 3))
        max_age = float(item.get("max_age_hours", meta.get("max_age_hours", 24)))
        # variety: in local and country news, one sports story at most while there's other news
        max_sport = meta.get("max_sport", 1 if style in ("local", "country") else None)
        heads = await self._headlines(meta["feeds"], count, max_age, max_sport)

        # Not enough in English? Fill up from the fallback feeds (e.g. Italian press) in their own voice.
        fb = meta.get("fallback") or {}
        extra = []
        if fb.get("feeds") and len(heads) < int(fb.get("min", count)):
            extra = await self._headlines(fb["feeds"], max(1, count - len(heads)),
                                          float(fb.get("max_age_hours", max_age)), max_sport)
        if not heads and not extra:
            if item.get("say_if_empty", False):
                return [P.pick("news_none", topic=topic, **ctx)], []
            return [], []

        intro_key = next((k for k in (f"news_intro_{feed}", f"news_intro_{style}") if k in P.table), "news_intro")
        out = [P.pick(intro_key, topic=topic, **ctx)]
        for i, h in enumerate(heads):
            text = speech.clean(h["title"])
            if item.get("summaries"):
                summ = speech.clean(h["summary"]).split(". ")[0]
                if 20 < len(summ) < 260 and summ.lower() not in text.lower():
                    text += " " + summ.rstrip(".") + "."
            if i == 0:
                prefix = ""
            elif i == len(heads) - 1 and len(heads) > 2 and not extra:
                prefix = P.pick("news_last")
            else:
                prefix = P.pick("news_next")
            out.append(f"{prefix} {text}".strip())
        if extra:
            voice = fb.get("voice", "if_sara")
            lang = speech.voice_lang(voice)[:2]
            lead = P.pick("news_fallback_only" if not heads else "news_fallback_more", topic=topic, **ctx)
            out.append(lead)
            for i, h in enumerate(extra):
                prefix = "" if i == 0 else P.pick(f"news_next_{lang}") if f"news_next_{lang}" in P.table else ""
                out.append(speech.with_voice(f"{prefix} {speech.clean(h['title'], lang)}".strip(), voice))
        outro = P.pick("news_outro", topic=topic, **ctx) if last else ""  # sign off only after the last topic
        if outro:
            out.append(outro)
        return out, [h["key"] for h in heads + extra]

    async def _headlines(self, feeds: list, count: int, max_age: float, max_sport: int | None = None) -> list[dict]:
        seen = {**self.state.setdefault("seen_headlines", {}), **{k: 0 for k in getattr(self, "_used", [])}}
        heads = await self.sources.headlines(feeds, count, seen, max_age, avoid=getattr(self, "_used_titles", []),
                                             max_sport=max_sport)
        self._used_titles = getattr(self, "_used_titles", []) + [h["title"] for h in heads]
        self._used = getattr(self, "_used", []) + [h["key"] for h in heads]
        return heads


def mark_seen(state: dict, keys: list[str]) -> None:
    seen = state.setdefault("seen_headlines", {})
    now = time.time()
    for k in keys:
        seen[k] = now
    for k in [k for k, t in seen.items() if now - t > 3 * 86400]:
        del seen[k]
