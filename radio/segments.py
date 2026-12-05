"""Writes the script of a spoken segment. Each block returns paragraphs of plain text."""
from __future__ import annotations

import logging
import random
import time
from datetime import datetime

from . import speech
from .sources import WMO
from .speech import Phrases


def _cond(code) -> str:
    return WMO.get(int(code or 0), "mixed conditions")

log = logging.getLogger("radio.segments")

# Every list is a pool; one line is drawn at random, never the same one twice in a row.
# Override or extend any key under `phrases:` in radio.yaml.
DEFAULT_PHRASES: dict[str, list[str]] = {
    "greeting": [
        "Good {part}! It's {time} on {date}, and this is {station}.",
        "Hello and good {part}. {date}, {time}, here on {station}.",
        "It's {time}, good {part}, you're tuned to {station}.",
        "Good {part}, everyone. The time is {time}, on this {weekday}.",
        "Hi there, it's {time} on {station}. Hope your {weekday} {part} is going well.",
    ],
    "time": ["It's {time}.", "The time right now is {time}.", "Time check: {time}.", "{time} on {station}."],
    "station_id": [
        "You're listening to {station}.",
        "This is {station}. Stay tuned.",
        "{station}, your music, all day long.",
        "Back to the music, here on {station}.",
        "Stay with us, more music is on the way.",
    ],
    "weather_intro": [
        "Let's take a look at the weather.",
        "Here's your weather update.",
        "Time for the weather.",
        "Now, the weather.",
        "A quick look outside, with the weather.",
    ],
    "weather_now": [
        "In {city}, it's currently {temp} degrees with {cond}.",
        "{city} right now: {temp} degrees and {cond}.",
        "Over in {city}, we have {cond} and {temp} degrees.",
        "It's {temp} degrees in {city} at the moment, with {cond}.",
    ],
    "weather_feels": ["It feels more like {feels}.", "But it feels like {feels}."],
    "weather_today": [
        "Today's high is {high}, with a low of {low}.",
        "Expect a high of {high} and a low of {low} today.",
        "Temperatures today between {low} and {high}.",
    ],
    "weather_tomorrow": [
        "Tomorrow brings {cond}, with a high of {high} and a low of {low}.",
        "Looking ahead to tomorrow: {cond}, from {low} up to {high} degrees.",
        "For tomorrow, expect {cond} and a high of {high}.",
    ],
    "weather_rain": [
        "There's a {pop} percent chance of rain, so maybe keep an umbrella handy.",
        "Chance of precipitation: {pop} percent.",
        "Rain chances are around {pop} percent.",
    ],
    "weather_wind": ["It's windy too, with gusts around {wind} {wind_unit}.", "Winds are blowing at {wind} {wind_unit}."],
    "sun_day": [
        "In {city}, the sun rose at {rise} and will set at {set}.",
        "Sunset in {city} today is at {set}, after a sunrise at {rise}.",
        "{city} gets the sun from {rise} until {set} today.",
    ],
    "sun_morning": [
        "In {city}, the sun rises at {rise} and sets at {set}.",
        "Sunrise in {city} is at {rise}, sunset at {set}.",
        "{city} sees the sun come up at {rise}, and go down at {set}.",
    ],
    "sun_night": [
        "Tomorrow, the sun rises in {city} at {rise}.",
        "Sunrise tomorrow in {city}: {rise}.",
        "In {city}, look for tomorrow's sunrise at {rise}.",
    ],
    "sun_daylight": ["That's {daylight} of daylight.", "Altogether, {daylight} of daylight today."],
    "news_intro": [
        "Here are the latest {topic} headlines.",
        "Let's catch up on {topic} news.",
        "Time for some {topic} news.",
        "What's happening in {topic}? Here's the roundup.",
    ],
    "news_intro_world": [
        "Now, the news from around the world.",
        "Here's what's happening around the globe.",
        "Time for the world headlines.",
        "Let's check in on the world news.",
    ],
    "news_intro_swiss": [
        "Now, news from Switzerland.",
        "Here's what's making headlines in Switzerland.",
        "Closer to home, the Swiss news.",
        "Let's see what's happening around Switzerland.",
    ],
    "news_intro_anime": [
        "Calling all otaku! Here's the latest from the world of anime.",
        "Time for anime news. Grab your snacks.",
        "What's new in anime and manga? Let's find out.",
        "Your anime update, fresh off the press.",
        "And now, the anime corner.",
    ],
    "news_intro_games": [
        "Controllers down for a moment, it's gaming news time.",
        "Level up with the latest video game headlines.",
        "Here's what's new in the world of games.",
        "Press start on today's gaming news.",
        "Gamers, this one's for you. The latest from the gaming world.",
    ],
    "news_intro_tech": [
        "Now, a byte of tech news.",
        "Here's what's new in technology.",
        "Time for the tech headlines.",
    ],
    "news_next": ["Also,", "Meanwhile,", "In other news,", "Next up,", "", "And,"],
    "news_last": ["And finally,", "Last one,", "One more,", "To wrap up,"],
    "news_outro": [
        "That's the {topic} news for now.",
        "And that's your {topic} update.",
        "More {topic} news later today.",
        "",
    ],
    "news_none": ["No fresh {topic} news right now. Back to the music."],
    "back_announce": [
        "That was {title}, by {artist}.",
        "You just heard {artist}, with {title}.",
        "{title}, from {artist}.",
        "That's {artist}, and {title}.",
        "Before that, {artist} with {title}.",
    ],
    "up_next": [
        "Coming up next, {title} by {artist}.",
        "Next, it's {artist}.",
        "Up next on {station}, {artist} with {title}.",
        "Stay tuned for {title}.",
    ],
}


class SegmentWriter:
    def __init__(self, cfg, sources, state: dict):
        self.cfg = cfg
        self.sources = sources
        self.state = state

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

    async def write(self, rule: dict, when: datetime, prev_song=None, next_song=None) -> tuple[list[str], list[str]]:
        """Returns (paragraphs, headline keys to mark as read)."""
        P = self.phrases()
        ctx = self._ctx(when)
        paragraphs: list[str] = []
        used_keys: list[str] = []
        content = 0  # blocks with real content (not just greetings)
        for item in rule["_items"]:
            kind = item["type"]
            try:
                if kind == "greeting":
                    paragraphs.append(P.pick("greeting", **ctx))
                elif kind == "time":
                    paragraphs.append(P.pick("time", **ctx))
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
                    paras, keys = await self._news(P, item, ctx)
                    paragraphs += paras
                    used_keys += keys
                    content += bool(keys)
                elif kind == "back_announce":
                    if prev_song:
                        line = P.pick("back_announce", title=prev_song["title"], artist=prev_song["artist"], **ctx)
                        if next_song and random.random() < item.get("up_next_chance", 0.5):
                            line += " " + P.pick("up_next", title=next_song["title"], artist=next_song["artist"], **ctx)
                        paragraphs.append(line)
                        content += 1
                else:
                    log.warning("segment '%s': unknown block type '%s'", rule["name"], kind)
            except Exception as e:
                log.warning("segment '%s': block '%s' failed: %s", rule["name"], kind, e)
        paragraphs = [speech.clean(p) for p in paragraphs if p and p.strip()]
        if not content:
            return [], []
        return paragraphs, used_keys

    # ---- blocks --------------------------------------------------------
    def _cities(self, item) -> list:
        return item.get("cities") or self.cfg["cities"]

    async def _weather(self, P: Phrases, when: datetime, item) -> list[str]:
        units = self.cfg["units"]
        wind_unit = "miles per hour" if units.get("wind") == "mph" else "kilometers per hour"
        windy = 40 if units.get("wind") != "mph" else 25
        evening = when.hour >= 17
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
            out.append(" ".join(lines))
        return out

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

    async def _news(self, P: Phrases, item, ctx) -> tuple[list[str], list[str]]:
        feed = item["feed"]
        topic = item.get("topic") or feed.replace("_", " ")
        seen = self.state.setdefault("seen_headlines", {})
        heads = await self.sources.headlines(self.cfg["feeds"][feed], int(item.get("count", 3)), seen,
                                             float(item.get("max_age_hours", 24)))
        if not heads:
            if item.get("say_if_empty", False):
                return [P.pick("news_none", topic=topic, **ctx)], []
            return [], []
        intro_key = f"news_intro_{feed}" if f"news_intro_{feed}" in P.table else "news_intro"
        out = [P.pick(intro_key, topic=topic, **ctx)]
        for i, h in enumerate(heads):
            text = speech.clean(h["title"])
            if item.get("summaries"):
                summ = speech.clean(h["summary"]).split(". ")[0]
                if 20 < len(summ) < 260 and summ.lower() not in text.lower():
                    text += " " + summ.rstrip(".") + "."
            if i == 0:
                prefix = ""
            elif i == len(heads) - 1 and len(heads) > 2:
                prefix = P.pick("news_last")
            else:
                prefix = P.pick("news_next")
            out.append(f"{prefix} {text}".strip())
        outro = P.pick("news_outro", topic=topic, **ctx)
        if outro:
            out.append(outro)
        return out, [h["key"] for h in heads]


def mark_seen(state: dict, keys: list[str]) -> None:
    seen = state.setdefault("seen_headlines", {})
    now = time.time()
    for k in keys:
        seen[k] = now
    for k in [k for k, t in seen.items() if now - t > 3 * 86400]:
        del seen[k]
