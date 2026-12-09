"""HTTP side: the stream, a small player page and a JSON API."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from datetime import datetime, timedelta
from pathlib import Path

from aiohttp import web

log = logging.getLogger("radio.web")
METAINT = 16000
STATIC = Path(__file__).parent / "static"


def _source_label(source: dict) -> str:
    """A music source in a few words: 'Shuffle', 'Morning' (a playlist), 'Favourites'..."""
    if not source or source.get("random"):
        return "Shuffle"
    if source.get("starred"):
        return "Favourites"
    for key in ("playlist", "genre", "artist", "album"):
        if source.get(key):
            v = source[key]
            return ", ".join(v) if isinstance(v, list) else str(v)
    return "Music"


def day_schedule(cfg, day) -> dict:
    """The day's programme: timed segments, with the music between them and what plays between songs."""
    wd = day.weekday()
    events = []
    for rule in cfg["segments"]:
        if wd not in rule["_days"] or rule.get("in_schedule") is False:
            continue
        for minute in rule["_at"]:
            events.append({"minute": minute, "kind": "segment", "name": rule.get("title") or rule["name"],
                           "on_time": (rule.get("timing") or cfg["transitions"]["segment_timing"]) == "duck",
                           "sometimes": float(rule.get("chance", 1.0)) < 1.0})
    events.sort(key=lambda e: e["minute"])
    # music: at midnight, whenever the programming block changes, and after a segment when the
    # next one is a while away
    blocks, prev = [], None
    for minute in range(0, 1440):
        label = _source_label(cfg.block_for(wd, minute).get("source", {}))
        if label != prev:
            blocks.append((minute, label))
            prev = label
    rows = []
    times = sorted({0, *(m for m, _ in blocks), *(e["minute"] for e in events)})
    seg_at = {}
    for e in events:
        seg_at.setdefault(e["minute"], []).append(e)
    for i, minute in enumerate(times):
        rows += seg_at.get(minute, [])
        until = times[i + 1] if i + 1 < len(times) else 1440
        if until - minute >= 60 or minute in dict(blocks) or minute == 0:
            label = _source_label(cfg.block_for(wd, minute).get("source", {}))
            rows.append({"minute": minute, "kind": "music", "name": label, "until": until})
    # merge music rows that follow each other with the same source
    merged = []
    for r in rows:
        if merged and r["kind"] == "music" and merged[-1]["kind"] == "music" and merged[-1]["name"] == r["name"]:
            merged[-1]["until"] = r["until"]
        else:
            merged.append(r)
    between = []
    for rule in cfg["segments"]:
        if rule.get("every_songs") and wd in rule["_days"]:
            n = int(rule["every_songs"])
            between.append({"name": rule["name"], "every": n})
    return {"date": day.isoformat(), "weekday": DAY_LABELS[wd], "rows": merged, "between_songs": between}


DAY_LABELS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def _public(item: dict | None, now: float) -> dict | None:
    if not item:
        return None
    out = {k: item.get(k) for k in ("id", "kind", "title", "artist", "start", "end")}
    if item["kind"] == "song":
        out["album"] = item["song"].get("album", "")
        out["year"] = item["song"].get("year") or None
        out["cover"] = f"art/{item['song']['cover']}" if item["song"].get("cover") else None
        out["song_id"] = item["song"].get("id")
        out["src_offset"] = float(item.get("src_offset", 0))
    else:
        out["text"] = item.get("text", "")
    out["elapsed"] = max(0.0, now - item["start"])
    return out


def _icy_block(title: str | None, url: str = "") -> bytes:
    if title is None:
        return b"\0"
    meta = f"StreamTitle='{title.replace(chr(39), '')}';"
    if url:  # many players show this picture (the song's cover) next to the title
        meta += f"StreamUrl='{url.replace(chr(39), '')}';"
    meta = meta.encode("utf-8")[:4000]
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
            "icy-genre": "Various",
            "icy-description": "Personal radio with music from Navidrome",
        }
        if cfg["station"].get("public_url"):
            headers["icy-url"] = cfg["station"]["public_url"]
        if icy:
            headers["icy-metaint"] = str(METAINT)
        resp = web.StreamResponse(headers=headers)
        await resp.prepare(request)
        was_listening = broadcaster.listening()
        lst = broadcaster.add(icy)
        log.info("listener joined (%d now)", len(broadcaster.listeners))
        if not was_listening and planner.planned_idle():
            # the next minutes were planned for nobody (no announcements): plan them again, for you
            async def relisten():
                await planner.replan(after=time.time() + 20)
                await planner.extend(True)
            asyncio.create_task(relisten())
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
                        await resp.write(_icy_block(None if title == lst.sent_title else title, _art_url(item)))
                        lst.sent_title = title
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            broadcaster.remove(lst)
            log.info("listener left (%d now)", len(broadcaster.listeners))
        return resp

    def _art_url(item: dict | None) -> str:
        """Public URL of the cover of the song on air, for players that show the ICY StreamUrl."""
        base = (cfg["station"].get("public_url") or "").rstrip("/")
        if not base or not item or item.get("kind") != "song" or not item["song"].get("cover"):
            return ""
        key = os.environ.get("RADIO_STREAM_KEY", "")
        return f"{base}/art/{item['song']['cover']}.jpg" + (f"?key={key}" if key else "")

    art_cache: dict[str, tuple[bytes, str]] = {}

    @routes.get("/art/{cover}")
    @routes.get("/api/art/{cover}")
    async def art(request):
        cover = re.sub(r"\.(jpe?g|png|webp)$", "", request.match_info["cover"])
        if not re.fullmatch(r"[\w.-]{1,120}", cover):
            raise web.HTTPNotFound()
        hit = art_cache.get(cover)
        if not hit:
            hit = await planner.nav.cover_art(cover)
            if not hit:
                raise web.HTTPNotFound()
            if len(art_cache) > 50:
                art_cache.pop(next(iter(art_cache)))
            art_cache[cover] = hit
        return web.Response(body=hit[0], content_type=hit[1], headers={"Cache-Control": "public, max-age=86400"})

    lyrics_cache: dict[str, dict | None] = {}

    @routes.get("/api/lyrics")
    async def lyrics(_):
        """Lyrics of the song on air; synced lines carry their time in the song."""
        item = broadcaster.on_air or next((i for i in planner.upcoming(time.time(), 1)
                                           if i["start"] <= time.time()), None)
        if not item or item.get("kind") != "song":
            return web.json_response({"song_id": None})
        sid = item["song"]["id"]
        if sid not in lyrics_cache:
            if len(lyrics_cache) > 30:
                lyrics_cache.pop(next(iter(lyrics_cache)))
            lyrics_cache[sid] = await planner.nav.lyrics(item["song"])
        return web.json_response({"song_id": sid, "lyrics": lyrics_cache[sid]})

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

    @routes.get("/api/schedule")
    async def schedule(request):
        try:
            offset = max(-1, min(6, int(request.query.get("day", "0"))))
        except ValueError:
            offset = 0
        day = (datetime.now(cfg.tz) + timedelta(days=offset)).date()
        out = day_schedule(cfg, day)
        before = int(cfg["countdown"].get("minutes_before", 90))
        for ev in planner.countdowns:  # "radio countdown" appointments: the alarm, and when the countdown starts
            if ev["start"].date() == day:
                m = ev["start"].hour * 60 + ev["start"].minute
                out["rows"].append({"minute": m, "kind": "alarm", "name": ev["name"] or "Appointment",
                                    "countdown_from": max(0, m - before)})
        out["rows"].sort(key=lambda r: (r["minute"], r["kind"] != "alarm"))
        return web.json_response(out)

    @routes.post("/api/replan")
    async def replan(_):
        await planner.replan()
        asyncio.create_task(planner.extend(broadcaster.listening()))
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
