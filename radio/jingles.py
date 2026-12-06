"""Original jingles, composed and synthesized on first use (no samples, no licences needed).

  auto:news        ~4.5 s  warm electric-piano phrase over D - G - A - D, before news / weather segments
  auto:upnext      ~2.6 s  soft low chime, before "coming up" announcements
  auto:sports      ~2.5 s  punchy brass stabs and drums, before live football flashes
  auto:station_id  ~5.5 s  riser, big chord and bells, with the station name spoken over it

Anywhere a jingle file is accepted in radio.yaml, "auto:<name>" uses these; a path uses your own file.
They are generated once into /data/jingles (the station ID again if the name or voice changes).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import tempfile
import threading
from pathlib import Path

import numpy as np
import soundfile as sf

log = logging.getLogger("radio.jingles")
SR = 44100
NAMES = ("news", "upnext", "sports", "station_id")
VERSIONS = {"news": 2, "upnext": 2}  # bump when a design changes, so the new one is composed


def audio_seconds(path: str) -> float:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                         capture_output=True, text=True, check=True).stdout.strip()
    return float(out)


class Jingles:
    def __init__(self, cfg, tts, folder: Path):
        self.cfg = cfg
        self.tts = tts
        self.folder = Path(folder)
        self._lock = threading.Lock()

    def resolve(self, value: str) -> str:
        """'auto:news' -> generated file; a path -> that file; '' -> ''."""
        if not value:
            return ""
        if not str(value).startswith("auto:"):
            if not os.path.isfile(value):
                raise FileNotFoundError(f"jingle file not found: {value}")
            return value
        name = value[5:]
        if name not in NAMES:
            raise ValueError(f"unknown jingle '{value}' (choose from {', '.join('auto:' + n for n in NAMES)})")
        tag = ""
        if name == "station_id":
            v = self.cfg["voice"]
            say = self.cfg["jingles"].get("station_id_text") or self.cfg["station"]["name"]
            tag = "-" + hashlib.sha1(f"{say}|{v['voice']}".encode()).hexdigest()[:8]
        path = self.folder / f"{name}{tag}-v{VERSIONS.get(name, 1)}.wav"
        with self._lock:
            if not path.exists():
                self.folder.mkdir(parents=True, exist_ok=True)
                log.info("composing jingle %s ...", name)
                music, voice_at = COMPOSE[name]()
                if name == "station_id":
                    music = self._add_voice(music, voice_at)
                _master(music, str(path))
        return str(path)

    def _add_voice(self, music: np.ndarray, at: float) -> np.ndarray:
        """Speak the station name over the music, ducking the music under it."""
        if self.tts is None:
            return music
        say = self.cfg["jingles"].get("station_id_text") or self.cfg["station"]["name"]
        try:
            with tempfile.TemporaryDirectory() as td:
                out = os.path.join(td, "v.wav")
                self.tts.render([say + "!"], out, dict(self.cfg["voice"]), {})
                voice, sr = sf.read(out, dtype="float32", always_2d=True)
        except Exception as e:
            log.warning("station ID without voice (%s)", e)
            return music
        voice = voice[int(0.2 * sr):]  # the renderer adds a short lead-in
        start = int(at * SR)
        need = start + len(voice) + int(1.2 * SR)
        if need > len(music):
            music = np.concatenate([music, np.zeros((need - len(music), 2), np.float32)])
        duck = np.ones(len(music), np.float32)
        a, b = start - int(0.15 * SR), start + len(voice)
        ramp = int(0.15 * SR)
        duck[a:b] = 0.45
        duck[a - ramp:a] = np.linspace(1, 0.45, ramp)
        duck[b:b + ramp * 3] = np.linspace(0.45, 1, ramp * 3)
        mix = music * duck[:, None]
        peak = np.abs(music).max() or 1
        mix[start:start + len(voice)] += voice * (0.9 * peak / (np.abs(voice).max() or 1))
        return mix


# ---- synthesis helpers -------------------------------------------------------
def hz(midi: float) -> float:
    return 440.0 * 2 ** ((midi - 69) / 12)


def _t(dur: float) -> np.ndarray:
    return np.arange(int(dur * SR)) / SR


def _env(n: int, attack: float, decay: float) -> np.ndarray:
    t = np.arange(n) / SR
    a = np.clip(t / max(attack, 1e-4), 0, 1)
    return a * np.exp(-t / decay)


def bell(f: float, dur: float = 2.0, decay: float = 1.2) -> np.ndarray:
    t = _t(dur)
    out = np.zeros_like(t)
    for ratio, amp, d in ((1, 1.0, 1.0), (2.0, 0.5, 0.6), (3.0, 0.22, 0.4), (4.16, 0.16, 0.25), (5.43, 0.08, 0.18)):
        out += amp * np.sin(2 * np.pi * f * ratio * t) * _env(len(t), 0.002, decay * d)
    return out * 0.35


def epiano(f: float, dur: float = 1.6) -> np.ndarray:
    t = _t(dur)
    mod = 1.2 * np.exp(-t / 0.25) * np.sin(2 * np.pi * 2 * f * t)
    return 0.4 * np.sin(2 * np.pi * f * t + mod) * _env(len(t), 0.003, 0.9)


def saw(f: float, t: np.ndarray, harmonics: int = 10) -> np.ndarray:
    out = np.zeros_like(t)
    for k in range(1, harmonics + 1):
        if f * k > 9000:
            break
        out += np.sin(2 * np.pi * f * k * t) / k * (1 - k / (harmonics + 2))
    return out


def pad(notes: list[int], dur: float, attack: float = 0.08, decay: float = 2.5) -> np.ndarray:
    t = _t(dur)
    out = np.zeros_like(t)
    for n in notes:
        for cents in (-7, 0, 7):
            out += saw(hz(n) * 2 ** (cents / 1200), t, 8)
    return out / (len(notes) * 3) * _env(len(t), attack, decay) * 0.9


def brass(notes: list[int], dur: float) -> np.ndarray:
    t = _t(dur)
    out = np.zeros_like(t)
    for n in notes:
        bright = 4 + 8 * np.exp(-t / 0.08)  # quick "blat" then mellow
        for k in range(1, 12):
            out += np.sin(2 * np.pi * hz(n) * k * t) / k * np.clip(bright - k + 1, 0, 1)
    env = np.clip(t / 0.012, 0, 1) * np.exp(-t / max(dur * 0.6, 0.05))
    env[-int(0.02 * SR):] *= np.linspace(1, 0, int(0.02 * SR))
    return out / len(notes) * env * 0.45


def bass(f: float, dur: float = 1.0) -> np.ndarray:
    t = _t(dur)
    return (np.sin(2 * np.pi * f * t) + 0.3 * np.sin(4 * np.pi * f * t)) * _env(len(t), 0.004, 0.6) * 0.5


def kick(dur: float = 0.45) -> np.ndarray:
    t = _t(dur)
    f = 45 + 75 * np.exp(-t / 0.035)
    phase = 2 * np.pi * np.cumsum(f) / SR
    return np.sin(phase) * _env(len(t), 0.001, 0.16) * 0.9


def snare(dur: float = 0.22, seed: int = 1) -> np.ndarray:
    t = _t(dur)
    noise = np.diff(np.random.default_rng(seed).standard_normal(len(t) + 1))
    return (0.35 * noise * np.exp(-t / 0.06) + 0.4 * np.sin(2 * np.pi * 190 * t) * np.exp(-t / 0.04)) * 0.6


def riser(dur: float, seed: int = 2) -> np.ndarray:
    """Noise sweeping from dark to bright, getting louder."""
    n = int(dur * SR)
    noise = np.random.default_rng(seed).standard_normal(n + 4096)
    out = np.zeros(n + 4096)
    hop, win = 1024, np.hanning(2048)
    freqs = np.fft.rfftfreq(2048, 1 / SR)
    for i, pos in enumerate(range(0, n, hop)):
        cutoff = 250 * (9000 / 250) ** (pos / n)
        spec = np.fft.rfft(noise[pos:pos + 2048] * win)
        spec *= 1 / (1 + (freqs / cutoff) ** 4)
        out[pos:pos + 2048] += np.fft.irfft(spec)
    out = out[:n]
    return out / (np.abs(out).max() or 1) * np.linspace(0, 1, n) ** 2 * 0.5


class Mix:
    def __init__(self, dur: float):
        self.buf = np.zeros((int(dur * SR), 2), np.float32)

    def add(self, sig: np.ndarray, at: float, gain: float = 1.0, pan: float = 0.0) -> None:
        s = int(at * SR)
        e = min(len(self.buf), s + len(sig))
        if e <= s:
            return
        left, right = np.cos((pan + 1) * np.pi / 4), np.sin((pan + 1) * np.pi / 4)
        self.buf[s:e, 0] += sig[:e - s] * gain * left
        self.buf[s:e, 1] += sig[:e - s] * gain * right


# ---- the four pieces (key of D major) ----------------------------------------
def _news():
    """~4.5 s news theme: a warm electric-piano phrase over D - G - A - D, mid register."""
    m = Mix(5.0)
    beat = 0.3
    chords = [  # (start step, bass note, pad notes)
        (0, 38, [50, 57, 61, 64, 66]),   # Dmaj9
        (6, 43, [55, 59, 62, 66]),       # Gmaj7
        (8, 45, [57, 61, 64, 67]),       # A7
        (10, 38, [50, 57, 62, 66, 69]),  # D
    ]
    for i, (step, low, notes) in enumerate(chords):
        length = 4.5 - step * beat if i == len(chords) - 1 else (chords[i + 1][0] - step) * beat + 0.3
        m.add(pad(notes, length, 0.12, 1.8 if i == len(chords) - 1 else 3.0), step * beat, 0.75)
        m.add(bass(hz(low), length), step * beat, 0.8)
        m.add(kick(), step * beat, 0.55 if i else 0.7)
    melody = [(0, 66), (1, 69), (2, 74), (3, 73), (4, 69), (6, 71), (7, 74), (8, 73), (9, 76), (10, 74)]
    for step, note in melody:
        m.add(epiano(hz(note), 1.8), step * beat, 0.7, pan=-0.2 if note % 2 else 0.2)
    m.add(bell(hz(62), 2.4, 1.4), 10 * beat, 0.35, pan=0.1)  # low bell on the final chord
    return m.buf, 0


def _upnext():
    """~2.6 s soft chime: three low electric-piano notes over a quiet D chord."""
    m = Mix(2.8)
    m.add(pad([50, 54, 57], 2.6, 0.25, 1.6), 0.0, 0.5)
    m.add(bass(hz(38), 2.0), 0.0, 0.45)
    for i, note in enumerate([57, 62, 66, 64]):
        m.add(epiano(hz(note), 1.9), 0.22 * i if i < 3 else 0.9, 0.75 if i < 3 else 0.5, pan=-0.3 + 0.2 * i)
    return m.buf, 0


def _sports():
    m = Mix(3.0)
    beat = 0.2  # 150 bpm, eighth notes
    chords = [([62, 66, 69], 0, 0.12), ([62, 66, 69], 1, 0.12), ([62, 66, 69], 2, 0.12),
              ([67, 71, 74], 4, 0.15), ([69, 73, 76], 5, 0.15), ([62, 66, 69, 74], 6, 1.2)]
    for notes, step, length in chords:
        m.add(brass(notes, length), step * beat, 1.0)
    for step in (0, 2, 4, 6):
        m.add(kick(), step * beat, 0.9)
    for i in range(6):  # snare roll into the last hit
        m.add(snare(seed=i), 4 * beat + i * beat / 3, 0.4 + 0.1 * i, pan=0.15)
    m.add(bass(hz(38), 1.3), 6 * beat, 0.9)
    m.add(snare(0.4, seed=9), 6 * beat, 0.9)
    return m.buf, 0


def _station_id():
    m = Mix(5.0)
    m.add(riser(1.4), 0.0, 0.8)
    hit = 1.4
    m.add(kick(), hit, 1.0)
    m.add(snare(0.5, seed=5), hit, 0.5)
    m.add(pad([50, 57, 61, 64, 66, 69], 3.6, 0.02, 2.2), hit, 1.0)
    m.add(bass(hz(38), 2.5), hit, 1.0)
    for i, n in enumerate([86, 81, 78, 76, 74]):
        m.add(bell(hz(n), 2.0), hit + 0.12 * i, 0.55, pan=0.5 - 0.25 * i)
    return m.buf, hit + 0.35


COMPOSE = {"news": _news, "upnext": _upnext, "sports": _sports, "station_id": _station_id}


def _master(buf: np.ndarray, out: str, target: float = -16.0) -> None:
    """Room reverb, gentle tail fade, loudness to match the voice segments."""
    buf = buf / (np.abs(buf).max() or 1) * 0.8
    fade = int(0.25 * SR)
    buf[-fade:] *= np.linspace(1, 0, fade)[:, None]
    with tempfile.TemporaryDirectory() as td:
        raw = os.path.join(td, "raw.wav")
        sf.write(raw, buf, SR)
        chain = "aecho=0.85:0.55:37|71|113:0.22|0.15|0.09"
        probe = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-i", raw, "-af",
                                f"{chain},loudnorm=I={target}:TP=-1.5:LRA=11:print_format=json", "-f", "null", "-"],
                               capture_output=True, text=True)
        m = json.loads(re.findall(r"\{[^{}]*\"input_i\"[^{}]*\}", probe.stderr)[-1])
        ln = (f"loudnorm=I={target}:TP=-1.5:LRA=11:linear=true:measured_I={m['input_i']}:"
              f"measured_TP={m['input_tp']}:measured_LRA={m['input_lra']}:measured_thresh={m['input_thresh']}")
        subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y", "-i", raw,
                        "-af", f"{chain},{ln},aresample={SR}", "-ac", "2", "-c:a", "pcm_s16le", out], check=True)
