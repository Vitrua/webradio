"""Kugo's journey, as told on the radio.

Data comes from the same places vitrua.top uses:
  - the live state from the Kugo API (where he is, where he's going, arrival time, poll, cheers, weather);
  - the hand-written city facts inside the site's own script, found by reading the homepage;
  - for cities without a fact, a short Wikipedia summary, like the site does.

Each update is assembled from a few "beats" picked at random (progress, arrival time, a fact about his
destination, the weather where he is, the vote for his next stop, the latest cheer...), so no two sound alike.
"""
from __future__ import annotations

import logging
import random
import re
import time
import urllib.parse
from datetime import datetime

import aiohttp

from . import speech
from .countries import country_name, search_name
from .sources import WMO

log = logging.getLogger("radio.kugo")

VERBS = {"walk": ["waddling", "toddling", "walking"], "swim": ["paddling", "swimming"], "fly": ["flying", "soaring"]}
DEFAULTS = {"api": "https://kugo-api.vitruastudio.workers.dev/api/state", "site": "https://vitrua.top/",
            "say_site": "vitrua dot top", "traveler": "kugo"}


def big(n: float) -> str:
    """Numbers for speaking: 'one point two million', 'ninety-three thousand', 'seven hundred and twenty-two'."""
    n = int(round(n))
    if n >= 1_000_000:
        m = round(n / 1_000_000, 1)
        whole, dec = int(m), int(round((m - int(m)) * 10))
        return speech.num(whole) + (f" point {speech.num(dec)}" if dec else "") + " million"
    if n >= 1000:
        th, rest = divmod(n, 1000)
        return speech.num(th) + " thousand" + (" " + speech.num(rest) if rest and th < 10 else "")
    return speech.num(n)


def minutes_words(minutes: float) -> str:
    if minutes >= 48 * 60:
        return f"about {speech.num(round(minutes / 1440))} days"
    if minutes > 90:
        minutes = round(minutes / 5) * 5
    return speech.duration(max(1, minutes))


class Kugo:
    def __init__(self, cfg):
        self.cfg = cfg
        self._session: aiohttp.ClientSession | None = None
        self._state: tuple[float, dict] | None = None
        self._facts: tuple[float, dict] | None = None
        self._wiki: dict[int, str] = {}

    @property
    def kcfg(self) -> dict:
        return {**DEFAULTS, **(self.cfg.data.get("kugo") or {})}

    def _s(self) -> aiohttp.ClientSession:
        if self._session is None:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20),
                                                  headers={"User-Agent": "VitruaRadio/1.0 (+https://vitrua.top)"})
        return self._session

    async def close(self):
        if self._session:
            await self._session.close()

    # ---- data ----------------------------------------------------------
    async def state(self) -> dict:
        """{'traveler': {...}, 'cheers': [...], 'now': ms}. Cached for a minute."""
        if self._state and time.time() - self._state[0] < 60:
            return self._state[1]
        async with self._s().get(self.kcfg["api"]) as r:
            r.raise_for_status()
            data = await r.json(content_type=None)
        who = self.kcfg["traveler"]
        trav = next((t for t in data.get("travelers", []) if t.get("id") == who), None)
        if not trav:
            raise ValueError(f"traveler '{who}' not found in {self.kcfg['api']}")
        out = {"traveler": trav, "cheers": [c for c in data.get("cheers", []) if c.get("traveler") == who],
               "now": data.get("now", time.time() * 1000)}
        self._state = (time.time(), out)
        return out

    async def facts(self) -> dict[int, str]:
        """The site's hand-written city facts (keyed by GeoNames id), read from its JavaScript. Cached 6 h."""
        if self._facts and time.time() - self._facts[0] < 6 * 3600:
            return self._facts[1]
        site = self.kcfg["site"]
        facts: dict[int, str] = {}
        try:
            async with self._s().get(site) as r:
                html = await r.text()
            for src in dict.fromkeys(re.findall(r'src="([^"]+\.js)"', html)):
                async with self._s().get(urllib.parse.urljoin(site, src)) as r:
                    js = await r.text()
                start = js.find("{_comment:")
                if start < 0:
                    continue
                end = js.find("`}", start)
                for cid, text in re.findall(r"(\d+):`((?:[^`\\]|\\.)*)`", js[start:end + 2]):
                    facts[int(cid)] = text.replace("\\`", "`")
                break
        except Exception as e:
            log.warning("couldn't read the city facts from %s: %s", site, e)
            if self._facts:
                return self._facts[1]
        self._facts = (time.time(), facts)
        return facts

    async def describe(self, city: dict) -> str:
        """A fact about a city: the site's own, else the first sentences of its Wikipedia summary."""
        fact = (await self.facts()).get(int(city.get("id", 0)))
        if fact:
            return fact
        cid = int(city.get("id", 0))
        if cid in self._wiki:
            return self._wiki[cid]
        text = ""
        names = [city["name"]]
        if search_name(city.get("cc")):
            names.append(f"{city['name']}, {search_name(city.get('cc'))}")
        for name in names:
            text = await self._wiki_summary(name, near=city)
            if text:
                break
        if not text and city.get("lat") is not None and city.get("lon") is not None:
            # many towns share a name ("Springfield", "London"): ask Wikipedia what's at his destination
            title = await self._wiki_near(city)
            if title:
                text = await self._wiki_summary(title, near=city)
        self._wiki[cid] = text
        return text

    async def _wiki_summary(self, title: str, near: dict | None = None) -> str:
        try:
            url = "https://en.wikipedia.org/api/rest_v1/page/summary/" + urllib.parse.quote(title) + "?redirect=true"
            async with self._s().get(url) as r:
                if r.status != 200:
                    return ""
                d = await r.json(content_type=None)
        except Exception as e:
            log.info("wikipedia lookup for %s failed: %s", title, e)
            return ""
        if d.get("type") != "standard" or not d.get("extract"):
            return ""  # disambiguation pages and the like
        coords = d.get("coordinates") or {}
        if near and near.get("lat") is not None and coords.get("lat") is not None:
            if _km(near["lat"], near["lon"], coords["lat"], coords["lon"]) > 60:
                return ""  # a different place with the same name
        extract = re.sub(r"\s+([,.;])", r"\1", re.sub(r"\s+", " ", d["extract"])).strip()
        sentences = re.split(r"(?<=[.!?])\s+", extract)
        text = sentences[0]
        if len(sentences) > 1 and len(text) + len(sentences[1]) < 260:
            text += " " + sentences[1]
        return text

    async def _wiki_near(self, city: dict) -> str:
        """Title of the Wikipedia page for the place at the city's coordinates whose name matches."""
        params = {"action": "query", "list": "geosearch", "gscoord": f"{city['lat']}|{city['lon']}",
                  "gsradius": "10000", "gslimit": "20", "format": "json"}
        try:
            async with self._s().get("https://en.wikipedia.org/w/api.php", params=params) as r:
                found = (await r.json(content_type=None)).get("query", {}).get("geosearch", [])
        except Exception as e:
            log.info("wikipedia geosearch for %s failed: %s", city["name"], e)
            return ""
        name = city["name"].lower()
        for page in found:  # nearest first
            title = page.get("title", "")
            if title.lower() == name or title.lower().startswith(name + ","):
                return title
        return ""

    # ---- the story -----------------------------------------------------
    @staticmethod
    def _position(trav: dict, at_ms: float) -> tuple[float, str]:
        """(fraction of the distance covered, travel mode) at a moment, as the site computes it."""
        leg = trav["leg"]
        span = max(1, leg["arriveAt"] - leg["departAt"])
        f = min(1.0, max(0.0, (at_ms - leg["departAt"]) / span))
        segs = leg.get("segments") or [{"mode": "walk", "d0": 0, "d1": 1, "t0": 0, "t1": 1}]
        seg = next((s for s in segs if f <= s["t1"]), segs[-1])
        part = (f - seg["t0"]) / (seg["t1"] - seg["t0"]) if seg["t1"] > seg["t0"] else 1
        return seg["d0"] + part * (seg["d1"] - seg["d0"]), seg.get("mode", "walk")

    def _when_words(self, at: datetime, now: datetime) -> str:
        t = speech.clock(at.hour, at.minute, self.cfg["station"]["clock"])
        days = (at.date() - now.date()).days
        if days <= 0:
            return f"tonight at {t}" if at.hour >= 18 else f"this afternoon at {t}" if at.hour >= 12 else f"at {t}"
        if days == 1:
            return f"tomorrow morning at {t}" if at.hour < 12 else f"tomorrow at {t}"
        return f"on {speech.DAYS[at.weekday()]} at {t}"

    async def compose(self, P, when: datetime, item: dict, ctx: dict, memory: dict) -> list[str]:
        st = await self.state()
        trav, leg = st["traveler"], st["traveler"]["leg"]
        tz = self.cfg.tz
        at_ms = when.timestamp() * 1000
        frac, mode = self._position(trav, at_ms)
        arrived = leg.get("waiting") or at_ms >= leg["arriveAt"]
        name, src, dst = trav.get("name", "Kugo"), leg["from"], leg["to"]
        site = self.kcfg["say_site"]
        a = {**ctx, "name": name, "from": src["name"], "to": dst["name"], "site": site,
             "verb": random.choice(VERBS.get(mode, VERBS["walk"])), "arrived": arrived}

        out = [P.pick("kugo_intro", **a)]
        if arrived:
            out.append(P.pick("kugo_arrived", **a))
        else:
            left_km = leg["distanceKm"] * (1 - frac)
            a.update(pct=speech.num(round(frac * 100)), left_km=big(left_km) if left_km >= 1 else "less than one",
                     done_km=big(leg["distanceKm"] * frac), total_km=big(leg["distanceKm"]))
            out.append(P.pick("kugo_travel", **a))
            out.append(P.pick("kugo_almost" if left_km < 3 else "kugo_progress", **a))
            eta = datetime.fromtimestamp(leg["arriveAt"] / 1000, tz)
            a.update(eta=self._when_words(eta, when), eta_in=minutes_words((leg["arriveAt"] - at_ms) / 60000))
            out.append(P.pick("kugo_eta", **a))

        # optional beats, a different handful each time
        beats = {
            "city": 5 if memory.get("last_fact_city") != dst["id"] else 1,
            "weather": 3, "stats": 2, "poll": 4, "options": 2, "cheer": 2, "boost": 3, "departed": 1,
            "speed": 2, "terrain": 2, "memory": 2,
        }
        exclusive = {"poll": "options", "options": "poll"}  # two ways of talking about the vote: one per update
        n = int(item.get("extras", random.choice([2, 3, 3, 4])))
        chosen: list[str] = []
        pool = dict(beats)
        while pool and len(chosen) < n:
            k = random.choices(list(pool), weights=list(pool.values()))[0]
            pool.pop(k)
            pool.pop(exclusive.get(k, ""), None)
            line = await self._beat(k, P, trav, st, when, a, memory)
            if line:
                chosen.append(line)
        out += chosen
        out.append(P.pick("kugo_outro", **a))
        return [_cap(p) for p in out if p]

    async def _beat(self, kind, P, trav, st, when, a, memory) -> str:
        leg = trav["leg"]
        dst = leg["to"]
        if kind == "city":
            fact = await self.describe(dst)
            lines = []
            if dst.get("pop"):
                country = country_name(dst.get("cc"))
                lines.append(P.pick("kugo_city_size", pop=big(dst["pop"]), country=country, **a) if country
                             else P.pick("kugo_city_size_short", pop=big(dst["pop"]), **a))
            if fact:
                lines.append(P.pick("kugo_fact", fact=fact.rstrip("."), **a))
                memory["last_fact_city"] = dst["id"]
            return " ".join(lines)
        if kind == "weather":
            w = trav.get("weather") or {}
            if "temp" not in w:
                return ""
            line = P.pick("kugo_weather", temp=speech.num(round(w["temp"])),
                          cond=WMO.get(int(w.get("code", 0)), "mixed weather"), **a)
            code, temp = int(w.get("code", 0)), w["temp"]
            mood = ("kugo_mood_rain" if code >= 51 and code not in (71, 73, 75, 77, 85, 86) else
                    "kugo_mood_snow" if code in (71, 73, 75, 77, 85, 86) else
                    "kugo_mood_cold" if temp < 4 else
                    "kugo_mood_night" if not w.get("isDay", True) else
                    "kugo_mood_nice" if code <= 2 and 8 <= temp <= 26 else "")
            return line + (" " + P.pick(mood, **a) if mood else "")
        if kind == "stats":
            s = trav.get("stats") or {}
            frac, _ = self._position(trav, when.timestamp() * 1000)
            total = s.get("kmTravelledBefore", 0) + leg["distanceKm"] * frac
            stops = trav.get("stops") or []
            first = stops[0]["city"]["name"] if stops else ""
            return P.pick("kugo_stats", km=big(total), cities=speech.num(int(s.get("citiesVisited", len(stops)))),
                          first=first, **a)
        if kind == "poll":
            poll = trav.get("poll") or {}
            if poll.get("next"):
                return P.pick("kugo_poll_decided", next=poll["next"].get("name", ""), **a)
            opts = poll.get("options") or []
            if not opts or poll.get("closed"):
                return ""
            close = minutes_words(max(1, (poll["closesAt"] - when.timestamp() * 1000) / 60000))
            if not poll.get("totalVotes"):
                names = [o["city"]["name"] for o in opts[:3]]
                choices = ", ".join(names[:-1]) + " or " + names[-1] if len(names) > 1 else names[0]
                return P.pick("kugo_poll_empty", choices=choices, closes=close, **a)
            best = max(o["votes"] for o in opts)
            leaders = [o for o in opts if o["votes"] == best]
            if len(leaders) > 1:
                return P.pick("kugo_poll_tie", a1=leaders[0]["city"]["name"], a2=leaders[1]["city"]["name"],
                              closes=close, **a)
            top = leaders[0]
            return P.pick("kugo_poll_lead", leader=top["city"]["name"], votes=speech.num(top["votes"]),
                          vote_word="vote" if top["votes"] == 1 else "votes", closes=close,
                          dist=big(top["distanceKm"]), compass=_compass(top.get("compass", "")), **a)
        if kind == "cheer":
            recent = [c for c in st["cheers"] if st["now"] - c.get("createdAt", 0) < 3 * 86400000]
            if not recent:
                return ""
            c = random.choice(recent[:3])
            msg = speech.clean(c.get("message", "")).rstrip(".!?")
            if not msg:
                return ""
            who = c.get("name") or ""
            who = "an anonymous fan" if not who or who.lower() == "anonymous" else who
            return P.pick("kugo_cheer", who=who, message=msg, **a)
        if kind == "boost":
            mins = round(leg.get("boostMs", 0) / 60000)
            return P.pick("kugo_boost", minutes=speech.num(mins), **a) if mins >= 1 else ""
        if kind == "speed":
            frac, mode = self._position(trav, when.timestamp() * 1000)
            speed = (trav.get("speeds") or {}).get(mode)
            if not speed or a.get("arrived"):
                return ""
            key = {"swim": "kugo_speed_swim", "fly": "kugo_speed_fly"}.get(mode, "kugo_speed")
            return P.pick(key, speed=_decimal(speed), **a)
        if kind == "terrain":
            ter = trav.get("terrain") or {}
            options = []
            if ter.get("coast") and _direction(ter.get("seaDir")):
                options.append(("kugo_terrain_coast", {"sea_dir": _direction(ter.get("seaDir"))}))
            if ter.get("water") and _direction(ter.get("waterDir")):
                options.append(("kugo_terrain_water", {"water_dir": _direction(ter.get("waterDir"))}))
            if ter.get("climate"):
                options.append(("kugo_terrain_climate", {"climate": str(ter["climate"]).lower()}))
            if not options:
                return ""
            key, extra = random.choice(options)
            return P.pick(key, **extra, **a)
        if kind == "memory":
            facts = await self.facts()
            here = {leg["to"]["id"], leg["from"]["id"]}
            past = [s["city"] for s in (trav.get("stops") or [])
                    if s["city"]["id"] in facts and s["city"]["id"] not in here]
            past = [c for c in past if c["id"] != memory.get("last_memory")] or past
            if not past:
                return ""
            city = random.choice(past)
            memory["last_memory"] = city["id"]
            return P.pick("kugo_memory", past=city["name"], past_fact=facts[city["id"]].rstrip("."), **a)
        if kind == "options":
            poll = trav.get("poll") or {}
            opts = poll.get("options") or []
            if poll.get("next") or poll.get("closed") or len(opts) < 2:
                return ""
            parts = []
            for o in opts[:4]:
                d = _compass(o.get("compass", ""))
                parts.append(f"{o['city']['name']} to the {d}" if d else o["city"]["name"])
            text = ", ".join(parts[:-1]) + ", or " + parts[-1]
            return P.pick("kugo_options", options=text, **a)
        if kind == "departed":
            ago = (when.timestamp() * 1000 - leg["departAt"]) / 60000
            return P.pick("kugo_departed", ago=minutes_words(ago), **a) if ago > 0 else ""
        return ""

    async def arrival(self, P, when: datetime, ctx: dict, memory: dict) -> list[str]:
        """A short special report, once, right after he reaches a city (checked between songs)."""
        st = await self.state()
        trav, leg = st["traveler"], st["traveler"]["leg"]
        at_ms = when.timestamp() * 1000
        if leg.get("waiting") or at_ms >= leg["arriveAt"]:
            city, arrived_at = leg["to"], leg["arriveAt"]
        else:
            stops = trav.get("stops") or []
            if not stops:
                return []
            city, arrived_at = stops[-1]["city"], stops[-1].get("arrivedAt", 0)
        key = f"{city['id']}@{int(arrived_at)}"
        first_run = "last_arrival" not in memory
        if memory.get("last_arrival") == key:
            return []
        memory["last_arrival"] = key
        if first_run or at_ms - arrived_at > 2 * 3600 * 1000:  # old news, or just started up
            return []
        a = {**ctx, "name": trav.get("name", "Kugo"), "city": city["name"], "site": self.kcfg["say_site"]}
        out = [P.pick("kugo_arrival", **a)]
        fact = await self.describe(city)
        if fact:
            out.append(P.pick("kugo_fact", fact=fact.rstrip("."), to=city["name"], **a))
        out.append(P.pick("kugo_arrival_vote", **a))
        return [_cap(p) for p in out if p]


def _compass(c: str) -> str:
    return {"N": "north", "S": "south", "E": "east", "W": "west", "NE": "north-east", "NW": "north-west",
            "SE": "south-east", "SW": "south-west"}.get(c, "")


def _cap(text: str) -> str:
    return text[:1].upper() + text[1:]


def _km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    import math
    p = math.pi / 180
    a = (math.sin((lat2 - lat1) * p / 2) ** 2
         + math.cos(lat1 * p) * math.cos(lat2 * p) * math.sin((lon2 - lon1) * p / 2) ** 2)
    return 12742 * math.asin(math.sqrt(a))


def _decimal(x: float) -> str:
    """4.8 -> 'four point eight', 35 -> 'thirty-five'."""
    whole, dec = int(x), int(round((x - int(x)) * 10))
    if dec == 10:
        whole, dec = whole + 1, 0
    return speech.num(whole) + (f" point {speech.num(dec)}" if dec else "")


def _direction(d) -> str:
    """'SW' or a bearing in degrees -> 'south-west'."""
    if d is None or d == "":
        return ""
    if isinstance(d, (int, float)):
        names = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]
        d = names[int((float(d) % 360 + 22.5) // 45) % 8]
    return _compass(str(d).upper())
