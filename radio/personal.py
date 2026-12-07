"""Your day: calendar events and birthday reminders, from an .ics file or URL.

The calendar is read from the merged calendar.ics your MagicMirror sync script writes: each event's title
starts with its calendar's emoji ("📅 •Dentist"), which tells personal events from birthdays, moon phases...
"""
from __future__ import annotations

import asyncio
import re
import logging
import time
from datetime import date, datetime, timedelta

import aiohttp
from icalendar import Calendar

log = logging.getLogger("radio.personal")

# What each calendar emoji means, matching the MagicMirror sync script. Override under `calendar.categories`.
DEFAULT_CATEGORIES = {
    "🏃‍♂️": {"name": "training", "type": "event"},
    "📅": {"name": "personal", "type": "event"},
    "🖼️": {"name": "events", "type": "event"},
    "🎈": {"name": "anniversaries", "type": "birthday"},
    "⚽": {"name": "Milan", "type": "skip"},       # live football already covers Milan
    "🌛": {"name": "moon phases", "type": "moon"},
}


class Personal:
    def __init__(self, cfg):
        self.cfg = cfg
        self._session: aiohttp.ClientSession | None = None
        self._ics_cache: tuple[float, list[dict]] | None = None

    def _s(self) -> aiohttp.ClientSession:
        if self._session is None:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
        return self._session

    async def close(self):
        if self._session:
            await self._session.close()

    # ---- calendar ------------------------------------------------------
    @property
    def ccfg(self) -> dict:
        return self.cfg.data.get("calendar") or {}

    def _categories(self) -> dict:
        cats = dict(DEFAULT_CATEGORIES)
        cats.update(self.ccfg.get("categories") or {})
        # longest prefixes first, so "🏃‍♂️" isn't mistaken for a shorter emoji
        return dict(sorted(cats.items(), key=lambda kv: -len(kv[0])))

    async def _read_ics(self) -> bytes:
        src = self.ccfg.get("ics", "")
        if not src:
            raise ValueError("calendar.ics is not set in radio.yaml")
        if src.startswith(("http://", "https://")):
            async with self._s().get(src) as r:
                r.raise_for_status()
                return await r.read()
        return await asyncio.to_thread(lambda: open(src, "rb").read())

    async def events(self) -> list[dict]:
        """All events in the file, with times in the station's time zone. Cached for 5 minutes."""
        if self._ics_cache and time.time() - self._ics_cache[0] < 300:
            return self._ics_cache[1]
        cal = Calendar.from_ical(await self._read_ics())
        tz = self.cfg.tz
        cats = self._categories()
        out = []
        for ev in cal.walk("VEVENT"):
            title = _plain(str(ev.get("SUMMARY", "")).strip())
            cat = {"name": "", "type": "event"}
            for emoji, c in cats.items():
                if title.startswith(_plain(emoji)):
                    cat = {"name": c.get("name", ""), "type": c.get("type", "event")}
                    title = title[len(_plain(emoji)):].lstrip(" •·-").strip()
                    break
            start = ev.get("DTSTART").dt if ev.get("DTSTART") else None
            end = ev.get("DTEND").dt if ev.get("DTEND") else None
            if start is None:
                continue
            all_day = not isinstance(start, datetime)
            if not all_day:
                start = start.replace(tzinfo=tz) if start.tzinfo is None else start.astimezone(tz)
                if isinstance(end, datetime):
                    end = end.replace(tzinfo=tz) if end.tzinfo is None else end.astimezone(tz)
            if end is None:
                end = start + (timedelta(days=1) if all_day else timedelta(hours=1))
            out.append({"title": title, "category": cat["name"], "type": cat["type"],
                        "all_day": all_day, "start": start, "end": end,
                        "description": str(ev.get("DESCRIPTION", "") or "")})
        self._ics_cache = (time.time(), out)
        return out

    async def countdowns(self, start: datetime, end: datetime) -> list[dict]:
        """Timed events marked "radio countdown" (in the title or the description) starting in [start, end].

        The marker is taken out of the name: "Dentist radio countdown" -> "Dentist"."""
        found = []
        for e in await self.events():
            if e["all_day"] or not COUNTDOWN.search(e["title"] + " " + e.get("description", "")):
                continue
            if start <= e["start"] <= end:
                name = COUNTDOWN.sub(" ", e["title"]).strip(" -–—:|()[]·•")
                found.append({"name": re.sub(r"\s{2,}", " ", name), "start": e["start"]})
        return sorted(found, key=lambda e: e["start"])

    async def on_day(self, day: date, types=("event",)) -> list[dict]:
        found = []
        for e in await self.events():
            if e["type"] not in types:
                continue
            if e["all_day"]:
                if e["start"] <= day < e["end"]:
                    found.append(e)
            elif e["start"].date() == day:
                found.append(e)
        return sorted(found, key=lambda e: (not e["all_day"], e["start"] if not e["all_day"] else datetime.min.time()))


COUNTDOWN = re.compile(r"[#\[(]?\bradio[\s_-]*count[\s_-]*down\b[\])]?", re.I)


def _plain(text: str) -> str:
    """Emoji may come with or without the invisible variation selector; ignore it when matching."""
    return text.replace("\ufe0f", "")
