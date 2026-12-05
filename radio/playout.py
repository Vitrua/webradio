"""The playout: a timeline of songs and spoken segments pinned to wall-clock time.

The planner keeps the timeline filled a few minutes ahead whether or not anyone is listening.
Planning is just metadata (plus rendering the occasional spoken segment), so it costs almost nothing;
audio is only decoded and encoded while somebody is connected (see streamer.py).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import secrets
import time
from datetime import datetime, timedelta
from pathlib import Path

from .segments import SegmentWriter, mark_seen

log = logging.getLogger("radio.playout")


class Planner:
    def __init__(self, cfg, nav, sources, tts, data_dir: str):
        self.cfg = cfg
        self.nav = nav
        self.tts = tts
        self.data = Path(data_dir)
        (self.data / "segments").mkdir(parents=True, exist_ok=True)
        self.state_file = self.data / "state.json"
        self.state = self._load_state()
        self.writer = SegmentWriter(cfg, sources, self.state)
        self._songs: dict[str, dict] = {}
        self._lock = asyncio.Lock()
        self.last_error = ""

    # ---- state ---------------------------------------------------------
    def _load_state(self) -> dict:
        try:
            st = json.loads(self.state_file.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            st = {}
        for k, v in {"items": [], "fired": {}, "recent_songs": [], "recent_artists": [],
                     "bags": {}, "counters": {}, "pending": None}.items():
            st.setdefault(k, v)
        return st

    def save(self) -> None:
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=1))
        os.replace(tmp, self.state_file)

    @property
    def items(self) -> list[dict]:
        return self.state["items"]

    # ---- queries used by the streamer and web UI -----------------------
    def item_at(self, t: float) -> dict | None:
        for it in self.items:
            if it["start"] <= t < it["end"]:
                return it
        return None

    def next_start_after(self, t: float) -> float | None:
        starts = [it["start"] for it in self.items if it["start"] > t]
        return min(starts) if starts else None

    def upcoming(self, t: float, n: int = 5) -> list[dict]:
        return [it for it in self.items if it["end"] > t][:n + 1]

    def history(self, t: float, n: int = 10) -> list[dict]:
        return [it for it in self.items if it["end"] <= t][-n:]

    # ---- planning ------------------------------------------------------
    async def extend(self, listening: bool) -> None:
        async with self._lock:
            now = time.time()
            self._prune(now)
            items = self.items
            if items and items[-1]["end"] > now - 2:
                cursor = items[-1]["end"]
            else:  # fresh start or back after downtime: only catch up on segments from the last 2 minutes
                cursor = now
                self.state["slots_checked_until"] = max(float(self.state.get("slots_checked_until") or 0), now - 120)
            horizon = now + float(self.cfg["station"]["lookahead_minutes"]) * 60
            try:
                while cursor < horizon:
                    cursor = await self._plan_next(cursor, listening)
                    self.save()
                self.last_error = ""
            except Exception as e:
                self.last_error = str(e)
                log.error("planning stopped: %s (will retry)", e)
            self.save()

    async def replan(self) -> None:
        """Forget everything not yet on air (after a config change)."""
        async with self._lock:
            keep_until = time.time() + 10
            dropped = [it for it in self.items if it["start"] > keep_until]
            self.state["items"] = [it for it in self.items if it["start"] <= keep_until]
            for it in dropped:
                if it.get("slot"):
                    self.state["fired"].pop(it["slot"], None)
                self._delete_file(it)
            self.state["pending"] = None
            # look for the dropped segments' times again, plus anything after what stays
            kept_end = self.items[-1]["end"] if self.items else None
            slot_times = [it["slot_time"] for it in dropped if it.get("slot_time")]
            self.state["slots_checked_until"] = min(slot_times + ([kept_end] if kept_end else [])) if (slot_times or kept_end) else None
            self.save()
            log.info("replan: dropped %d future items", len(dropped))

    def _prune(self, now: float) -> None:
        old = [it for it in self.items if it["end"] < now - 3600]
        for it in old:
            self._delete_file(it)
        self.state["items"] = [it for it in self.items if it["end"] >= now - 3600]
        fired = self.state["fired"]
        for k in [k for k, ts in fired.items() if ts < now - 3 * 86400]:
            del fired[k]

    def _delete_file(self, it: dict) -> None:
        f = it.get("file")
        if it["kind"] == "segment" and f:
            try:
                os.remove(f)
            except FileNotFoundError:
                pass

    def _add(self, item: dict) -> dict:
        item.setdefault("id", secrets.token_hex(4))
        self.items.append(item)
        return item

    def _local(self, t: float) -> datetime:
        return datetime.fromtimestamp(t, self.cfg.tz)

    async def _plan_next(self, cursor: float, listening: bool) -> float:
        tr = self.cfg["transitions"]
        local = self._local(cursor)
        block = self.cfg.block_for(local.weekday(), local.hour * 60 + local.minute)
        song = await self._take_song(block["source"])
        end = cursor + song["duration"]
        # look from where the last check stopped, so a time that fell inside a segment isn't missed
        since = float(self.state.get("slots_checked_until") or cursor)
        slots = self._slots_between(min(since, cursor), end)
        self.state["slots_checked_until"] = end

        if slots:
            T = slots[0][1]
            for _, _, key in slots:
                self.state["fired"][key] = time.time()
            prev = self._last_song()
            if T <= cursor:  # its time already came during a segment: speak now, song after
                self.state["pending"] = song
                seg_start = cursor
            elif tr["segment_timing"] == "fade" and T - cursor >= float(tr["min_song_seconds"]):
                self._add_song(song, cursor, T, fade=float(tr["fade_out_seconds"]))
                seg_start, prev = T, song
            elif tr["segment_timing"] == "fade":
                self.state["pending"] = song  # too little time to start it; play it after the segment
                seg_start = cursor
            else:
                self._add_song(song, cursor, end)
                seg_start, prev = end, song
            t = seg_start
            self.state["slots_checked_until"] = max(T, seg_start) + 0.001
            for rule, slot_t, key in slots:
                seg = await self._segment(rule, t, slot_t, key, prev_song=prev)
                if seg:
                    seg["slot_time"] = slot_t
                if seg:
                    t = seg["end"] + float(tr["gap_seconds"])
            return t

        self._add_song(song, cursor, end)
        return await self._after_song(song, end, listening)

    async def _after_song(self, song: dict, t: float, listening: bool) -> float:
        """Every-N-songs segments, such as back-announcements."""
        local = self._local(t)
        counters = self.state["counters"]
        for rule in self.cfg["segments"]:
            every = rule.get("every_songs")
            if not every or local.weekday() not in rule["_days"]:
                continue
            counters[rule["name"]] = counters.get(rule["name"], 0) + 1
            if counters[rule["name"]] < int(every):
                continue
            counters[rule["name"]] = 0
            if not listening and rule.get("when_idle", "skip") == "skip":
                continue
            if random.random() > float(rule.get("chance", 1.0)):
                continue
            nxt = None
            if any(i["type"] == "back_announce" for i in rule["_items"]):
                blk = self.cfg.block_for(local.weekday(), local.hour * 60 + local.minute)
                nxt = await self._take_song(blk["source"])
                self.state["pending"] = nxt
            seg = await self._segment(rule, t, t, None, prev_song=song, next_song=nxt)
            if seg:
                return seg["end"] + float(self.cfg["transitions"]["gap_seconds"])
        return t

    def _add_song(self, song: dict, start: float, end: float, fade: float = 0.0) -> None:
        self._add({"kind": "song", "start": start, "end": end, "fade_out": fade,
                   "song": song, "title": song["title"], "artist": song["artist"]})

    def _last_song(self) -> dict | None:
        for it in reversed(self.items):
            if it["kind"] == "song":
                return it["song"]
        return None

    def _slots_between(self, a: float, b: float) -> list[tuple[dict, float, str]]:
        """Clock-scheduled segments whose time falls in [a, b), earliest time only."""
        tz = self.cfg.tz
        found = []
        day0 = self._local(a).date()
        for offset in (0, 1):
            day = day0 + timedelta(days=offset)
            for idx, rule in enumerate(self.cfg["segments"]):
                if day.weekday() not in rule["_days"]:
                    continue
                for minute in rule["_at"]:
                    t = datetime(day.year, day.month, day.day, minute // 60, minute % 60, tzinfo=tz).timestamp()
                    key = f"{rule['name']}@{day.isoformat()}T{minute // 60:02d}:{minute % 60:02d}"
                    if a <= t < b and key not in self.state["fired"]:
                        found.append((idx, t, key, rule))
        if not found:
            return []
        first = min(f[1] for f in found)
        return [(rule, t, key) for idx, t, key, rule in sorted(found) if t == first]

    async def _segment(self, rule: dict, start: float, when: float, slot: str | None,
                       prev_song=None, next_song=None) -> dict | None:
        try:
            paragraphs, keys = await self.writer.write(rule, self._local(when), prev_song, next_song)
            if not paragraphs:
                log.info("segment '%s' had nothing to say, skipped", rule["name"])
                return None
            path = await self.render(rule, paragraphs)
        except Exception as e:
            log.error("segment '%s' failed: %s", rule["name"], e)
            return None
        mark_seen(self.state, keys)
        dur = path[1]
        log.info("segment '%s' planned at %s (%.0fs)", rule["name"], self._local(start).strftime("%a %H:%M:%S"), dur)
        return self._add({"kind": "segment", "start": start, "end": start + dur, "file": path[0],
                          "title": rule.get("title") or rule["name"], "artist": self.cfg["station"]["name"],
                          "slot": slot, "text": "\n".join(paragraphs)})

    async def render(self, rule: dict, paragraphs: list[str]) -> tuple[str, float]:
        vcfg = dict(self.cfg["voice"])
        for k in ("voice", "speed"):
            if rule.get(k):
                vcfg[k] = rule[k]
        out = str(self.data / "segments" / f"{secrets.token_hex(6)}.wav")
        dur = await asyncio.to_thread(self.tts.render, paragraphs, out, vcfg, self.cfg["jingles"])
        return out, dur

    async def preview(self, name: str) -> tuple[str, str]:
        rule = next((r for r in self.cfg["segments"] if r["name"] == name), None)
        if rule is None:
            raise KeyError(name)
        last = self._last_song() or {"title": "Example Song", "artist": "Example Artist"}
        paragraphs, _ = await self.writer.write(rule, self._local(time.time()), last, last)
        if not paragraphs:
            raise ValueError("this segment has nothing to say right now (no fresh headlines?)")
        path, _ = await self.render(rule, paragraphs)
        return path, "\n".join(paragraphs)

    # ---- music selection -----------------------------------------------
    async def _pool(self, source: dict) -> list[dict]:
        if "playlist" in source or "playlists" in source:
            names = source.get("playlists") or [source["playlist"]]
            songs = []
            for n in names:
                songs += await self.nav.playlist(n)
            return songs
        if source.get("starred"):
            return await self.nav.starred()
        genre = source.get("genre")
        return await self.nav.random(genre=genre, size=60)

    async def _take_song(self, source: dict) -> dict:
        pending = self.state.get("pending")
        if pending:
            self.state["pending"] = None
            return pending
        key = json.dumps(source, sort_keys=True)
        bags = self.state["bags"]
        rot = self.cfg["rotation"]
        recent_songs = self.state["recent_songs"]
        recent_artists = self.state["recent_artists"]

        pool = None
        for attempt in range(2):
            bag = bags.get(key) or []
            if not bag:
                pool = pool or await self._pool(source)
                if not pool:
                    raise RuntimeError(f"music source {source} returned no songs")
                for s in pool:
                    self._songs[s["id"]] = s
                bag = [s["id"] for s in pool]
                random.shuffle(bag)
            else:
                # song details live in memory; reload the pool after a restart
                if any(i not in self._songs for i in bag[:20]):
                    pool = pool or await self._pool(source)
                    for s in pool:
                        self._songs[s["id"]] = s
            bag = [i for i in bag if i in self._songs]
            pick = None
            for strict in (True, False):
                for i in bag:
                    s = self._songs[i]
                    if i in recent_songs or (strict and s["artist"] in recent_artists):
                        continue
                    pick = s
                    break
                if pick:
                    break
            if not pick and bag:  # small pool: take whatever was played longest ago
                last = {sid: n for n, sid in enumerate(recent_songs)}
                pick = self._songs[min(bag, key=lambda i: last.get(i, -1))]
            if pick:
                bag.remove(pick["id"])
                bags[key] = bag
                recent_songs.append(pick["id"])
                recent_artists.append(pick["artist"])
                del recent_songs[:-int(rot["avoid_repeat_songs"])]
                del recent_artists[:-max(1, int(rot["avoid_repeat_artist"]))]
                if source.get("random") or source.get("genre"):
                    bags[key] = []  # random pools are refreshed every time
                return pick
            bags[key] = []
        raise RuntimeError(f"could not pick a song from {source}")
