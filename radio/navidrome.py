"""Minimal Subsonic API client for Navidrome."""
from __future__ import annotations

import hashlib
import logging
import os
import re
import secrets
import time
import urllib.parse

import aiohttp

log = logging.getLogger("radio.navidrome")


class NavidromeError(RuntimeError):
    pass


_SECRET_PARAMS = re.compile(r"([?&](?:t|s|p|u)=)[^&\s'\"]*")


def redact(text: str) -> str:
    """Hide Subsonic login values (user, token, salt, password) in URLs before logging them."""
    return _SECRET_PARAMS.sub(r"\1***", text)


class Navidrome:
    def __init__(self, cfg: dict):
        self.update(cfg)
        self._session: aiohttp.ClientSession | None = None
        self._cache: dict[str, tuple[float, list[dict]]] = {}

    def update(self, cfg: dict) -> None:
        self.url = cfg["url"].rstrip("/")
        self.user = cfg["user"]
        self.password = cfg["password"]
        self.music_dir = cfg.get("music_dir") or ""
        self.nd_music_dir = cfg.get("navidrome_music_dir") or ""
        self._cache = {}

    def _auth(self) -> dict:
        salt = secrets.token_hex(6)
        token = hashlib.md5((self.password + salt).encode()).hexdigest()
        return {"u": self.user, "t": token, "s": salt, "v": "1.16.1", "c": "webradio", "f": "json"}

    async def _get(self, endpoint: str, **params) -> dict:
        if self._session is None:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))
        q = {**self._auth(), **{k: v for k, v in params.items() if v is not None}}
        try:
            async with self._session.get(f"{self.url}/rest/{endpoint}", params=q) as r:
                r.raise_for_status()
                data = (await r.json(content_type=None))["subsonic-response"]
        except aiohttp.ClientResponseError as e:  # its message would contain the URL with the token
            raise NavidromeError(f"{endpoint}: HTTP {e.status} {e.message}") from None
        except aiohttp.ClientError as e:
            raise NavidromeError(f"{endpoint}: {redact(str(e))}") from None
        if data.get("status") != "ok":
            raise NavidromeError(f"{endpoint}: {data.get('error', {}).get('message', data)}")
        return data

    def stream_url(self, song_id: str) -> str:
        q = {**self._auth(), "id": song_id, "format": "raw"}
        q.pop("f")
        return f"{self.url}/rest/stream?{urllib.parse.urlencode(q)}"

    def _song(self, s: dict) -> dict | None:
        if s.get("isDir") or not s.get("duration"):
            return None
        src = None
        if self.music_dir and s.get("path"):
            p = s["path"]
            if self.nd_music_dir and p.startswith(self.nd_music_dir):
                p = p[len(self.nd_music_dir):].lstrip("/")
            cand = os.path.join(self.music_dir, p.lstrip("/"))
            if os.path.isfile(cand):
                src = cand
        return {
            "id": s["id"],
            "title": s.get("title") or "Unknown title",
            "artist": s.get("artist") or s.get("displayArtist") or "Unknown artist",
            "album": s.get("album") or "",
            "duration": float(s["duration"]),
            "file": src,  # None -> streamed from Navidrome
        }

    async def _cached(self, key: str, ttl: float, fetch) -> list[dict]:
        hit = self._cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        songs = [x for x in (self._song(s) for s in await fetch()) if x]
        self._cache[key] = (time.time(), songs)
        return songs

    async def ping(self) -> None:
        await self._get("ping")

    async def playlist(self, name: str) -> list[dict]:
        async def fetch():
            pls = (await self._get("getPlaylists")).get("playlists", {}).get("playlist", [])
            match = next((p for p in pls if p["name"].lower() == name.lower()), None)
            if not match:
                raise NavidromeError(f"playlist '{name}' not found (is it public or owned by '{self.user}'?)")
            return (await self._get("getPlaylist", id=match["id"]))["playlist"].get("entry", [])
        return await self._cached(f"pl:{name.lower()}", 900, fetch)

    async def starred(self) -> list[dict]:
        async def fetch():
            return (await self._get("getStarred2")).get("starred2", {}).get("song", [])
        return await self._cached("starred", 900, fetch)

    async def random(self, genre: str | None = None, size: int = 100) -> list[dict]:
        data = await self._get("getRandomSongs", size=size, genre=genre)
        return [x for x in (self._song(s) for s in data.get("randomSongs", {}).get("song", [])) if x]

    async def close(self) -> None:
        if self._session:
            await self._session.close()
