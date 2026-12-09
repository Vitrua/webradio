"""Loads radio.yaml, fills in defaults and reloads it when the file changes."""
from __future__ import annotations

import copy
import logging
import os
import re
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

log = logging.getLogger("radio.config")

DAY_NAMES = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]

DEFAULTS: dict = {
    "station": {
        "name": "Vitrua Radio",
        "timezone": "Europe/Zurich",
        "bitrate": 192,
        "lookahead_minutes": 15,
        "idle_shutdown_seconds": 20,
        "clock": "24h",
    },
    "navidrome": {
        "url": "http://navidrome:4533",
        "user": "radio",
        "password": "",
        "music_dir": "",
        "navidrome_music_dir": "",
    },
    "voice": {
        "voice": "af_heart",
        "speed": 1.0,
        "loudness": -16,
        "music_loudness": -16,
        "music_max_boost": 6,
        "model": "/models/kokoro-v1.0.onnx",
        "voices": "/models/voices-v1.0.bin",
        "keep_loaded_seconds": 3600,
        "wit": 0.5,
        "quiz_break": True,
        "quiz_break_talk_over": 7,
        "quiz_results_lead": 45,
        "max_quips": 2,
        "threads": 0,
    },
    "units": {"temperature": "celsius", "wind": "kmh"},
    "cities": ["Lugano", "Zurich"],
    "day_groups": {
        "weekday": ["mon", "tue", "wed", "thu", "fri"],
        "weekend": ["sat", "sun"],
    },
    "programming": {
        "weekday": [{"from": "00:00", "source": {"random": True}}],
        "weekend": [{"from": "00:00", "source": {"random": True}}],
    },
    "rotation": {"avoid_repeat_songs": 40, "avoid_repeat_artist": 4, "max_song_minutes": 15, "min_song_seconds": 0},
    "transitions": {
        "segment_timing": "fade",
        "fade_out_seconds": 4,
        "duck_seconds": 1.5,
        "crossfade_seconds": 5,
        "duck_volume": 0.15,
        "min_song_seconds": 45,
        "gap_seconds": 0.4,
    },
    "jingles": {"sting": "auto:news", "bed": "", "bed_volume": 0.12, "station_id_text": ""},
    "segments": [],
    "calendar": {},
    "pronunciation": {"enabled": True, "playlists": {}, "folder": "/music"},
    "discord": {"enabled": False, "channel_id": 0, "allowed_users": [], "max_chars": 800,
                "voice": "", "italian_voice": "if_sara", "sting": "auto:discord", "panel": True,
                "quiz": {"enabled": True, "announce_minutes": 5, "on_air_results": True},
                "requests": {"enabled": True, "per_hour": 6, "sting": ""},
                "timers": {"enabled": True}},
    "riddle": {"answer_after_minutes": 60, "sting": "auto:riddle", "voice": "", "extra_file": "/config/riddles.yaml"},
    "countdown": {"enabled": True, "minutes_before": 90, "when_idle": "skip",
                  "sting": "auto:countdown", "alarm_sting": "auto:alarm", "voice": ""},
    "feeds": {},
    "phrases": {},
}


def _deep_merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict) and k not in ("programming", "feeds", "day_groups"):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


_ENV = re.compile(r"\$\{([A-Z0-9_]+)(?::-([^}]*))?\}")


def _expand_env(text: str) -> str:
    return _ENV.sub(lambda m: os.environ.get(m.group(1), m.group(2) or ""), text)


def _hhmm(value) -> int:
    """'07:30' -> minutes after midnight. YAML may also hand us an int (sexagesimal)."""
    if isinstance(value, int):  # YAML 1.1 parses 07:30 as 450
        return value // 60 if value >= 24 * 60 else value
    h, m = str(value).strip().split(":")
    return int(h) * 60 + int(m)


def _expand_at(at) -> list[int]:
    """at: ["07:00", "12:30"], or {from: "05:00", to: "09:30", every: 45}, or a list mixing both."""
    if at is None:
        return []
    if isinstance(at, (str, int, dict)):
        at = [at]
    out: list[int] = []
    for a in at:
        if isinstance(a, dict):
            start, end, step = _hhmm(a["from"]), _hhmm(a["to"]), int(a.get("every", 60))
            if step <= 0 or end < start:
                raise ValueError(f"bad time range {a}")
            out += list(range(start, end + 1, step))
        else:
            out.append(_hhmm(a))
    return sorted(set(out))


def _normalize_items(items) -> list[dict]:
    """Segment blocks may be written as 'weather', 'news:anime' or {type: news, feed: anime, count: 3}."""
    out = []
    for it in items or []:
        if isinstance(it, str):
            kind, _, arg = it.partition(":")
            d = {"type": kind.strip()}
            if arg:
                d["feed" if kind.strip() == "news" else "text"] = arg.strip()
            out.append(d)
        elif isinstance(it, dict):
            if "type" not in it:  # {news: anime, count: 3} / {text: "..."}: the first key is the block type
                k, v = next(iter(it.items()))
                rest = {kk: vv for kk, vv in it.items() if kk != k}
                if isinstance(v, dict):
                    d = {"type": k, **v, **rest}
                elif v is None:
                    d = {"type": k, **rest}
                else:
                    d = {"type": k, ("feed" if k == "news" else "text"): v, **rest}
                out.append(d)
            else:
                out.append(dict(it))
    return out


class Config:
    def __init__(self, path: str):
        self.path = Path(path)
        self.mtime = 0.0
        self.data: dict = {}
        self.version = 0
        self.load()

    # ---- loading -------------------------------------------------------
    def load(self) -> None:
        raw = yaml.safe_load(_expand_env(self.path.read_text(encoding="utf-8"))) or {}
        data = _deep_merge(DEFAULTS, raw)
        self._validate(data)
        self.data = data
        self.mtime = self.path.stat().st_mtime
        self.version += 1
        log.info("config loaded (v%d) from %s", self.version, self.path)

    def reload_if_changed(self) -> bool:
        try:
            m = self.path.stat().st_mtime
        except FileNotFoundError:
            return False
        if m == self.mtime:
            return False
        try:
            self.load()
            return True
        except Exception as e:  # keep running on the previous config
            log.error("config reload failed, keeping previous config: %s", e)
            self.mtime = m
            return False

    def _validate(self, d: dict) -> None:
        ZoneInfo(d["station"]["timezone"])
        groups = d["day_groups"]
        for g, days in groups.items():
            for day in days:
                if day not in DAY_NAMES:
                    raise ValueError(f"day_groups.{g}: unknown day '{day}' (use {DAY_NAMES})")
        for g, blocks in d["programming"].items():
            if g not in groups and g not in DAY_NAMES:
                raise ValueError(f"programming.{g}: not a day group or day name")
            for b in blocks:
                b["_from"] = _hhmm(b.get("from", "00:00"))
                if "source" not in b:
                    raise ValueError(f"programming.{g}: block without 'source'")
            blocks.sort(key=lambda b: b["_from"])
        feeds = {}
        for cat, v in (d["feeds"] or {}).items():
            if isinstance(v, dict) and "feeds" in v:
                feeds[cat] = dict(v)
            else:
                feeds[cat] = {"feeds": v if isinstance(v, list) else [v]}
        d["feeds"] = feeds
        for i, s in enumerate(d["segments"]):
            s.setdefault("name", f"segment{i + 1}")
            s["_items"] = _normalize_items(s.get("items"))
            s["_at"] = _expand_at(s.get("at"))
            if not s["_items"] and not s.get("file"):
                raise ValueError(f"segment '{s['name']}' needs 'items' (things to say) or 'file' (an audio file)")
            if not s["_at"] and not s.get("every_songs"):
                raise ValueError(f"segment '{s['name']}' needs 'at' times or 'every_songs'")
            days = s.get("days", "all")
            s["_days"] = self._expand_days(days, groups)
            for it in s["_items"]:
                if it["type"] == "news" and it.get("feed") not in d["feeds"]:
                    raise ValueError(f"segment '{s['name']}': unknown feed category '{it.get('feed')}'")

    @staticmethod
    def _expand_days(days, groups) -> set[int]:
        if days in (None, "all", "*"):
            return set(range(7))
        if isinstance(days, str):
            days = [days]
        out: set[int] = set()
        for d in days:
            if d in groups:
                out |= {DAY_NAMES.index(x) for x in groups[d]}
            elif d in DAY_NAMES:
                out.add(DAY_NAMES.index(d))
            else:
                raise ValueError(f"unknown day or day group '{d}'")
        return out

    # ---- helpers -------------------------------------------------------
    def __getitem__(self, k):
        return self.data[k]

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.data["station"]["timezone"])

    def block_for(self, weekday: int, minute: int) -> dict:
        """Programming block active on a weekday (0=Mon) at a minute of the day."""
        prog = self.data["programming"]
        day = DAY_NAMES[weekday]
        blocks = prog.get(day)
        if blocks is None:
            for g, days in self.data["day_groups"].items():
                if day in days and g in prog:
                    blocks = prog[g]
                    break
        if not blocks:
            blocks = next(iter(prog.values()))
        current = blocks[-1]  # before the first 'from', the previous evening's block continues
        for b in blocks:
            if b["_from"] <= minute:
                current = b
        return current
