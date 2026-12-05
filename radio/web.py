"""HTTP side: the stream, a small player page and a JSON API."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from pathlib import Path

from aiohttp import web

log = logging.getLogger("radio.web")
METAINT = 16000
STATIC = Path(__file__).parent / "static"


def _public(item: dict | None, now: float) -> dict | None:
    if not item:
        return None
    out = {k: item.get(k) for k in ("id", "kind", "title", "artist", "start", "end")}
    if item["kind"] == "song":
        out["album"] = item["song"].get("album", "")
    else:
        out["text"] = item.get("text", "")
    out["elapsed"] = max(0.0, now - item["start"])
    return out


def _icy_block(title: str | None) -> bytes:
    if title is None:
        return b"\0"
    meta = f"StreamTitle='{title.replace(chr(39), '')}';".encode("utf-8")[:4000]
    blocks = -(-len(meta) // 16)
    return bytes([blocks]) + meta.ljust(blocks * 16, b"\0")


def build_app(cfg, planner, broadcaster, tts, sports=None) -> web.Application:
    app = web.Application()
    routes = web.RouteTableDef()

    @routes.get("/")
    async def index(_):
        return web.FileResponse(STATIC / "index.html")

    @routes.get("/healthz")
    async def health(_):
        return web.json_response({"ok": True, "planner_error": planner.last_error})

    @routes.get("/stream.mp3")
    @routes.get("/stream")
    async def stream(request: web.Request):
        icy = request.headers.get("Icy-MetaData") == "1"
        headers = {
            "Content-Type": "audio/mpeg",
            "Cache-Control": "no-cache, no-store",
            "icy-name": cfg["station"]["name"],
            "icy-br": str(cfg["station"]["bitrate"]),
        }
        if icy:
            headers["icy-metaint"] = str(METAINT)
        resp = web.StreamResponse(headers=headers)
        await resp.prepare(request)
        lst = broadcaster.add(icy)
        log.info("listener joined (%d now)", len(broadcaster.listeners))
        try:
            while True:
                try:
                    data = await asyncio.wait_for(lst.queue.get(), timeout=5)
                except asyncio.TimeoutError:
                    if lst.dropped:
                        break
                    continue
                if not icy:
                    await resp.write(data)
                    continue
                while data:  # interleave ICY metadata every METAINT bytes
                    room = METAINT - lst.since_meta
                    part, data = data[:room], data[room:]
                    await resp.write(part)
                    lst.since_meta += len(part)
                    if lst.since_meta == METAINT:
                        lst.since_meta = 0
                        item = broadcaster.on_air
                        title = f"{item['artist']} - {item['title']}" if item else cfg["station"]["name"]
                        await resp.write(_icy_block(None if title == lst.sent_title else title))
                        lst.sent_title = title
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            broadcaster.remove(lst)
            log.info("listener left (%d now)", len(broadcaster.listeners))
        return resp

    @routes.get("/api/now")
    async def now(_):
        t = time.time()
        up = planner.upcoming(t, 6)
        on_air = up[0] if up and up[0]["start"] <= t else None
        nxt = up[1:] if on_air else up
        return web.json_response({
            "station": cfg["station"]["name"],
            "server_time": t,
            "on_air": _public(on_air, t),
            "next": [_public(i, t) for i in nxt],
            "history": [_public(i, t) for i in reversed(planner.history(t, 8))],
            "listeners": len(broadcaster.listeners),
            "streaming": bool(broadcaster.task and not broadcaster.task.done()),
            "planner_error": planner.last_error,
            "segments": [s["name"] for s in cfg["segments"]],
            "matches": [{
                "home": m["home"]["name"], "away": m["away"]["name"],
                "home_score": m["home"]["score"], "away_score": m["away"]["score"],
                "start": m["start"], "state": m["state"], "detail": m["detail"], "competition": m["competition"],
            } for m in sorted((sports.matches.values() if sports else []), key=lambda m: m["start"])],
        })

    @routes.post("/api/replan")
    async def replan(_):
        await planner.replan()
        asyncio.create_task(planner.extend(bool(broadcaster.listeners)))
        return web.json_response({"ok": True})

    @routes.post("/api/preview/{name}")
    async def preview(request):
        try:
            path, text = await planner.preview(request.match_info["name"])
        except KeyError:
            raise web.HTTPNotFound(text="no segment with that name")
        except Exception as e:
            return web.json_response({"error": str(e)}, status=500)
        return web.json_response({"text": text, "audio": f"/api/audio/{os.path.basename(path)}"})

    @routes.get("/api/audio/{file}")
    async def audio(request):
        name = request.match_info["file"]
        if not re.fullmatch(r"[0-9a-f]{12}\.wav", name):
            raise web.HTTPNotFound()
        path = planner.data / "segments" / name
        if not path.exists():
            raise web.HTTPNotFound()
        return web.FileResponse(path)

    @routes.get("/api/voices")
    async def voices(_):
        return web.json_response(await asyncio.to_thread(tts.voices, cfg["voice"]))

    app.add_routes(routes)
    return app
