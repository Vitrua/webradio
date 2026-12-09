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
import shutil
import time
from datetime import datetime, timedelta
from pathlib import Path

from .segments import SegmentWriter, mark_seen
from . import speech
from .speech import plain, split_voice
from .jingles import Jingles, audio_seconds
from .levels import Levels

log = logging.getLogger("radio.playout")


class Planner:
    def __init__(self, cfg, nav, sources, tts, data_dir: str):
        self.cfg = cfg
        self.nav = nav
        self.sources = sources
        self.tts = tts
        self.data = Path(data_dir)
        (self.data / "segments").mkdir(parents=True, exist_ok=True)
        self.state_file = self.data / "state.json"
        self.state = self._load_state()
        self.writer = SegmentWriter(cfg, sources, self.state)
        self.jingles = Jingles(cfg, tts, self.data / "jingles")
        self.levels = Levels(cfg, nav, self.data / "levels.json")
        if tts is not None:  # where the song corner's samples come from
            tts.clip_source = lambda sid: (self._songs.get(sid) or {}).get("file") or (
                self.nav.stream_url(sid) if self.nav else None)
        self.countdowns: list[dict] = []  # calendar events marked "radio countdown" + Discord timers
        self._calendar_countdowns: list[dict] = []
        self._warming: asyncio.Task | None = None
        self._news_warming: asyncio.Task | None = None
        self._listening = True
        self._live = False  # True once planning for the real clock (simulations plan past days)
        self._songs: dict[str, dict] = {}
        self._marks: list[float] | None = None  # paragraph starts of the last render
        self._lock = asyncio.Lock()
        self.last_error = ""

    # ---- state ---------------------------------------------------------
    def _load_state(self) -> dict:
        try:
            st = json.loads(self.state_file.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            st = {}
        for k, v in {"items": [], "fired": {}, "recent_songs": [], "recent_artists": [],
                     "bags": {}, "counters": {}, "queue": [], "timers": [], "riddles": []}.items():
            st.setdefault(k, v)
        st.pop("pending", None)  # older state files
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
            self._listening = listening
            self._live = True
            now = time.time()
            self._prune(now)
            items = self.items
            if items and items[-1]["end"] > now - 2:
                cursor = items[-1]["end"]
            else:  # fresh start or back after downtime: only catch up on segments from the last 2 minutes
                cursor = now
                self.state["slots_checked_until"] = max(float(self.state.get("slots_checked_until") or 0), now - 120)
            horizon = now + float(self.cfg["station"]["lookahead_minutes"]) * 60
            await self._refresh_countdowns(now)
            if self._warming is None or self._warming.done():
                self._warming = asyncio.create_task(self._warm_ahead(now))
            if self._news_warming is None or self._news_warming.done():
                self._news_warming = asyncio.create_task(self._warm_news(now))
            try:
                while cursor < horizon:
                    cursor = await self._plan_next(cursor, listening)
                    self._normalize(max(0, len(self.items) - 6))  # a flash may have moved things meanwhile
                    if self.items:
                        cursor = max(cursor, self.items[-1]["end"])
                    self.save()
                self.last_error = ""
                self.levels.save()
            except Exception as e:
                self.last_error = str(e)
                log.error("planning stopped: %s (will retry)", e)
            self.save()

    def close_gap(self, item: dict, at: float) -> bool:
        """An item stopped early (its audio broke): end it now and pull what follows earlier, up to the
        next item that must stay on its exact time (on-time news, an alarm). Returns False if nothing moved."""
        try:
            i = next(k for k, it in enumerate(self.items) if it is item or it.get("id") == item.get("id"))
        except StopIteration:
            return False
        delta = item["end"] - at
        if delta < 1:
            return False
        item["end"] = at
        for it in self.items[i + 1:]:
            if it.get("underlay") or it.get("duck_out") or it.get("title", "").startswith("⏰"):
                break  # on-time items keep their time; the little gap before them stays
            it["start"] -= delta
            it["end"] -= delta
        self.save()
        return True

    def planned_idle(self) -> bool:
        """Is something coming up that was planned while nobody listened (so without announcements)?"""
        now = time.time()
        return any(it.get("idle") for it in self.items if it["start"] > now + 20)

    async def replan(self, after: float | None = None) -> None:
        """Forget everything not yet on air (after a config change, or when a listener arrives)."""
        async with self._lock:
            keep_until = after or time.time() + 10
            # a segment on air whose end already plays over the next song keeps that song: changing
            # either while the segment plays would cut its tail or leave a hole
            for it in self.items:
                if it["start"] <= keep_until and it.get("talk_over_to"):
                    nxt = next((x for x in self.items if x.get("id") == it["talk_over_to"]), None)
                    if nxt is not None and nxt["start"] > keep_until:
                        keep_until = nxt["start"]
            later = [it for it in self.items if it["start"] > keep_until]
            dropped = [it for it in later if not it.get("inserted")]
            for it in dropped:  # a riddle not asked after all, or its answer to be planned again
                if it.get("riddle_ask"):
                    self.state["riddles"] = [r for r in self.state["riddles"] if r.get("seg") != it["id"]]
                    feats = getattr(self.writer, "features", None)
                    if feats is not None and hasattr(feats, "riddle_bank"):
                        feats.riddle_bank.unmark(it["riddle_ask"])  # not asked after all: still new
                if it.get("riddle_answer"):
                    for r in self.state["riddles"]:
                        if r["answered"] == it["id"]:
                            r["answered"] = None
            kept = {it.get("id") for it in self.items if it["start"] <= keep_until}
            dropped = [it for it in dropped if not (it.get("tail_of") and it["tail_of"] in kept)]
            # listener messages, requests, and the answer of a corner whose clues are already on air stay
            waiting = [it for it in later if it.get("inserted") or (it.get("tail_of") and it["tail_of"] in kept)]
            if self.state.get("tail") and self.state["tail"].get("head") not in kept:
                self.state.pop("tail")  # the corner itself is planned again
            self.state["items"] = [it for it in self.items if it["start"] <= keep_until]
            for it in dropped:
                if it.get("slot"):
                    self.state["fired"].pop(it["slot"], None)
                self._delete_file(it)
            self.state["queue"] = []
            if self.items and self.items[-1].get("talk_over"):
                self._untalk(self.items[-1])
            last = self.items[-1] if self.items else None
            if last and last.get("duck_out"):
                last.pop("duck_out")
                last["end"] = last["start"] + float(last["song"]["duration"]) - float(last.get("src_offset", 0))
            t = self.items[-1]["end"] if self.items else time.time() + 5
            for it in waiting:  # back to back after what stays, in their order
                it.pop("overlay", None)
                it["end"], it["start"] = t + (it["end"] - it["start"]), t
                t = it["end"]
                self.items.append(it)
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
        if it["kind"] == "segment" and f and not it.get("keep_file"):
            try:
                os.remove(f)
            except FileNotFoundError:
                pass

    def _add(self, item: dict) -> dict:
        item.setdefault("id", secrets.token_hex(4))
        now = time.time()
        if self._live and now - 3600 < item["start"] < now + LATE_MARGIN:
            # planning fell behind the clock (a slow render): start it a moment from now, from the
            # beginning, instead of joining it halfway through
            late = now + LATE_MARGIN - item["start"]
            item["start"] += late
            item["end"] += late
            log.warning("planning was %.0fs behind: '%s' starts from the beginning", late, item.get("title"))
        if not self._listening:
            item["idle"] = True
        last = self.items[-1] if self.items else None
        if last and last.get("talk_over") and not last.get("talk_over_to"):
            if item["kind"] == "song" and abs(item["start"] - last["end"]) < 0.01:
                over = float(last["talk_over"])
                item["overlay"] = {"from": round(last["end"] - last["start"] + float(last.get("src_offset", 0)), 3),
                                   "len": over}
                if last["kind"] == "song":  # crossfade: the end of the previous song
                    item["overlay"]["song"] = last["song"]
                else:                       # talk-over: the end of the announcement
                    item["overlay"]["file"] = last["file"]
                last["talk_over_to"] = item["id"]
            else:  # not followed by a song after all: let the announcement play to its end
                self._untalk(last)
                if item["start"] < last["end"]:
                    shift = last["end"] - item["start"]
                    item["start"] += shift
                    item["end"] += shift
        self.items.append(item)
        return item

    async def _play_tail(self, cursor: float, block: dict) -> float:
        """A guessing corner's song (the one it announced), then the answer and the rest of the corner."""
        tail = self.state.pop("tail")
        head = next((it for it in self.items if it.get("id") == tail.get("head")), None)
        q = self.state["queue"]
        k = next((i for i, x in enumerate(q) if x["id"] == tail["song"]), None)
        if k:
            q.insert(0, q.pop(k))
        song = await self._take_song(block["source"])
        end = cursor + song["duration"]
        self._add_song(song, cursor, end)
        t = end + float(self.cfg["transitions"]["gap_seconds"])
        gap = TIGHT_GAP  # the answer, the Discord results and the story flow as one
        parts = []
        for part in tail["parts"]:
            it = self._add({"kind": "segment", "start": t, "end": t + part["dur"], "file": part["file"],
                            "title": tail["title"], "artist": self.cfg["station"]["name"], "text": part["text"],
                            "tail_of": tail.get("head")})
            parts.append((it, part))
            t = it["end"] + gap
        if head is not None and head.get("quiz") and parts:
            hq = head["quiz"]
            first, info = parts[0]
            if "reveal_in_tail" in hq:  # the answer after the song: guesses until shortly before it ends
                i = int(hq["reveal_in_tail"])
                hq["reveal"] = round(first["start"] + (info["marks"][i] if i < len(info["marks"]) else 0), 2)
                hq["deadline"] = round(end - float(self.cfg["voice"].get("quiz_results_lead", 45)), 2)
            else:  # Name That Tune: the title comes before the song; who got it, after it
                hq["deadline"] = hq["reveal"]
            hq["tail"] = first["id"]
            hq["voice"] = tail.get("voice") or ""
        log.info("corner '%s': song '%s', answer at %s", tail["title"], song["title"],
                 self._local(parts[0][0]["start"]).strftime("%H:%M:%S") if parts else "?")
        return t

    def _untalk(self, seg: dict) -> None:
        """Give a talk-over segment its full length back and take its tail off the next song."""
        over = float(seg.pop("talk_over", 0) or 0)
        seg["end"] += over
        to = seg.pop("talk_over_to", None)
        for it in self.items:
            if to and it.get("id") == to:
                it.pop("overlay", None)

    def _local(self, t: float) -> datetime:
        return datetime.fromtimestamp(t, self.cfg.tz)

    async def _plan_next(self, cursor: float, listening: bool) -> float:
        tr = self.cfg["transitions"]
        local = self._local(cursor)
        block = self.cfg.block_for(local.weekday(), local.hour * 60 + local.minute)
        if self.state.get("tail"):
            t = await self._play_tail(cursor, block)
            if self.state.get("announce_after_block"):
                t = await self._announce_after_block(t, listening)
            return t
        song = await self._take_song(block["source"])
        end = cursor + song["duration"]
        # look from where the last check stopped, so a time that fell inside a segment isn't missed
        since = float(self.state.get("slots_checked_until") or cursor)
        slots = self._slots_between(min(since, cursor), end)
        # only the earliest due time comes back: the next look starts just after it, so a second
        # segment due later in the same stretch isn't skipped (it follows at the next break)
        self.state["slots_checked_until"] = slots[0][1] + 0.001 if slots else end

        for _, _, key in slots:
            self.state["fired"][key] = time.time()
        slots = [x for x in slots if random.random() <= float(x[0].get("chance", 1.0))]
        if slots:
            T = slots[0][1]
            # a segment can insist on waiting for the song to end (timing: after_song), e.g. the Kugo update
            # duck: right on time, the song goes on quietly under the voice (e.g. the morning news); it wins
            # over the others, which then simply follow it
            timings = {_timing(r, tr) for r, _, _ in slots}
            precise = any(r.get("precise") for r, _, _ in slots)
            timing = ("fade" if precise else "duck" if "duck" in timings else
                      "after_song" if "after_song" in timings else tr["segment_timing"])
            prev = self._last_song()
            under = None
            if T <= cursor or (timing == "duck" and T - cursor < 3):
                # its time already came during a segment (or is a moment away): speak now, song after
                self.state["queue"].insert(0, song)
                seg_start = cursor
            elif timing == "duck":
                duck = float(tr["duck_seconds"])
                self._add_song(song, cursor, T)
                self.items[-1]["duck_out"] = min(duck, T - cursor)
                self.items[-1]["duck_volume"] = float(tr["duck_volume"])
                under = {"song": song, "from": T - cursor, "left": song["duration"] - (T - cursor),
                         "gain": float(tr["duck_volume"])}
                seg_start, prev = T, song
            elif timing == "fade" and (T - cursor >= float(tr["min_song_seconds"]) or (precise and T - cursor > 2)):
                fade = float(tr["fade_out_seconds"]) if not precise else min(1.5, T - cursor)
                self._add_song(song, cursor, T, fade=fade)
                seg_start, prev = T, song
            elif timing == "fade":
                self.state["queue"].insert(0, song)  # too little time to start it; play it after the segment
                seg_start = cursor
            else:
                self._add_song(song, cursor, end)
                seg_start, prev = end, song
            t = seg_start
            self.state["slots_checked_until"] = T + 0.001  # anything due after T is found next time
            first = True
            for n_slot, (rule, slot_t, key) in enumerate(slots):
                if self.state.get("tail"):
                    # a guessing corner's song and answer come first: the rest wait until after them
                    later_slots = slots[n_slot:]
                    for _, _, k in later_slots:
                        self.state["fired"].pop(k, None)
                    self.state["slots_checked_until"] = min(x[1] for x in later_slots) - 0.001
                    break
                # the first one says how it comes on air: cutting into the song, or late after it
                opening = ({"mode": "duck" if under else "after_song", "start": self._local(t)}
                           if first and timing != "fade" else None)
                seg = await self._segment(rule, t, slot_t, key, prev_song=prev, opening=opening)
                if seg and first and (timing == "duck" or precise):
                    seg["fixed"] = True  # on the clock: inserted requests never push it later
                first = first and not seg
                if seg:
                    seg["slot_time"] = slot_t
                if seg and under:  # the rest of the song, quietly underneath the first segment
                    seg["underlay"] = dict(under, len=round(min(under.pop("left"), seg["end"] - seg["start"]), 3))
                    under = None
                elif under and not seg:  # nothing to say after all: let the song play to its end
                    last = self.items[-1]
                    last["end"] += under["left"]
                    last.pop("duck_out", None)
                    t, under = last["end"], None
                if seg:
                    t = seg["end"] + float(tr["gap_seconds"])
                    over = min(float(seg.pop("talk_over_wanted", 0) or rule.get("talk_over") or 0),
                               (seg["end"] - seg["start"]) - 2.0)
                    if over > 0.5:  # the next song fades in under the end of the voice
                        seg["end"] -= over
                        seg["talk_over"] = round(over, 3)
                        t = seg["end"]
            featured = any(i["type"] == "song_story" for r, _, _ in slots for i in r["_items"])
            if self.state.get("tail"):
                # a guessing corner: its song, then its answer; "coming up" after all of that
                cu = next((r for r in self.cfg["segments"] if any(i["type"] == "coming_up" for i in r["_items"])
                           and r.get("every_songs")), None)
                if cu is not None:
                    self.state["announce_after_block"] = cu["name"]
            elif featured:  # the song corner's song comes right after it: no "coming up" in between
                self.state.pop("announce_after_block", None)
            elif not first and self.state.get("announce_after_block"):
                t = await self._announce_after_block(t, listening)
            return t

        self._add_song(song, cursor, end)
        t = await self._after_song(song, end, listening)
        xf = float(tr.get("crossfade_seconds") or 0)
        if xf > 0 and song.get("xfade"):
            xf = float(song["xfade"])  # measured: from where this song starts fading out
        if t == end and xf > 0 and song["duration"] > 3 * xf:
            # straight into the next song: the two overlap, this one fading out as the next fades in
            last = self.items[-1]
            last["end"] -= xf
            last["talk_over"] = xf
            return last["end"]
        return t

    async def _after_song(self, song: dict, t: float, listening: bool) -> float:
        """Every-N-songs segments, such as back-announcements."""
        local = self._local(t)
        counters = self.state["counters"]
        tr = self.cfg["transitions"]
        # an on-time (duck) segment is about to start: keep the between-songs talk for after it
        hold = any(_timing(r, tr) == "duck" or r.get("precise")
                   for r, _, _ in self._slots_between(t, t + HOLD_BEFORE_DUCK))
        countdown = None if hold else self._countdown_at(t)
        if countdown and not listening and self.cfg["countdown"].get("when_idle", "skip") == "skip":
            countdown = None
        riddle = None if hold else self._riddle_due(t)
        if riddle:  # the answer to the riddle asked an hour ago, at the first break after it's due
            rc = self.cfg.data.get("riddle") or {}
            rule = {"name": "Riddle answer", "title": "Riddle Me This: the answer", "_days": set(range(7)),
                    "_items": [{"type": "riddle_answer", "riddle": riddle["id"],
                                "ago": round((t - riddle["asked"]) / 60)}],
                    "sting": rc.get("sting", "auto:riddle"), "voice": rc.get("voice", ""), "talk_over": 0}
            n = len(self.items)
            after = await self._between_songs(rule, song, t)
            if after is not None:
                seg = next((it for it in self.items[n:] if it["kind"] == "segment"), None)
                riddle["answered"] = seg["id"] if seg else "?"
                if seg:
                    seg["riddle_answer"] = riddle["id"]
                return after
        for rule in self.cfg["segments"]:
            every = rule.get("every_songs")
            if not every or local.weekday() not in rule["_days"]:
                continue
            counters[rule["name"]] = counters.get(rule["name"], 0) + 1
            if counters[rule["name"]] < int(every) or hold:
                continue
            counters[rule["name"]] = 0
            if not listening and rule.get("when_idle", "skip") == "skip":
                continue
            if random.random() > float(rule.get("chance", 1.0)):
                continue
            if countdown:  # the countdown goes first, inside this segment
                rule = dict(rule, _items=[countdown] + rule["_items"])
            after = await self._between_songs(rule, song, t)
            if after is not None:
                return after
        if countdown:  # nothing else to say: the countdown on its own
            c = self.cfg["countdown"]
            rule = {"name": "Countdown", "title": "⏳ Countdown", "_items": [countdown], "_days": set(range(7)),
                    "sting": c.get("sting", "auto:countdown"), "voice": c.get("voice", ""), "talk_over": c.get("talk_over", 0)}
            after = await self._between_songs(rule, song, t)
            if after is not None:
                return after
        return t

    def _riddle_due(self, t: float) -> dict | None:
        """A riddle whose answer is due by t (and not given yet). Old ones are forgotten."""
        keep = []
        for r in self.state["riddles"]:
            if r["answered"] and r["due"] < t - 6 * 3600 or not r["answered"] and r["due"] < t - 3 * 3600:
                continue
            keep.append(r)
        self.state["riddles"] = keep
        return next((r for r in keep if not r["answered"] and r["due"] <= t), None)

    async def _between_songs(self, rule: dict, song: dict | None, t: float) -> float | None:
        """Air one every-N-songs segment at t; returns where the next song starts (None: nothing said)."""
        upcoming, next_seg = [], None
        kinds = {i["type"] for i in rule["_items"]}
        if kinds & {"back_announce", "coming_up"}:
            count = max([int(i.get("count", 3)) for i in rule["_items"] if i["type"] == "coming_up"] or [1])
            upcoming = await self._upcoming(t, count)
            if "coming_up" in kinds:
                next_seg = self._next_scheduled(t, upcoming)
        seg = await self._segment(rule, t, t, None, prev_song=song,
                                  next_song=upcoming[0] if upcoming else None,
                                  upcoming=upcoming, next_segment=next_seg)
        if not seg:
            return None
        if next_seg and "coming_up" in kinds:
            # it only got as far as a corner or the news: the songs after it get their turn right after it
            self.state["announce_after_block"] = rule["name"]
        over = min(float(rule.get("talk_over") or 0), (seg["end"] - seg["start"]) - 2.0)
        if over > 0.5:  # the next song starts quietly under the end of the announcement
            seg["end"] -= over
            seg["talk_over"] = round(over, 3)
            return seg["end"]
        return seg["end"] + float(self.cfg["transitions"]["gap_seconds"])

    async def _announce_after_block(self, t: float, listening: bool) -> float:
        """After a scheduled block that the last 'coming up' stopped at: say what plays next."""
        name = self.state.pop("announce_after_block", None)
        rule = next((r for r in self.cfg["segments"] if r["name"] == name), None)
        if not rule or (not listening and rule.get("when_idle", "skip") == "skip"):
            return t
        tr = self.cfg["transitions"]
        if any(_timing(r, tr) == "duck" for r, _, _ in self._slots_between(t, t + HOLD_BEFORE_DUCK)):
            return t  # more news right away: the normal count will catch up
        self.state["counters"][name] = 0
        after = await self._between_songs(rule, None, t)  # no "that was...": the block came in between
        return t if after is None else after

    def _add_song(self, song: dict, start: float, end: float, fade: float = 0.0) -> None:
        self._add({"kind": "song", "start": start, "end": end, "fade_out": fade,
                   "song": song, "title": song["title"], "artist": song["artist"]})

    def _last_song(self) -> dict | None:
        for it in reversed(self.items):
            if it["kind"] == "song":
                return it["song"]
        return None

    def _slots_between(self, a: float, b: float, rule_only: dict | None = None) -> list[tuple[dict, float, str]]:
        """Clock-scheduled segments whose time falls in [a, b), earliest time only."""
        tz = self.cfg.tz
        found = []
        day0 = self._local(a).date()
        for offset in (0, 1):
            day = day0 + timedelta(days=offset)
            for idx, rule in enumerate(self.cfg["segments"]):
                if rule_only is not None and rule is not rule_only:
                    continue
                if day.weekday() not in rule["_days"]:
                    continue
                for minute in rule["_at"]:
                    t = datetime(day.year, day.month, day.day, minute // 60, minute % 60, tzinfo=tz).timestamp()
                    key = f"{rule['name']}@{day.isoformat()}T{minute // 60:02d}:{minute % 60:02d}"
                    if a <= t < b and key not in self.state["fired"]:
                        found.append((idx, t, key, rule))
        for ev in ([] if rule_only is not None else self.countdowns):  # alarms for "radio countdown" appointments
            t = ev["start"].timestamp()
            key = f"alarm@{ev['start'].isoformat()}"
            if a <= t < b and key not in self.state["fired"]:
                found.append((-1, t, key, self._alarm_rule(ev)))
        if not found:
            return []
        first = min(f[1] for f in found)
        return [(rule, t, key) for idx, t, key, rule in sorted(found, key=lambda f: (f[1], f[0])) if t == first]

    # ---- the song corner's song -------------------------------------------------
    async def _featured_song(self, t: float) -> dict | None:
        """One of the next songs of the shuffle (so it still counts in the cycle), preferably one
        Wikipedia has an article about, else one whose artist it knows."""
        features = getattr(self.writer, "features", None)
        local = self._local(t)
        source = self.cfg.block_for(local.weekday(), local.hour * 60 + local.minute)["source"]
        key = json.dumps(source, sort_keys=True)
        try:
            first = await self._pick_raw(source)  # makes sure the shuffle bag and song details are loaded
        except Exception as e:
            log.warning("song corner: %s", e)
            return None
        bag = self.state["bags"].get(key) or []
        candidates = [first] + [self._songs[i] for i in bag[:FEATURED_CANDIDATES] if i in self._songs]
        best, best_score = first, -1
        for song in candidates:
            score = 0
            if features:
                try:
                    info = await features.song_info(song)
                    score = 2 if info["lead"] else 1 if info["artist_lead"] else 0
                except Exception as e:
                    log.info("song corner lookup: %s", e)
            if score > best_score:
                best, best_score = song, score
            if score == 2:
                break
        if best is not first:  # put the first pick back where it was, take the chosen one out
            bag.insert(0, first["id"])
            if best["id"] in bag:
                bag.remove(best["id"])
        try:
            best = await self.levels.apply(best)
        except Exception as e:
            log.warning("levels: %s", e)
        log.info("song corner: %s by %s (%s)", best["title"], best["artist"],
                 ["no info", "artist info", "song article"][max(0, best_score)])
        return best

    # ---- long segments spoken ahead of time ----------------------------------
    async def _warm_ahead(self, now: float) -> None:
        """A horror story takes minutes to speak: do it in the background a few hours before its first
        airing (paragraph by paragraph, so other segments still render in between). The other airings
        of the night then reuse it."""
        features = getattr(self.writer, "features", None)
        if not features:
            return
        from .formats import horror_night
        for rule in self.cfg["segments"]:
            if not any(i["type"] == "horror" for i in rule["_items"]):
                continue
            for _, when, key in self._slots_between(now, now + WARM_AHEAD_HOURS * 3600, rule_only=rule):
                try:
                    night, _ = horror_night(rule, self._local(when))
                    story = await features.horror_data(night)
                    if not story:
                        continue
                    paras = [self.writer._clean(p) for p in story["paragraphs"]]
                    n = await asyncio.to_thread(self.tts.warm, paras, self._vcfg(rule))
                    if n:
                        log.info("horror story '%s' spoken ahead (%d paragraphs)", story["title"], n)
                except Exception as e:
                    log.warning("speaking the horror story ahead: %s", e)
                break

    async def _warm_news(self, now: float) -> None:
        """Fetch the feeds of the news due in the next half hour, so writing it doesn't wait on the network."""
        if not self.sources:
            return
        from .sources import feed_url
        urls = []
        for rule in self.cfg["segments"]:
            cats = [i.get("feed") for i in rule["_items"] if i["type"] == "news"]
            if not cats or not self._slots_between(now, now + NEWS_AHEAD, rule_only=rule):
                continue
            for cat in cats:
                meta = self.cfg["feeds"].get(cat) or {}
                urls += [feed_url(f) for f in meta.get("feeds", [])]
                urls += [feed_url(f) for f in (meta.get("fallback") or {}).get("feeds", [])]
        if urls:
            try:
                await self.sources.warm(urls)
            except Exception as e:
                log.info("fetching news ahead: %s", e)

    async def _story_ready(self, rule: dict, when: float) -> bool:
        """Is tonight's story already spoken into the cache? (Speaking it on the spot would hold up the
        planning for minutes.)"""
        features = getattr(self.writer, "features", None)
        if not features:
            return False
        from .formats import horror_night
        try:
            story = await features.horror_data(horror_night(rule, self._local(when))[0])
        except Exception:
            return False
        if not story:
            return False
        vcfg = self._vcfg(rule)
        for p in story["paragraphs"]:
            voice, text = split_voice(self.writer._clean(p))
            path = self.tts._cache_path(voice or vcfg["voice"], text, vcfg)
            if path and not path.exists():
                return False
        return True

    # ---- "radio countdown" appointments ------------------------------------
    async def _refresh_countdowns(self, now: float) -> None:
        personal = getattr(self.writer, "personal", None)
        if personal and self.cfg["countdown"].get("enabled", True):
            tz = self.cfg.tz
            try:
                self._calendar_countdowns = await personal.countdowns(datetime.fromtimestamp(now - 3600, tz),
                                                                      datetime.fromtimestamp(now + 2 * 86400, tz))
            except Exception as e:  # no calendar, or it can't be read right now: keep what we had
                log.info("countdown calendar: %s", e)
        else:
            self._calendar_countdowns = []
        self._merge_timers(now)

    def _merge_timers(self, now: float) -> None:
        """Calendar countdowns plus the timers set from Discord, in time order."""
        timers = [x for x in self.state["timers"] if x["at"] > now - 600]
        self.state["timers"] = timers
        tz = self.cfg.tz
        mine = [{"name": x["name"] or "your timer", "start": datetime.fromtimestamp(x["at"], tz), "timer": x["id"]}
                for x in timers]
        self.countdowns = sorted(list(getattr(self, "_calendar_countdowns", [])) + mine, key=lambda e: e["start"])

    # ---- timers and requests from Discord -----------------------------------
    async def add_timer(self, at: float, name: str, by: str = "") -> dict:
        """A countdown and an alarm at `at`, like a "radio countdown" appointment. If the plan already
        reaches that time, the alarm goes straight into it."""
        timer = {"id": secrets.token_hex(3), "at": float(at), "name": name, "by": by}
        self.state["timers"].append(timer)
        self._merge_timers(time.time())
        ev = next(e for e in self.countdowns if e.get("timer") == timer["id"])
        planned_end = self.items[-1]["end"] if self.items else 0
        if at < planned_end:
            await self._insert_alarm(ev)
        self.save()
        log.info("timer '%s' set for %s", name, self._local(at).strftime("%a %H:%M"))
        return timer

    async def cancel_timer(self, timer_id: str) -> dict | None:
        timer = next((x for x in self.state["timers"] if x["id"] == timer_id), None)
        if not timer:
            return None
        self.state["timers"].remove(timer)
        self._merge_timers(time.time())
        async with self._lock:
            for it in [it for it in self.items if it.get("timer") == timer_id and it["start"] > time.time() + 5]:
                self._take_out(it)
            self.save()
        return timer

    async def _insert_alarm(self, ev: dict) -> None:
        """The alarm of a timer, right on its time inside what's already planned: the song fades out,
        the alarm plays, the song fades back in (like a flash)."""
        rule = self._alarm_rule(ev)
        at = ev["start"].timestamp()
        paragraphs, _ = await self.writer.write(rule, self._local(at), None, None)
        path, dur = await self.render(rule, paragraphs)
        key = f"alarm@{ev['start'].isoformat()}"
        async with self._lock:
            self.state["fired"][key] = time.time()
            alarm = {"kind": "segment", "file": path, "title": rule["title"], "artist": self.cfg["station"]["name"],
                     "text": plain(paragraphs), "id": secrets.token_hex(4), "fixed": True, "slot": key,
                     "slot_time": at, "timer": ev.get("timer")}
            cur = self.item_at(at)
            if cur is not None and cur.get("talk_over"):
                if cur["start"] > time.time() + 8:
                    self._untalk(cur)
                else:  # on air: the alarm comes right after the song it talks into
                    cur = self._past_talk_over(cur)
            if cur is not None and cur["kind"] == "song" and cur["end"] - at > 10 and at - cur["start"] > 5:
                fade, idx = 1.5, self.items.index(cur)
                rest = dict(cur, id=secrets.token_hex(4))
                rest.pop("overlay", None)
                rest.pop("fixed", None)
                cur.pop("talk_over", None)  # the crossfade into the next song now belongs to the rest
                cur.pop("talk_over_to", None)
                orig_end = cur["end"]
                cur["end"], cur["fade_out"] = at, fade
                alarm.update(start=at, end=at + dur)
                resume = at + dur + float(self.cfg["transitions"]["gap_seconds"])
                rest["src_offset"] = float(cur.get("src_offset", 0)) + (at - cur["start"]) - fade
                rest.update(start=resume, end=resume + (orig_end - at) + fade, fade_in=1.5)
                rest["split_of"] = cur["id"]
                self.items[idx + 1:idx + 1] = [alarm, rest]
            else:
                if cur is not None:
                    idx = self.items.index(cur) + 1
                    start = cur["end"]
                else:
                    idx = next((i for i, it in enumerate(self.items) if it["start"] >= at), len(self.items))
                    start = at
                nxt = self.items[idx] if idx < len(self.items) else None
                self._hand_over(cur, alarm, nxt)
                alarm.update(start=start, end=start + dur)
                self.items.insert(idx, alarm)
            self._normalize(from_index=self.items.index(alarm))
        log.info("timer alarm '%s' planned at %s", ev["name"], self._local(alarm["start"]).strftime("%H:%M:%S"))

    def _take_out(self, item: dict) -> None:
        """Remove a planned item; a song split around it joins back up, the rest moves earlier
        (up to the next on-time item)."""
        items = self.items
        idx = items.index(item)
        prev = items[idx - 1] if idx > 0 else None
        nxt = items[idx + 1] if idx + 1 < len(items) else None
        self._delete_file(item)
        del items[idx]
        if prev and nxt and nxt.get("split_of") == prev.get("id"):
            prev["end"] = prev["start"] + float(prev["song"]["duration"]) - float(prev.get("src_offset", 0))
            prev["fade_out"] = 0.0
            del items[idx]
        gap = (items[idx]["start"] - (items[idx - 1]["end"] if idx > 0 else time.time())) if idx < len(items) else 0
        if gap > 0.5:
            for it in items[idx:]:
                if it.get("fixed"):
                    break
                it["start"] -= gap
                it["end"] -= gap

    def planned_song(self, song_id: str) -> dict | None:
        """The song if it is already planned to play (not yet started)."""
        now = time.time()
        return next((it for it in self.items if it["kind"] == "song" and it["start"] > now
                     and it["song"]["id"] == song_id and not it.get("src_offset")), None)

    async def insert_request(self, song: dict, paragraphs: list[str], title: str, sting: str = "",
                             voice: str | None = None) -> tuple[dict, dict]:
        """A requested song, with a short introduction, right after what's on air (after any messages
        and requests already waiting, and never pushing an on-time item later: then it goes after it)."""
        try:
            song = await self.levels.apply(song)
        except Exception as e:
            log.warning("levels: %s", e)
        self._songs[song["id"]] = song
        path, dur = await self.render({"voice": voice}, paragraphs, {"sting": sting, "bed": ""})
        async with self._lock:
            t = time.time() + 5.0
            cur = self._past_talk_over(self.item_at(t))
            items = self.items
            idx = items.index(cur) + 1 if cur is not None else next(
                (i for i, it in enumerate(items) if it["start"] >= t), len(items))
            if cur is not None and cur["kind"] == "segment" and not cur.get("inserted"):
                # during a block: after the whole block, and after the song it introduces
                while idx < len(items) and items[idx]["kind"] == "segment" and not items[idx].get("inserted"):
                    idx += 1
                if idx < len(items) and items[idx]["kind"] == "song":
                    idx += 1
            while idx < len(items) and (items[idx].get("inserted") or items[idx].get("tail_of")):
                idx += 1
            fixed = [i for i in range(idx, len(items)) if items[i].get("fixed")]
            if fixed:  # everything after the insertion moves later: go after the on-time block instead
                idx = fixed[-1] + 1
                while idx < len(items) and items[idx]["kind"] == "segment":
                    idx += 1
            prev = items[idx - 1] if idx > 0 else None
            if prev is not None and prev["kind"] == "segment" and prev.get("talk_over") and prev["start"] <= time.time() + 8:
                prev = self._past_talk_over(prev)  # a voice on air already over the next song: after that song
                idx = items.index(prev) + 1
            nxt = items[idx] if idx < len(items) else None
            seg = {"kind": "segment", "file": path, "title": title, "artist": self.cfg["station"]["name"],
                   "text": plain(paragraphs), "id": secrets.token_hex(4), "inserted": True}
            self._hand_over(prev, seg, nxt)
            start = max(prev["end"], t) if prev is not None else t
            gap = float(self.cfg["transitions"]["gap_seconds"])
            seg.update(start=start, end=start + dur)
            s0 = seg["end"] + gap
            item = {"kind": "song", "start": s0, "end": s0 + float(song["duration"]),
                    "fade_out": 0.0, "song": song, "title": song["title"], "artist": song["artist"],
                    "id": secrets.token_hex(4), "inserted": True, "requested": True}
            items[idx:idx] = [seg, item]
            self._normalize(from_index=idx)
            # it counts as played: out of the shuffle cycle and the queue of announced songs
            for bag in self.state["bags"].values():
                if song["id"] in bag:
                    bag.remove(song["id"])
            self.state["queue"] = [q for q in self.state["queue"] if q["id"] != song["id"]]
            self.state["recent_songs"].append(song["id"])
            self.save()
        log.info("request '%s' by %s on air at %s", song["title"], song["artist"],
                 self._local(seg["start"]).strftime("%H:%M:%S"))
        return seg, item

    def _alarm_rule(self, ev: dict) -> dict:
        c = self.cfg["countdown"]
        return {"name": "Alarm", "title": f"⏰ {ev['name'] or 'Appointment'}", "announce_as": "your appointment",
                "precise": True, "_days": set(range(7)), "_at": [], "chance": 1.0,
                "sting": c.get("alarm_sting", "auto:alarm"), "voice": c.get("voice", ""),
                "_items": [{"type": "alarm", "event": ev["name"], "at": ev["start"].timestamp()}]}

    def _countdown_at(self, t: float) -> dict | None:
        """The next "radio countdown" appointment if it is less than `minutes_before` away at t."""
        window = float(self.cfg["countdown"].get("minutes_before", 90)) * 60
        for ev in self.countdowns:
            left = ev["start"].timestamp() - t
            if 30 < left <= window:
                return {"type": "countdown", "event": ev["name"], "at": ev["start"].timestamp()}
        return None

    async def _segment(self, rule: dict, start: float, when: float, slot: str | None,
                       prev_song=None, next_song=None, upcoming=None, next_segment=None,
                       opening: dict | None = None) -> dict | None:
        if any(i["type"] == "song_story" for i in rule["_items"]):
            # the song corner: choose its song, tell its story, then play it right after
            song = await self._featured_song(start)
            if not song:
                return None
            seg = await self._segment_inner(rule, start, when, slot, prev_song, song, opening=opening)
            self.state["queue"].insert(0, song)  # it plays next either way
            return seg
        if (any(i["type"] in BREAK_KINDS for i in rule["_items"]) and self.cfg["voice"].get("quiz_break", True)
                and not self.state.get("tail")):
            # a guessing corner: clues, then a song (time to guess, on Discord too), then the answer
            local = self._local(start)
            block = self.cfg.block_for(local.weekday(), local.hour * 60 + local.minute)
            song = await self._take_song(block["source"])
            self.state["queue"].insert(0, song)  # it plays right after the clues
            return await self._segment_inner(rule, start, when, slot, prev_song, song, upcoming, next_segment, opening)
        return await self._segment_inner(rule, start, when, slot, prev_song, next_song, upcoming, next_segment, opening)

    async def _segment_inner(self, rule: dict, start: float, when: float, slot: str | None,
                             prev_song=None, next_song=None, upcoming=None, next_segment=None,
                             opening: dict | None = None) -> dict | None:
        if rule.get("file") and not rule["_items"]:  # a plain audio file, e.g. a station ID jingle
            try:
                path = await asyncio.to_thread(self.jingles.resolve, rule["file"])
                dur = audio_seconds(path)
            except Exception as e:
                log.error("segment '%s': %s", rule["name"], e)
                return None
            return self._add({"kind": "segment", "start": start, "end": start + dur, "file": path,
                              "keep_file": True, "title": rule.get("title") or rule["name"],
                              "artist": self.cfg["station"]["name"], "slot": slot, "text": ""})
        if any(i["type"] == "horror" for i in rule["_items"]) and not await self._story_ready(rule, when):
            log.info("segment '%s': the story isn't spoken yet, skipping this airing", rule["name"])
            return None
        try:
            paragraphs, keys = await self.writer.write(rule, self._local(when), prev_song, next_song,
                                                       upcoming=upcoming, next_segment=next_segment,
                                                       opening=opening)
            if not paragraphs:
                log.info("segment '%s' had nothing to say, skipped", rule["name"])
                return None
            quiz = self.writer.quiz
            tail = None
            if "[[break]]" in paragraphs and next_song:
                # the clues now; the answer and the rest after the song (rendered now, played then)
                i = paragraphs.index("[[break]]")
                rest = paragraphs[i + 1:]
                j = rest.index("[[results]]") if "[[results]]" in rest else len(rest)
                b1, b2 = rest[:j], [p for p in rest[j + 1:] if p != "[[results]]"]
                tail = {"rule": rule["name"], "title": rule.get("title") or rule["name"], "song": next_song["id"],
                        "parts": [], "voice": rule.get("voice") or ""}
                for k, part in enumerate((b1, b2)):
                    if not part:
                        continue
                    jing = None if k == 0 else {"sting": "", "bed": ""}
                    f, d = await self.render(rule, part, jing)
                    tail["parts"].append({"file": f, "dur": d, "text": plain(part), "marks": self._marks or
                                          _estimate_marks(part, d)})
                if quiz and quiz.get("reveal_par", -1) > i:
                    quiz = dict(quiz, reveal_in_tail=quiz["reveal_par"] - i - 1)
                paragraphs = paragraphs[:i]
            path = await self.render(rule, paragraphs)
        except Exception as e:
            log.error("segment '%s' failed: %s", rule["name"], e)
            return None
        mark_seen(self.state, keys)
        dur = path[1]
        log.info("segment '%s' planned at %s (%.0fs)", rule["name"], self._local(start).strftime("%a %H:%M:%S"), dur)
        seg = self._add({"kind": "segment", "start": start, "end": start + dur, "file": path[0],
                         "title": rule.get("title") or rule["name"], "artist": self.cfg["station"]["name"],
                         "slot": slot, "text": plain(paragraphs)})
        if quiz and quiz.get("corner") == "riddle-ask":  # the answer comes about an hour later
            after = float((self.cfg.data.get("riddle") or {}).get("answer_after_minutes", 60)) * 60
            self.state["riddles"].append({"id": quiz["riddle"], "asked": seg["start"], "due": seg["start"] + after,
                                          "seg": seg["id"], "answered": None})
            seg["riddle_ask"] = quiz["riddle"]
        if quiz and quiz.get("clue_par"):
            marks = self._marks or _estimate_marks(paragraphs, dur)
            at = lambda i: seg["start"] + (marks[i] if i < len(marks) else dur)  # noqa: E731
            seg["quiz"] = {"corner": quiz["corner"], "answers": quiz["answers"], "answer": quiz["answer"],
                           "artist": quiz.get("artist", ""), "parts": quiz.get("parts", False),
                           "riddle": quiz.get("riddle"), "question": quiz.get("question"),
                           "clues": [round(at(i), 2) for i in quiz["clue_par"] if i < len(paragraphs)],
                           "reveal": round(at(quiz["reveal_par"]), 2) if "reveal_in_tail" not in quiz else None}
            if "reveal_in_tail" in quiz:
                seg["quiz"]["reveal_in_tail"] = quiz["reveal_in_tail"]
        if tail:
            seg["talk_over_wanted"] = float(self.cfg["voice"].get("quiz_break_talk_over", 7))
            tail["head"] = seg["id"]
            self.state["tail"] = tail
        return seg

    def _vcfg(self, rule: dict) -> dict:
        vcfg = dict(self.cfg["voice"])
        for k in ("voice", "speed"):
            if rule.get(k):
                vcfg[k] = rule[k]
        if any(i["type"] == "horror" for i in rule.get("_items", [])):
            vcfg["cache_all"] = True  # every line of a story is kept, so the night's other airings reuse it
        return vcfg

    async def render(self, rule: dict, paragraphs: list[str], jingles: dict | None = None) -> tuple[str, float]:
        vcfg = self._vcfg(rule)
        if jingles is None:
            jingles = dict(self.cfg["jingles"])
            if "sting" in rule:
                jingles["sting"] = rule["sting"] or ""
        jingles = dict(jingles)
        for k in ("sting", "bed"):
            if jingles.get(k):
                try:
                    jingles[k] = await asyncio.to_thread(self.jingles.resolve, jingles[k])
                except Exception as e:  # a missing jingle never costs the whole segment
                    log.warning("jingle %s: %s; the segment goes without it", jingles[k], e)
                    jingles[k] = ""
        # "[[jingle:think]]" in the text: a generated jingle played between the words
        paragraphs = [speech.audio_marker(await asyncio.to_thread(self.jingles.resolve, "auto:" + p[9:-2]))
                      if p.startswith("[[jingle:") else p for p in paragraphs]
        out = str(self.data / "segments" / f"{secrets.token_hex(6)}.wav")
        dur = await asyncio.to_thread(self.tts.render, paragraphs, out, vcfg, jingles)
        marks = getattr(self.tts, "marks", None)
        self._marks = marks.pop(out, None) if isinstance(marks, dict) else None
        return out, dur

    # ---- live interruptions --------------------------------------------
    async def insert_flash(self, paragraphs: list[str], voice: str | None = None, sting: str = "",
                           title: str = "Flash") -> None:
        """Break into the stream as soon as possible: the song fades out, the flash plays,
        then the same song fades back in where it left off. Everything after moves later."""
        path, dur = await self.render({"voice": voice}, paragraphs, {"sting": sting, "bed": ""})
        tr = self.cfg["transitions"]
        gap = float(tr["gap_seconds"])
        t_cut = time.time() + 5.0  # the streamer works ~2.5 s ahead of the clock
        cur = self.item_at(t_cut)
        flash = {"kind": "segment", "file": path, "title": title, "artist": self.cfg["station"]["name"],
                 "text": "\n".join(paragraphs), "id": secrets.token_hex(4)}
        if cur is not None and cur.get("talk_over"):
            cur = self._past_talk_over(cur)  # its tail is already over the next song: break into that song
        if cur is None or cur["kind"] == "segment" or cur["end"] - t_cut < 10:
            # between items, during speech, or a song about to end: go right after it
            t_ins = cur["end"] if cur else t_cut
            idx = self.items.index(cur) + 1 if cur else next(
                (i for i, it in enumerate(self.items) if it["start"] >= t_cut), len(self.items))
            flash.update(start=t_ins, end=t_ins + dur)
            self.items.insert(idx, flash)
        else:
            fade = 2.0
            rewind = fade  # replay the part that faded out
            orig_end = cur["end"]
            idx = self.items.index(cur)
            rest = dict(cur, id=secrets.token_hex(4))
            rest.pop("overlay", None)
            cur.pop("talk_over", None)  # the crossfade into the next song now belongs to the rest
            cur.pop("talk_over_to", None)
            cur["end"] = t_cut
            cur["fade_out"] = fade
            flash.update(start=t_cut, end=t_cut + dur)
            resume = t_cut + dur + gap
            rest["start"] = resume
            rest["src_offset"] = float(cur.get("src_offset", 0)) + (t_cut - cur["start"]) - rewind
            rest["end"] = resume + (orig_end - t_cut) + rewind
            rest["fade_in"] = 1.5
            self.items[idx + 1:idx + 1] = [flash, rest]
        self._normalize(from_index=self.items.index(flash))
        self.save()
        log.info("flash on air at %s (%.0fs): %s", self._local(flash["start"]).strftime("%H:%M:%S"), dur,
                 " ".join(paragraphs)[:120])

    async def insert_next(self, paragraphs: list[str], title: str, voice: str | None = None, sting: str = "") -> dict:
        """Put a segment right after the song or segment on air (a listener message): nothing is cut,
        everything after it moves a little later."""
        path, dur = await self.render({"voice": voice}, paragraphs, {"sting": sting, "bed": ""})
        async with self._lock:
            t = time.time() + 5.0  # the streamer works ~2.5 s ahead of the clock
            cur = self._past_talk_over(self.item_at(t))
            seg = {"kind": "segment", "file": path, "title": title, "artist": self.cfg["station"]["name"],
                   "text": plain(paragraphs), "id": secrets.token_hex(4), "inserted": True}
            if cur is not None:
                idx = self.items.index(cur) + 1
                while idx < len(self.items) and (self.items[idx].get("inserted") or self.items[idx].get("tail_of") or
                                                 self.items[idx].get("title", "").startswith(title[:2])):
                    idx += 1  # after the messages already waiting, so they air in the order they came in
                cur = self.items[idx - 1]
                nxt = self.items[idx] if idx < len(self.items) else None
                self._hand_over(cur, seg, nxt)
                start = cur["end"]
            else:
                idx = next((i for i, it in enumerate(self.items) if it["start"] >= t), len(self.items))
                start = t
            seg.update(start=start, end=start + dur)
            self.items.insert(idx, seg)
            self._normalize(from_index=idx)
            self.save()
        log.info("'%s' on air at %s (%.0fs)", title, self._local(seg["start"]).strftime("%H:%M:%S"), dur)
        return seg

    async def insert_after(self, item_id: str, paragraphs: list[str], title: str, voice: str | None = None,
                           sting: str = "") -> dict | None:
        """A short segment right after a given item (the Discord results right after a corner's answer).
        If that item is already over, it goes in after whatever is on air instead."""
        path, dur = await self.render({"voice": voice}, paragraphs, {"sting": sting, "bed": ""})
        async with self._lock:
            ref = next((it for it in self.items if it.get("id") == item_id), None)
            idx = self.items.index(ref) + 1 if ref is not None else None
            nxt = self.items[idx] if idx is not None and idx < len(self.items) else None
            if ref is None or ref["end"] < time.time() + 4 or (nxt is not None and nxt["start"] < time.time() + 4):
                self._delete_file({"kind": "segment", "file": path})
                fallback = True
            else:
                fallback = False
                seg = {"kind": "segment", "file": path, "title": title, "artist": self.cfg["station"]["name"],
                       "text": plain(paragraphs), "id": secrets.token_hex(4), "inserted": True}
                self._hand_over(ref, seg, nxt)
                gap = TIGHT_GAP if ref.get("tail_of") else float(self.cfg["transitions"]["gap_seconds"])
                seg.update(start=ref["end"] + gap, end=ref["end"] + gap + dur)
                if ref.get("tail_of"):
                    seg["tail_of"] = ref["tail_of"]
                self.items.insert(idx, seg)
                self._normalize(from_index=idx)
                self.save()
        if fallback:
            return await self.insert_next(paragraphs, title, voice=voice, sting=sting)
        log.info("'%s' on air at %s (%.0fs)", title, self._local(seg["start"]).strftime("%H:%M:%S"), dur)
        return seg

    def _past_talk_over(self, cur: dict | None) -> dict | None:
        """Where something can go in after `cur`: a segment on air whose tail already plays over the
        start of the next song can't be changed any more (its decoder is running), so after that song."""
        seen = 0
        while cur is not None and cur["kind"] == "segment" and cur.get("talk_over") and seen < 5:
            nxt = next((x for x in self.items if x.get("id") == cur.get("talk_over_to")), None)
            if nxt is None:
                break
            cur, seen = nxt, seen + 1
        return cur

    def _hand_over(self, prev: dict | None, new: dict, nxt: dict | None) -> None:
        """`new` goes in between prev and nxt. A song that was crossfading into nxt crossfades into
        `new` instead (its tail keeps playing under the jingle), so nothing on air has to change."""
        if prev is not None and prev.get("talk_over"):
            ov = nxt.get("overlay") if nxt is not None and nxt.get("id") == prev.get("talk_over_to") else None
            if prev["kind"] == "song" and ov and ov.get("song"):
                new["overlay"] = nxt.pop("overlay")
                prev["talk_over_to"] = new["id"]
                return
            if prev["start"] > time.time() + 8:  # not on air yet: it gets its full length back
                self._untalk(prev)
        if nxt is not None and nxt.get("overlay"):
            nxt.pop("overlay")  # it no longer follows straight on from the item before

    def _normalize(self, from_index: int = 0) -> None:
        """Push items later so none overlaps the one before it (list order = play order)."""
        items = self.items
        for i in range(max(1, from_index), len(items)):
            prev, it = items[i - 1], items[i]
            if it["start"] < prev["end"] - 0.001:
                delta = prev["end"] - it["start"]
                it["start"] += delta
                it["end"] += delta

    async def preview(self, name: str) -> tuple[str, str]:
        rule = next((r for r in self.cfg["segments"] if r["name"] == name), None)
        if rule is None:
            raise KeyError(name)
        last = self._last_song() or {"title": "Example Song", "artist": "Example Artist", "duration": 200}
        if rule.get("file") and not rule["_items"]:
            src = await asyncio.to_thread(self.jingles.resolve, rule["file"])
            out = self.data / "segments" / f"{secrets.token_hex(6)}.wav"
            await asyncio.to_thread(shutil.copyfile, src, out)  # previews get cleaned up; the jingle stays
            return str(out), "(audio file)"
        upcoming = list(self.state["queue"][:3]) or [last, last, last]
        paragraphs, _ = await self.writer.write(rule, self._local(time.time()), last, upcoming[0],
                                                upcoming=upcoming,
                                                next_segment=self._next_scheduled(time.time(), upcoming))
        if not paragraphs:
            raise ValueError("this segment has nothing to say right now (no fresh headlines?)")
        path, _ = await self.render(rule, paragraphs)
        return path, plain(paragraphs)

    # ---- music selection -----------------------------------------------
    async def _pool(self, source: dict) -> list[dict]:
        if "playlist" in source or "playlists" in source:
            names = source.get("playlists") or [source["playlist"]]
            songs = []
            for n in names:
                songs += await self.nav.playlist(n)
        elif source.get("starred"):
            songs = await self.nav.starred()
        elif source.get("genre"):
            songs = await self.nav.genre(source["genre"])
        else:  # shuffle: the whole library, so every song comes once per cycle
            songs = await self.nav.library()
        rot = self.cfg["rotation"]
        longest = float(source.get("max_song_minutes", rot.get("max_song_minutes") or 0)) * 60
        shortest = float(source.get("min_song_seconds", rot.get("min_song_seconds") or 0))
        if longest:
            songs = [s for s in songs if s["duration"] <= longest]
        if shortest:
            songs = [s for s in songs if s["duration"] >= shortest]
        return songs

    async def _take_song(self, source: dict) -> dict:
        """Next song: from the queue of already-announced songs if any, otherwise a fresh pick."""
        if self.state["queue"]:
            return self.state["queue"].pop(0)
        return await self._pick(source)

    async def _upcoming(self, t: float, n: int) -> list[dict]:
        """Decide the next n songs now (each from the programming block it will play in) so they can be announced."""
        q = self.state["queue"]
        tt = t + sum(s["duration"] for s in q)
        while len(q) < n:
            local = self._local(tt)
            blk = self.cfg.block_for(local.weekday(), local.hour * 60 + local.minute)
            s = await self._pick(blk["source"])
            q.append(s)
            tt += s["duration"]
        return q[:n]

    def _next_scheduled(self, t: float, songs: list[dict]) -> dict | None:
        """The next clock-scheduled segment if it comes during these songs: which, when, after how many songs."""
        if not songs:
            return None
        starts, tt = [], t
        for s in songs:
            starts.append(tt)
            tt += s["duration"]
        slots = self._slots_between(t, tt)
        if not slots:
            return None
        rule, when, _ = slots[0]
        if float(rule.get("chance", 1.0)) < 1.0:  # might not air: don't promise it
            return None
        i = max(k for k, st in enumerate(starts) if st <= when)
        tr = self.cfg["transitions"]
        before = i + 1 if _timing(rule, tr) == "after_song" else i
        return {"rule": rule, "time": when, "songs_before": before}

    async def _pick(self, source: dict) -> dict:
        """A fresh song from the source, measured: same loudness as the others, silent ends trimmed."""
        song = await self._pick_raw(source)
        try:
            return await self.levels.apply(song)
        except Exception as e:  # never let a measurement stop the music
            log.warning("levels: %s", e)
            return song

    async def _pick_raw(self, source: dict) -> dict:
        key = json.dumps(source, sort_keys=True)
        bags = self.state["bags"]
        rot = self.cfg["rotation"]
        recent_songs = self.state["recent_songs"]
        recent_artists = self.state["recent_artists"]

        started = self.state.setdefault("bag_started", {})
        added = self.state.setdefault("bag_added", {})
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
                started[key], added[key] = time.time(), []
            else:
                # the song list is cached for a few hours, so this is cheap; it also reloads the
                # song details after a restart
                pool = pool or await self._pool(source)
                for s in pool:
                    self._songs[s["id"]] = s
                # songs added to the library since this cycle began join it at a random place
                since, done, inbag = float(started.get(key) or 0), set(added.get(key) or []), set(bag)
                new = [s["id"] for s in pool if s["id"] not in inbag and s["id"] not in done
                       and _created(s) > since]
                if new:
                    for sid in new:
                        bag.insert(random.randint(0, len(bag)), sid)
                    added[key] = sorted(done | set(new))
                    log.info("%d new song(s) added to the current cycle", len(new))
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
                if not bag:
                    log.info("every song of %s has played: starting a new shuffled cycle", key)
                return pick
            bags[key] = []
        raise RuntimeError(f"could not pick a song from {source}")


LATE_MARGIN = 4.0      # seconds: an item planned for the past starts this far from now instead
HOLD_BEFORE_DUCK = 90  # seconds: no "coming up" talk this close to an on-time segment
WARM_AHEAD_HOURS = 3   # speak long stories this long before they air
NEWS_AHEAD = 30 * 60   # fetch the feeds of news due this soon
FEATURED_CANDIDATES = 15  # the song corner looks this far ahead in the shuffle for a song with a story


TIGHT_GAP = 0.15  # between the parts of one corner: no audible pause beyond the speaker's own
BREAK_KINDS = {"pokemon_of_day", "anime_of_day", "popculture", "holo"}


def _estimate_marks(paragraphs: list[str], total: float) -> list[float]:
    """Where each paragraph starts, guessed from its length (when the renderer didn't say)."""
    sizes = [SAMPLE_GUESS if p.startswith("[[") else max(1, len(p)) for p in paragraphs]
    out, pos, whole = [], 0.0, float(sum(sizes)) or 1.0
    for n in sizes:
        out.append(round(total * pos / whole, 2))
        pos += n
    return out


SAMPLE_GUESS = 80  # a song sample takes about as long as 80 characters of speech


def _created(song: dict) -> float:
    """When the song was added to the library (Navidrome's 'created'), as a timestamp; 0 if unknown."""
    try:
        return datetime.fromisoformat(str(song.get("created") or "").replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _timing(rule: dict, transitions: dict) -> str:
    """fade (cut the song at the segment's time), duck (on time, the song carries on quietly underneath)
    or after_song (wait for it to end); per segment or global."""
    return rule.get("timing") or transitions["segment_timing"]
