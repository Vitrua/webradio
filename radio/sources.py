"""Live data for the spoken segments: Open-Meteo weather and RSS news."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time

import aiohttp
import feedparser

log = logging.getLogger("radio.sources")

WMO = {
    0: "clear skies", 1: "mostly clear skies", 2: "partly cloudy skies", 3: "overcast skies",
    45: "fog", 48: "freezing fog",
    51: "light drizzle", 53: "drizzle", 55: "heavy drizzle", 56: "freezing drizzle", 57: "freezing drizzle",
    61: "light rain", 63: "rain", 65: "heavy rain", 66: "freezing rain", 67: "freezing rain",
    71: "light snow", 73: "snow", 75: "heavy snow", 77: "snow grains",
    80: "a few showers", 81: "showers", 82: "heavy showers",
    85: "snow showers", 86: "heavy snow showers",
    95: "thunderstorms", 96: "thunderstorms with hail", 99: "thunderstorms with hail",
}

UA = {"User-Agent": "webradio/1.0 (personal internet radio)"}


class Sources:
    def __init__(self):
        self._session: aiohttp.ClientSession | None = None
        self._geo: dict[str, tuple[float, float, str]] = {}
        self._wx: dict[str, tuple[float, dict]] = {}

    def _s(self) -> aiohttp.ClientSession:
        if self._session is None:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20), headers=UA)
        return self._session

    async def close(self):
        if self._session:
            await self._session.close()

    # ---- weather -------------------------------------------------------
    async def locate(self, city) -> tuple[float, float, str]:
        if isinstance(city, dict):
            if "lat" in city and "lon" in city:
                return float(city["lat"]), float(city["lon"]), city.get("say") or city["name"]
            name, say = city["name"], city.get("say") or city["name"]
        else:
            name = say = str(city)
        if name not in self._geo:
            async with self._s().get("https://geocoding-api.open-meteo.com/v1/search",
                                     params={"name": name, "count": 1, "language": "en"}) as r:
                res = (await r.json()).get("results") or []
            if not res:
                raise ValueError(f"city '{name}' not found by the geocoder; give lat/lon in the config")
            self._geo[name] = (res[0]["latitude"], res[0]["longitude"], say)
        lat, lon, _ = self._geo[name]
        return lat, lon, say

    async def weather(self, city, units: dict) -> dict:
        lat, lon, say = await self.locate(city)
        key = f"{lat},{lon}"
        hit = self._wx.get(key)
        if hit and time.time() - hit[0] < 600:
            return {**hit[1], "city": say}
        params = {
            "latitude": lat, "longitude": lon, "timezone": "auto", "forecast_days": 2,
            "current": "temperature_2m,apparent_temperature,weather_code,wind_speed_10m,precipitation",
            "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,sunrise,sunset,daylight_duration",
            "temperature_unit": "fahrenheit" if units.get("temperature") == "fahrenheit" else "celsius",
            "wind_speed_unit": "mph" if units.get("wind") == "mph" else "kmh",
        }
        async with self._s().get("https://api.open-meteo.com/v1/forecast", params=params) as r:
            r.raise_for_status()
            d = await r.json()
        self._wx[key] = (time.time(), d)
        return {**d, "city": say}

    # ---- news ----------------------------------------------------------
    async def _feed(self, url: str) -> list[dict]:
        try:
            async with self._s().get(url) as r:
                r.raise_for_status()
                body = await r.read()
        except Exception as e:
            log.warning("feed %s failed: %s", url, e)
            return []
        parsed = await asyncio.to_thread(feedparser.parse, body)
        source = parsed.feed.get("title", "")
        out = []
        for e in parsed.entries:
            title = (e.get("title") or "").strip()
            if not title:
                continue
            ts = e.get("published_parsed") or e.get("updated_parsed")
            out.append({
                "title": title,
                "summary": e.get("summary") or "",
                "source": source,
                "ts": time.mktime(ts) if ts else 0,
                "key": hashlib.sha1(title.lower().encode()).hexdigest()[:16],
            })
        return out

    async def headlines(self, feeds: list, count: int, seen: dict, max_age_hours: float = 24) -> list[dict]:
        """Newest unseen headlines, taking turns between the feeds of a category."""
        urls = [f["url"] if isinstance(f, dict) else f for f in feeds]
        results = await asyncio.gather(*(self._feed(u) for u in urls))
        cutoff = time.time() - max_age_hours * 3600
        lists = []
        for items in results:
            fresh = [i for i in items if i["key"] not in seen and (i["ts"] == 0 or i["ts"] >= cutoff)]
            fresh.sort(key=lambda i: -i["ts"])
            lists.append(fresh)
        picked, keys = [], set()
        while len(picked) < count and any(lists):
            for lst in lists:
                while lst and lst[0]["key"] in keys:
                    lst.pop(0)
                if lst and len(picked) < count:
                    item = lst.pop(0)
                    keys.add(item["key"])
                    picked.append(item)
        return picked
