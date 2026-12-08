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
            "cover": s.get("coverArt") or "",
            "created": s.get("created") or "",  # when it was added to the library
            "genre": s.get("genre") or "",
            "year": s.get("year") or 0,
            # ReplayGain from the file's tags (OpenSubsonic), used to play every song at the same loudness
            "track_gain": (s.get("replayGain") or {}).get("trackGain"),
        }

    async def cover_art(self, cover_id: str, size: int = 600) -> tuple[bytes, str] | None:
        """Cover image bytes and content type, or None."""
        if self._session is None:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))
        q = {**self._auth(), "id": cover_id, "size": size}
        q.pop("f")
        try:
            async with self._session.get(f"{self.url}/rest/getCoverArt", params=q) as r:
                ctype = r.headers.get("Content-Type", "")
                if r.status != 200 or not ctype.startswith("image/"):
                    return None
                return await r.read(), ctype
        except aiohttp.ClientError:
            return None

    async def lyrics(self, song: dict) -> dict | None:
        """{"synced": bool, "lines": [{"start": seconds or None, "text": str}]}, or None.

        The song's embedded or sidecar lyrics (OpenSubsonic getLyricsBySongId, synced when available),
        else the plain getLyrics by artist and title."""
        try:
            data = await self._get("getLyricsBySongId", id=song["id"])
            sets = (data.get("lyricsList") or {}).get("structuredLyrics") or []
            sets.sort(key=lambda x: not x.get("synced"))  # synced first
            for ly in sets:
                lines = [{"start": (ln["start"] / 1000 if ly.get("synced") and "start" in ln else None),
                          "text": ln.get("value", "")} for ln in ly.get("line", [])]
                if any(x["text"].strip() for x in lines):
                    return {"synced": bool(ly.get("synced")), "lines": lines}
        except NavidromeError:
            pass
        try:
            data = await self._get("getLyrics", artist=song.get("artist"), title=song.get("title"))
            text = (data.get("lyrics") or {}).get("value", "")
            if text.strip():
                return {"synced": False, "lines": [{"start": None, "text": t} for t in text.splitlines()]}
        except NavidromeError:
            pass
        return None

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

    async def playlist_names(self) -> list[str]:
        pls = (await self._get("getPlaylists")).get("playlists", {}).get("playlist", [])
        return [p["name"] for p in pls]

    async def starred(self) -> list[dict]:
        async def fetch():
            return (await self._get("getStarred2")).get("starred2", {}).get("song", [])
        return await self._cached("starred", 900, fetch)

    async def library(self) -> list[dict]:
        """Every song in the library (search3 with an empty query, 500 at a time). Cached 6 hours."""
        async def fetch():
            out, offset = [], 0
            while True:
                data = await self._get("search3", query="", songCount=500, songOffset=offset,
                                       artistCount=0, albumCount=0)
                page = (data.get("searchResult3") or {}).get("song", [])
                out += page
                if len(page) < 500 or offset > 200_000:
                    return out
                offset += 500
        return await self._cached("library", 6 * 3600, fetch)

    async def genre(self, genre: str) -> list[dict]:
        """Every song of a genre, 500 at a time. Cached 6 hours."""
        async def fetch():
            out, offset = [], 0
            while True:
                data = await self._get("getSongsByGenre", genre=genre, count=500, offset=offset)
                page = (data.get("songsByGenre") or {}).get("song", [])
                out += page
                if len(page) < 500 or offset > 100_000:
                    return out
                offset += 500
        return await self._cached(f"genre:{genre}", 6 * 3600, fetch)

    async def random(self, genre: str | None = None, size: int = 100) -> list[dict]:
        data = await self._get("getRandomSongs", size=size, genre=genre)
        return [x for x in (self._song(s) for s in data.get("randomSongs", {}).get("song", [])) if x]

    async def close(self) -> None:
        if self._session:
            await self._session.close()
