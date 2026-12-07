"""Song analysis: how loud each song is and where its sound really starts and ends.

Every song is measured once (EBU R128 integrated loudness plus silence at both ends) when the
planner picks it, and the result is cached by song id. The streamer then plays each song with a
gain that brings it to the same loudness, so quiet old recordings and loud modern masters sit at
one level and the voice can be set a little above them. Trimming the silence at the ends keeps the
transitions tight.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path

log = logging.getLogger("radio.levels")

VERSION = 2
SILENCE_DB = -50      # quieter than this counts as silence
MIN_SILENCE = 0.4     # seconds
MAX_TRIM_START = 10.0  # never skip more than this at the start (a quiet intro is music)
MAX_TRIM_END = 30.0    # nor more than this at the end (hidden tracks after a long silence get cut)
OUTRO_DROP = 6.0       # LU below the song's loudness: from here on the song is fading out
MIN_OVERLAP, MAX_OVERLAP = 1.5, 10.0  # seconds the next song overlaps this one's ending


class Levels:
    def __init__(self, cfg, nav, path: str | Path):
        self.cfg = cfg
        self.nav = nav
        self.path = Path(path)
        try:
            self.cache = json.loads(self.path.read_text())
        except (OSError, ValueError):
            self.cache = {}
        self._dirty = 0

    def _target(self) -> float:
        return float(self.cfg["voice"].get("music_loudness", -16))

    async def apply(self, song: dict) -> dict:
        """Add gain_db, start_at and a trimmed duration to the song (measured once, then cached)."""
        if "gain_db" in song:
            return song
        info = self.cache.get(song["id"])
        if not info or info.get("v") != VERSION:
            info = await self._measure(song)
            if info:
                self.cache[song["id"]] = info
                self._dirty += 1
                if self._dirty >= 5:
                    self.save()
        song = dict(song)
        loud = info.get("lufs") if info else None
        if loud is None and song.get("track_gain") is not None:
            loud = -18.0 - float(song["track_gain"])  # ReplayGain 2 aims at -18 LUFS
        max_boost = float(self.cfg["voice"].get("music_max_boost", 6))
        song["gain_db"] = round(max(-15.0, min(max_boost, self._target() - loud)), 2) if loud is not None else 0.0
        if info and info.get("end"):
            start = min(float(info.get("start", 0)), MAX_TRIM_START)
            end = max(float(info["end"]), float(info["duration"]) - MAX_TRIM_END)
            if end - start > 20:
                song["start_at"] = round(start, 3)
                song["duration"] = round(end - start, 3)
                if info.get("fade_start") is not None:
                    # the next song comes in where this one starts fading out
                    song["xfade"] = round(min(MAX_OVERLAP, max(MIN_OVERLAP, end - float(info["fade_start"]))), 2)
        return song

    async def _measure(self, song: dict) -> dict | None:
        src = song.get("file") or self.nav.stream_url(song["id"])
        cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-threads", "1", "-i", src, "-vn",
               "-af", f"ebur128=framelog=info,silencedetect=n={SILENCE_DB}dB:d={MIN_SILENCE}",
               "-f", "null", "-"]
        try:
            proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL,
                                                        stderr=asyncio.subprocess.PIPE)
            _, err = await asyncio.wait_for(proc.communicate(), timeout=180)
        except (asyncio.TimeoutError, OSError) as e:
            log.warning("couldn't measure %s: %s", song.get("title"), type(e).__name__)
            try:
                proc.kill()
            except Exception:
                pass
            return None
        text = err.decode("utf-8", "replace")
        lufs = re.findall(r"I:\s+(-?[\d.]+) LUFS", text)
        if not lufs:
            return None
        dur = float(song["duration"])
        m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", text)
        if m:
            dur = int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3])
        starts = [float(x) for x in re.findall(r"silence_start: (-?[\d.]+)", text)]
        ends = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", text)]
        start = ends[0] if starts and starts[0] <= 0.05 and ends else 0.0
        # the last silence that runs to the end of the file (no silence_end after it)
        end = dur
        if starts and len(starts) > len(ends):
            end = starts[-1]
        elif starts and ends and ends[-1] >= dur - 0.1:
            end = starts[-1]
        lufs_v = float(lufs[-1])
        if lufs_v < -70:  # silent or broken file
            return None
        # short-term loudness (3 s window) over time: the last moment the song is still at full strength
        frames = [(float(t), float(sv)) for t, sv in re.findall(r"t:\s*([\d.]+)\s+TARGET:.*?S:\s*(-?[\d.]+)", text)]
        loud = [t for t, sv in frames if sv >= lufs_v - OUTRO_DROP and t <= end]
        fade_start = round(min(end, max(loud) - 2.0), 3) if loud else None  # S (3 s window) lags behind the drop
        return {"v": VERSION, "lufs": lufs_v, "start": round(max(0.0, start), 3),
                "end": round(end, 3), "duration": round(dur, 3), "fade_start": fade_start}

    def save(self) -> None:
        self._dirty = 0
        try:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.cache))
            tmp.replace(self.path)
        except OSError as e:
            log.warning("couldn't save song levels: %s", e)
