"""Original jingles, composed and synthesized on first use (no samples, no licences needed).

  auto:news        ~4.5 s  warm electric-piano phrase over D - G - A - D, before news / weather segments
  auto:upnext      ~3.4 s  neo-soul groove (drums, walking bass, warm chord), before "coming up"
  auto:sports      ~2.5 s  punchy brass stabs and drums, before live football flashes
  auto:station_id  ~5.5 s  riser, big chord and bells, with the station name spoken over it
  auto:pokemon     ~3 s    8-bit chiptune fanfare (pulse lead, triangle bass, noise drums)
  auto:anime       ~3.5 s  anime-opening hit: drum fill, brass stabs, sparkling run up
  auto:popculture  ~3.5 s  retro arcade / synthwave: laser zap, pulsing bass, gated snare
  auto:holo        ~3.5 s  idol pop: glockenspiel melody, handclaps, sparkle
  auto:kugo        ~3.5 s  a duck's march: waddling tuba, whistle, and a quack
  auto:alarm       ~3.4 s  alarm clock: bursts of digital beeps (calendar "radio countdown" alarms)
  auto:countdown   ~1.8 s  a clock ticking faster, then a bell (before each countdown reminder)
  auto:horror      ~4.6 s  drone, a wobbly music box, a heartbeat and a dissonant hit
  auto:songcorner  ~3.8 s  vinyl crackle, a needle drop, a warm jazzy chord and a walking bass
  auto:discord     ~2.4 s  a bouncy plucked "message in" figure, before listener messages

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
NAMES = ("news", "upnext", "sports", "station_id", "pokemon", "anime", "popculture", "holo", "kugo",
         "alarm", "countdown", "horror", "songcorner", "discord", "riddle", "timesignal", "think")
VERSIONS = {"news": 2, "upnext": 3}  # bump when a design changes, so the new one is composed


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


def hat(seed: int = 5, decay: float = 0.03) -> np.ndarray:
    """Closed hi-hat: very short, bright noise."""
    n = int(0.12 * SR)
    noise = np.diff(np.random.default_rng(seed).standard_normal(n + 1))
    return noise * np.exp(-np.arange(n) / SR / decay) * 0.12


def _upnext():
    """~3.4 s neo-soul groove: drums, a walking bass line, warm Dm9 stabs, landing on a held chord."""
    m = Mix(3.6)
    s16 = 60 / 110 / 4  # sixteenth note at 110 bpm
    for step in range(0, 16, 2):  # hats on the eighths, accents on the offbeats
        m.add(hat(seed=step), step * s16, 0.6 if step % 4 else 0.35, pan=0.25)
    for step in (0, 10):
        m.add(kick(0.35), step * s16, 0.85)
    for step in (4, 12):
        m.add(clap(seed=step), step * s16, 0.55, pan=-0.1)
        m.add(snare(0.15, seed=step), step * s16, 0.3)
    for step, note, length in [(0, 38, 2), (3, 38, 1), (6, 41, 2), (8, 43, 2), (10, 45, 3), (14, 48, 1), (15, 49, 1)]:
        m.add(bass(hz(note), length * s16 + 0.05), step * s16, 0.8)
    stab = [53, 57, 60, 64]  # Dm9 without the root: F A C E
    for step in (2, 7):
        for k, n in enumerate(stab):
            m.add(epiano(hz(n), 0.35)[: int(0.3 * SR)], step * s16 + 0.004 * k, 0.32, pan=-0.2 + 0.13 * k)
    land = 16 * s16  # the last downbeat: held chord, a deep bass note and a kick
    m.add(kick(0.5), land, 0.9)
    m.add(bass(hz(38), 1.1), land, 0.9)
    m.add(pad([50, 57, 60, 64, 69], 1.3, 0.02, 0.9), land, 0.7)
    for k, n in enumerate(stab + [69]):
        m.add(epiano(hz(n), 1.2), land + 0.006 * k, 0.3, pan=-0.25 + 0.12 * k)
    m.add(hat(seed=40, decay=0.12), land, 0.5, pan=0.25)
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


# ---- corner jingles: each sounds like its topic --------------------------------
def square(f: float, dur: float, duty: float = 0.5, decay: float = 0.4) -> np.ndarray:
    """8-bit style pulse wave (band-limited, so it doesn't alias)."""
    t = _t(dur)
    out = np.zeros_like(t)
    for k in range(1, 16):
        if f * k > 12000:
            break
        out += (2 / (k * np.pi)) * np.sin(np.pi * k * duty) * np.cos(2 * np.pi * f * k * t)
    env = np.clip(t / 0.003, 0, 1) * np.exp(-t / decay)
    env[-int(0.01 * SR):] *= np.linspace(1, 0, int(0.01 * SR))
    return out * env * 0.5


def triangle(f: float, dur: float) -> np.ndarray:
    t = _t(dur)
    out = sum(((-1) ** k) / (2 * k + 1) ** 2 * np.sin(2 * np.pi * f * (2 * k + 1) * t) for k in range(6))
    env = np.clip(t / 0.005, 0, 1)
    env[-int(0.02 * SR):] *= np.linspace(1, 0, int(0.02 * SR))
    return out * env * 0.6


def chip_noise(dur: float, seed: int = 3, decay: float = 0.05) -> np.ndarray:
    """NES-like noise drum: sample-and-hold noise."""
    n = int(dur * SR)
    held = np.repeat(np.random.default_rng(seed).choice([-1.0, 1.0], n // 8 + 1), 8)[:n]
    return held * np.exp(-np.arange(n) / SR / decay) * 0.35


def glock(f: float, dur: float = 1.6) -> np.ndarray:
    """Glockenspiel: bright, pure, quick decay."""
    t = _t(dur)
    out = np.zeros_like(t)
    for ratio, amp, d in ((1, 1.0, 0.9), (2.76, 0.35, 0.25), (5.4, 0.15, 0.1), (8.93, 0.08, 0.05)):
        out += amp * np.sin(2 * np.pi * f * ratio * t) * _env(len(t), 0.001, d)
    return out * 0.35


def clap(seed: int = 4) -> np.ndarray:
    """Handclap: a few quick noise bursts, high-passed."""
    n = int(0.25 * SR)
    rng = np.random.default_rng(seed)
    out = np.zeros(n)
    for i, start in enumerate((0, 0.011, 0.022)):
        s = int(start * SR)
        burst = np.diff(rng.standard_normal(n - s + 1)) * np.exp(-np.arange(n - s) / SR / (0.012 if i < 2 else 0.08))
        out[s:] += burst
    return out * 0.35


def zap(dur: float = 0.35) -> np.ndarray:
    """Arcade laser: a square wave diving in pitch."""
    t = _t(dur)
    f = 2400 * np.exp(-t / 0.08) + 180
    phase = 2 * np.pi * np.cumsum(f) / SR
    return np.sign(np.sin(phase)) * np.exp(-t / 0.15) * 0.18


def sweep_up(dur: float, f0: float = 800, f1: float = 4000) -> np.ndarray:
    """Sparkly rising glissando of quick bell blips."""
    out = np.zeros(int(dur * SR) + SR)
    steps = 12
    for i in range(steps):
        f = f0 * (f1 / f0) ** (i / (steps - 1))
        blip = glock(f, 0.5) * (0.4 + 0.6 * i / steps)
        s = int(i * dur / steps * SR)
        out[s:s + len(blip)] += blip
    return out[:int(dur * SR) + SR // 2]


def gated_snare(seed: int = 7) -> np.ndarray:
    """80s gated-reverb snare."""
    n = int(0.32 * SR)
    noise = np.random.default_rng(seed).standard_normal(n)
    env = np.ones(n) * 0.55
    env[:int(0.01 * SR)] = np.linspace(0, 1, int(0.01 * SR))
    env[-int(0.04 * SR):] = np.linspace(0.55, 0, int(0.04 * SR))
    t = np.arange(n) / SR
    return (noise * env * 0.5 + np.sin(2 * np.pi * 200 * t) * np.exp(-t / 0.05) * 0.6) * 0.55


def quack(dur: float = 0.28, pitch: float = 520) -> np.ndarray:
    """A duck quack: nasal buzz gliding down, shaped by two formants."""
    t = _t(dur)
    f = pitch * (1.15 - 0.35 * t / dur)
    phase = 2 * np.pi * np.cumsum(f) / SR
    buzz = np.zeros_like(t)
    for k in range(1, 30):
        buzz += np.sin(k * phase) / k
    spec = np.fft.rfft(buzz)
    freqs = np.fft.rfftfreq(len(buzz), 1 / SR)
    formants = np.exp(-((freqs - 1100) / 280) ** 2) + 0.7 * np.exp(-((freqs - 2500) / 400) ** 2) + 0.15
    out = np.fft.irfft(spec * formants, len(buzz))
    env = np.clip(t / 0.015, 0, 1) * np.clip((dur - t) / 0.06, 0, 1)
    return out / (np.abs(out).max() or 1) * env * 0.55


def tuba(f: float, dur: float) -> np.ndarray:
    t = _t(dur)
    out = sum(np.sin(2 * np.pi * f * k * t) / k ** 1.3 for k in range(1, 9))
    env = np.clip(t / 0.03, 0, 1) * np.exp(-t / (dur * 0.9))
    env[-int(0.03 * SR):] *= np.linspace(1, 0, int(0.03 * SR))
    return out * env * 0.45


def whistle(f: float, dur: float) -> np.ndarray:
    t = _t(dur)
    vib = 1 + 0.008 * np.sin(2 * np.pi * 5.5 * t) * np.clip(t / 0.15, 0, 1)
    noise = np.random.default_rng(11).standard_normal(len(t)) * 0.03
    env = np.clip(t / 0.04, 0, 1) * np.clip((dur - t) / 0.08, 0, 1)
    return (np.sin(2 * np.pi * np.cumsum(f * vib) / SR) + noise) * env * 0.3


def _pokemon():
    """Chiptune fanfare in C: pulse lead, triangle bass, noise drums."""
    m = Mix(3.4)
    s = 0.125  # sixteenth note at 120 bpm
    lead = [(0, 72, 1), (1, 76, 1), (2, 79, 1), (3, 84, 3), (6, 83, 1), (7, 84, 1), (8, 86, 2), (10, 88, 6)]
    for step, note, length in lead:
        m.add(square(hz(note), length * s + 0.05, 0.25, 0.25 if length < 3 else 0.6), step * s, 0.75)
    for step, note, length in [(0, 64, 3), (3, 67, 3), (6, 69, 4), (10, 72, 6)]:  # harmony, softer, wider pulse
        m.add(square(hz(note), length * s, 0.5, 0.5), step * s, 0.3, pan=0.3)
    for step, note, length in [(0, 48, 3), (3, 43, 3), (6, 45, 4), (10, 48, 6)]:
        m.add(triangle(hz(note), length * s), step * s, 0.8)
    for step in (0, 3, 6, 8, 10):
        m.add(chip_noise(0.15, seed=step, decay=0.04 if step % 2 else 0.09), step * s, 0.6)
    m.add(square(hz(96), 0.5, 0.125, 0.25), 10 * s + 0.04, 0.25, pan=-0.3)  # high "ding" sparkle
    return m.buf, 0


def _anime():
    """Anime-opening hit: drum fill, bright brass stab chord, sparkling run up."""
    m = Mix(3.6)
    for i in range(8):  # snare fill
        m.add(snare(0.18, seed=20 + i), i * 0.07, 0.35 + 0.08 * i, pan=-0.2 + 0.05 * i)
    hit = 0.56
    m.add(kick(), hit, 1.0)
    m.add(snare(0.45, seed=30), hit, 0.8)
    m.add(brass([62, 66, 69, 74], 0.25), hit, 1.0)           # D major stab
    m.add(brass([64, 67, 71, 76], 0.25), hit + 0.3, 0.9)     # E minor
    m.add(brass([66, 69, 73, 78], 1.6), hit + 0.6, 1.0)      # F# minor... lifts into
    m.add(pad([54, 61, 66, 69, 73], 2.2, 0.02, 1.4), hit + 0.6, 0.7)
    m.add(bass(hz(42), 1.6), hit + 0.6, 0.9)
    for step in range(4):
        m.add(kick(), hit + 0.6 + step * 0.3, 0.5)
    m.add(sweep_up(0.7, 1200, 5200), hit + 0.62, 0.45)
    return m.buf, 0


def _popculture():
    """Retro arcade / synthwave: laser zap, pulsing saw bass, gated snare, synth chord."""
    m = Mix(3.8)
    m.add(zap(), 0.0, 1.0, pan=-0.4)
    m.add(zap(0.3), 0.18, 0.7, pan=0.4)
    start = 0.45
    eighth = 0.15  # 200 bpm feel
    bassline = [45, 45, 57, 45, 48, 48, 60, 48, 43, 43, 55, 43, 45, 45, 57, 45]
    for i, n in enumerate(bassline):
        m.add(brass([n], eighth * 0.9), start + i * eighth, 0.55)
    for i in range(0, 16, 4):
        m.add(kick(), start + i * eighth, 0.8)
        m.add(gated_snare(seed=i), start + (i + 2) * eighth, 0.7)
    m.add(pad([57, 64, 69, 72, 76], 2.6, 0.3, 2.0), start, 0.6)
    for i, n in enumerate([81, 84, 88, 93]):  # arpeggio on top
        m.add(square(hz(n), 0.18, 0.25, 0.12), start + 1.2 + i * eighth, 0.3, pan=0.2)
    return m.buf, 0


def _holo():
    """Idol pop: glockenspiel melody, handclaps, warm chord, rising sparkle."""
    m = Mix(3.6)
    m.add(sweep_up(0.6, 1500, 4500), 0.0, 0.4)
    start = 0.55
    beat = 0.25  # 120 bpm quarter = 0.5, eighth = 0.25
    melody = [(0, 79), (1, 81), (2, 84), (3, 86), (4, 88), (6, 86), (7, 91)]
    for step, n in melody:
        m.add(glock(hz(n), 1.4), start + step * beat, 0.8, pan=0.15)
        m.add(epiano(hz(n - 12), 1.2), start + step * beat, 0.25, pan=-0.15)
    for step in (1, 3, 5, 7):
        m.add(clap(seed=step), start + step * beat, 0.6, pan=0.1)
    for step in (0, 2, 4, 6):
        m.add(kick(), start + step * beat, 0.5)
    m.add(pad([60, 64, 67, 71, 74], 2.6, 0.05, 1.6), start, 0.55)   # Cmaj9
    m.add(bass(hz(36), 2.0), start, 0.6)
    m.add(glock(hz(96), 1.6), start + 7 * beat + 0.1, 0.25)
    return m.buf, 0


def _kugo():
    """A duck's march: waddling tuba bass, a cheerful whistle, and a quack."""
    m = Mix(3.8)
    beat = 0.32
    for i, n in enumerate([36, 43, 36, 43, 38, 45, 43, 36]):  # oom-pah waddle
        m.add(tuba(hz(n), beat * 0.8), i * beat, 0.9)
        m.add(snare(0.08, seed=40 + i), i * beat + beat / 2, 0.15)
    for start, n, length in [(0.0, 72, 0.3), (0.32, 76, 0.3), (0.64, 79, 0.62), (1.28, 77, 0.3),
                             (1.6, 74, 0.3), (1.92, 76, 0.62)]:
        m.add(whistle(hz(n), length), start, 0.7, pan=0.2)
    m.add(quack(0.26, 560), 2.6, 0.9, pan=-0.2)
    m.add(quack(0.22, 600), 2.95, 0.7, pan=-0.2)
    m.add(glock(hz(84), 1.0), 2.6, 0.2)
    return m.buf, 0


def beep(f: float, dur: float) -> np.ndarray:
    """Digital alarm-clock beep: a square-ish tone with hard edges."""
    t = _t(dur)
    tone = np.tanh(3 * np.sin(2 * np.pi * f * t)) * 0.5
    env = np.ones_like(t)
    edge = int(0.004 * SR)
    env[:edge] = np.linspace(0, 1, edge)
    env[-edge:] = np.linspace(1, 0, edge)
    return tone * env


def tick(f: float = 1800, dur: float = 0.12, seed: int = 9) -> np.ndarray:
    """A clock tick: a click with a woodblock body."""
    t = _t(dur)
    click = np.random.default_rng(seed).standard_normal(len(t)) * np.exp(-t / 0.002) * 0.4
    body = (np.sin(2 * np.pi * f * t) + 0.5 * np.sin(2 * np.pi * f * 0.5 * t)) * np.exp(-t / 0.035) * 0.6
    return click + body


def _alarm():
    """~3.4 s alarm clock: three bursts of four beeps, the last burst higher."""
    m = Mix(3.6)
    for burst in range(3):
        f = 2000 if burst < 2 else 2400
        for k in range(4):
            m.add(beep(f, 0.09), burst * 1.0 + k * 0.15, 0.9)
    m.add(pad([72, 76, 79, 84], 1.0, 0.01, 0.7), 2.6, 0.35)
    return m.buf, 0


def _countdown():
    """~1.8 s ticking clock speeding up, ending on a soft bell."""
    m = Mix(2.2)
    times, gap = [], 0.28
    t = 0.0
    while t < 1.3:
        times.append(t)
        t += gap
        gap = max(0.1, gap * 0.85)
    for i, t in enumerate(times):
        m.add(tick(1900 if i % 2 else 1500, seed=i), t, 0.9, pan=0.2 if i % 2 else -0.2)
    m.add(pad([57, 64, 69], times[-1] + 0.2, 0.4, 0.3), 0.0, 0.35)  # a quiet tense chord under the ticks
    m.add(glock(hz(88), 1.0), times[-1] + 0.15, 0.6)
    return m.buf, 0


def drone(f: float, dur: float) -> np.ndarray:
    """A dark, slowly breathing drone: three detuned saws, low-passed, swelling in."""
    t = _t(dur)
    out = np.zeros_like(t)
    for detune in (0.995, 1.0, 1.007):
        ph = 2 * np.pi * f * detune * t
        out += sum(np.sin(k * ph) / k for k in range(1, 7))
    out *= (0.6 + 0.4 * np.sin(2 * np.pi * 0.35 * t - np.pi / 2))  # breathing
    env = np.clip(t / (dur * 0.45), 0, 1) ** 2 * np.clip((dur - t) / 0.6, 0, 1)
    return out * env * 0.12


def music_box(f: float, dur: float = 1.4, wobble: float = 0.012) -> np.ndarray:
    """A music-box note, slightly out of tune and wavering, like an old wind-up toy."""
    t = _t(dur)
    vib = 1 + wobble * np.sin(2 * np.pi * 4.3 * t)
    ph = 2 * np.pi * np.cumsum(f * vib) / SR
    out = np.sin(ph) * _env(len(t), 0.002, 0.7) + 0.3 * np.sin(3.98 * ph) * _env(len(t), 0.001, 0.15)
    return out * 0.3


def heartbeat() -> np.ndarray:
    """Lub-dub: two soft, very low thumps."""
    n = int(0.6 * SR)
    t = np.arange(n) / SR
    beat = lambda s, a: np.where(t >= s, np.sin(2 * np.pi * 48 * (t - s)) * np.exp(-(t - s) / 0.07) * a, 0)  # noqa: E731
    return beat(0.0, 0.9) + beat(0.22, 0.65)


def reverse_swell(dur: float = 1.6, seed: int = 13) -> np.ndarray:
    """Noise that rises and stops dead, like a reversed cymbal."""
    t = _t(dur)
    noise = np.random.default_rng(seed).standard_normal(len(t))
    noise = np.convolve(noise, np.ones(6) / 6, mode="same")
    return noise * (t / dur) ** 3 * 0.25


def _horror():
    """~4.6 s: drone, a wobbly music box in a minor key, a heartbeat, a sudden dissonant hit."""
    m = Mix(4.8)
    m.add(drone(hz(28), 4.6), 0.0, 1.0)
    for i, (n, at) in enumerate([(76, 0.3), (79, 0.75), (83, 1.2), (82, 1.65), (79, 2.1), (75, 2.55)]):
        m.add(music_box(hz(n)), at, 0.7, pan=-0.3 + 0.12 * i)
    m.add(heartbeat(), 1.6, 0.8)
    m.add(heartbeat(), 2.45, 0.9)
    m.add(reverse_swell(1.2), 2.0, 0.9)
    hit = 3.2
    m.add(kick(0.6), hit, 0.9)
    m.add(pad([40, 46, 47, 53, 58], 1.5, 0.005, 1.3), hit, 0.8)   # a cluster with a tritone in it
    m.add(music_box(hz(70), 1.4, wobble=0.03), hit + 0.05, 0.5)
    return m.buf, 0


def crackle(dur: float, seed: int = 21) -> np.ndarray:
    """Vinyl crackle: sparse pops over a soft hiss."""
    n = int(dur * SR)
    rng = np.random.default_rng(seed)
    out = rng.standard_normal(n) * 0.006
    for at in rng.integers(0, n - 200, int(dur * 25)):
        out[at:at + 60] += rng.standard_normal(60) * np.exp(-np.arange(60) / 8) * rng.uniform(0.05, 0.25)
    return out


def needle_drop() -> np.ndarray:
    """The thump of a needle landing on a record."""
    n = int(0.25 * SR)
    t = np.arange(n) / SR
    return (np.sin(2 * np.pi * 70 * t) * np.exp(-t / 0.04) * 0.5
            + np.random.default_rng(3).standard_normal(n) * np.exp(-t / 0.01) * 0.2)


def _songcorner():
    """~3.8 s: crackle, a needle drop, then a warm jazzy chord with a walking bass and a brushed hat."""
    m = Mix(4.0)
    m.add(crackle(3.9), 0.0, 1.0)
    m.add(needle_drop(), 0.35, 0.9)
    start = 0.6
    beat = 0.42
    for i, n in enumerate([41, 45, 48, 50]):  # walking bass
        m.add(bass(hz(n), beat * 0.9), start + i * beat, 0.75)
    for i in range(8):
        m.add(hat(seed=60 + i, decay=0.05), start + i * beat / 2, 0.35 if i % 2 else 0.2, pan=0.3)
    for k, n in enumerate([60, 64, 67, 71, 74]):  # Fmaj9-ish, rolled like a piano
        m.add(epiano(hz(n), 2.4), start + 0.02 * k, 0.35, pan=-0.2 + 0.1 * k)
    land = start + 4 * beat
    for k, n in enumerate([58, 62, 65, 69, 72]):
        m.add(epiano(hz(n), 1.8), land + 0.03 * k, 0.35, pan=-0.2 + 0.1 * k)
    m.add(bass(hz(34), 1.4), land, 0.85)
    m.add(kick(0.4), land, 0.6)
    return m.buf, 0


def _discord():
    """~2.4 s: a bouncy 'message in' figure, plucked synth over a bass hop and a snap."""
    m = Mix(2.6)
    s16 = 0.11
    for step, n in [(0, 67), (1, 71), (2, 74), (4, 79), (6, 78), (7, 79)]:
        m.add(square(hz(n), 0.18, 0.25, 0.09), step * s16, 0.45, pan=0.15 if step % 2 else -0.15)
    for step, n in [(0, 43), (4, 47), (8, 43)]:
        m.add(bass(hz(n), 0.3), step * s16, 0.7)
    m.add(kick(0.3), 0, 0.6)
    m.add(clap(seed=9), 4 * s16, 0.45)
    land = 8 * s16
    m.add(kick(0.4), land, 0.7)
    for k, n in enumerate([67, 71, 74, 79]):
        m.add(epiano(hz(n), 1.3), land + 0.015 * k, 0.28, pan=-0.2 + 0.13 * k)
    return m.buf, 0


def _timesignal():
    """~1.6 s: the hourly time check: three bright chime pips going up, and a soft chord under the last."""
    m = Mix(1.8)
    for i, n in enumerate([76, 79, 84]):
        m.add(glock(hz(n), 0.9), i * 0.22, 0.55, pan=-0.2 + 0.2 * i)
    for n in (60, 64, 67, 72):
        m.add(music_box(hz(n), 1.2), 0.44, 0.18)
    return m.buf, 0


def _think():
    """~12 s of thinking time: a clock ticking over a soft, slowly rising pad (Name That Tune, after
    the sample, so there's time to guess), and a bell when time is up."""
    dur = 12.0
    m = Mix(dur + 1.6)
    for i in range(int(dur / 0.5)):
        t = i * 0.5
        m.add(tick(1900 if i % 2 == 0 else 1500, 0.09, seed=9 + i % 2), t, 0.5 + 0.25 * t / dur, pan=-0.25 if i % 2 else 0.25)
    chords = [[57, 60, 64], [58, 62, 65], [60, 64, 67], [62, 65, 69]]  # creeping up, one step every 3 s
    for k, ch in enumerate(chords):
        m.add(pad(ch, 3.2, attack=0.6, decay=1.2), k * 3.0, 0.16 + 0.05 * k)
    m.add(glock(hz(84), 1.5), dur, 0.7)
    m.add(glock(hz(91), 1.4), dur + 0.06, 0.4)
    return m.buf, 0


def _riddle():
    """~2.8 s: a curious question in music: a tiptoeing music-box figure that climbs and stops on an
    unresolved note, with a glockenspiel 'hmm?' on top."""
    m = Mix(3.0)
    step = 0.16
    for i, n in enumerate([69, 72, 71, 74, 72, 76]):          # sneaking up, two steps forward one back
        m.add(music_box(hz(n), 1.0), i * step, 0.5, pan=-0.25 + 0.1 * i)
    for i, n in enumerate([45, 0, 47, 0, 48, 0]):            # pizzicato bass, tiptoe
        if n:
            m.add(bass(hz(n), 0.22), i * step, 0.55)
    q = 6 * step + 0.08
    m.add(glock(hz(79), 1.6), q, 0.55, pan=0.25)              # "hmm..."
    m.add(glock(hz(83), 1.8), q + 0.22, 0.6, pan=-0.25)       # "...?" (a leading tone that never resolves)
    m.add(sweep_up(0.5, 600, 2400), q - 0.1, 0.12)
    return m.buf, 0


COMPOSE = {"news": _news, "upnext": _upnext, "sports": _sports, "station_id": _station_id,
           "pokemon": _pokemon, "anime": _anime, "popculture": _popculture, "holo": _holo, "kugo": _kugo,
           "alarm": _alarm, "countdown": _countdown, "horror": _horror,
           "songcorner": _songcorner, "discord": _discord, "riddle": _riddle, "timesignal": _timesignal, "think": _think}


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


assert set(NAMES) == set(COMPOSE), "every composed jingle must be listed in NAMES (and the other way round)"
