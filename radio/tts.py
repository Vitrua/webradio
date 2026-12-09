"""Kokoro text-to-speech, loaded only while rendering and freed afterwards."""
from __future__ import annotations

import hashlib
import logging
import math
import os
import re
import subprocess
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

import numpy as np
import soundfile as sf

from .pronounce import has_marks, phonemes
from .speech import parse_audio, parse_clip, split_voice, voice_lang

log = logging.getLogger("radio.tts")

MODEL_URLS = {
    "kokoro-v1.0.onnx": "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx",
    "kokoro-v1.0.int8.onnx": "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.int8.onnx",
    "voices-v1.0.bin": "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin",
}

PARAGRAPH_PAUSE = 0.45
RATE = 44100
CACHE_MIN_CHARS = 250       # long paragraphs (stories) are kept, so a repeat airing doesn't re-speak them
CACHE_DAYS = 3
CLIP_RMS = 0.07             # level of a song sample inside a segment, about the voice's level
VOICE_RMS = 0.08            # level of a listener's voice message
MAX_RECORDING = 120.0       # seconds of a recording played at most


def ensure_models(model: str, voices: str) -> None:
    for p in (model, voices):
        path = Path(p)
        if path.exists():
            continue
        url = MODEL_URLS.get(path.name)
        if not url:
            raise FileNotFoundError(f"{p} missing and no download URL known for it")
        path.parent.mkdir(parents=True, exist_ok=True)
        log.info("downloading %s (first start only)...", path.name)
        tmp = path.with_suffix(".part")
        urllib.request.urlretrieve(url, tmp)
        tmp.rename(path)


class TTS:
    def __init__(self, cache_dir: str | Path | None = None):
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.clip_source = None  # song id -> file path or stream URL (set by the planner)
        self._kokoro = None
        self._lock = threading.Lock()
        self._last_used = 0.0
        self._paths = ("", "")
        self.threads = 0  # 0 = from the container's CPU limit
        self.marks: dict[str, list[float]] = {}  # rendered file -> start of each paragraph (seconds)

    def _load(self, model: str, voices: str):
        if self._kokoro is None or self._paths != (model, voices):
            from kokoro_onnx import Kokoro  # heavy import, deferred
            import onnxruntime as rt
            ensure_models(model, voices)
            t = time.time()
            # as many threads as the CPUs this container may use, and no busy-waiting: with a CPU limit
            # (docker "cpus"), more threads than that fight for the same slice and speech gets much slower
            threads = self.threads or cpu_budget()
            so = rt.SessionOptions()
            so.intra_op_num_threads = threads
            so.inter_op_num_threads = 1
            so.add_session_config_entry("session.intra_op.allow_spinning", "0")
            session = rt.InferenceSession(model, so, providers=["CPUExecutionProvider"])
            self._kokoro = Kokoro.from_session(session, voices)
            self._paths = (model, voices)
            log.info("voice model loaded in %.1fs (%d thread%s)", time.time() - t, threads, "" if threads == 1 else "s")
        return self._kokoro

    def maybe_unload(self, keep_seconds: float) -> None:
        if self._kokoro is not None and time.time() - self._last_used > keep_seconds:
            with self._lock:
                self._kokoro = None
                log.info("voice model unloaded (idle)")

    def _cache_path(self, voice: str, text: str, vcfg: dict) -> Path | None:
        if not self.cache_dir or (len(text) < CACHE_MIN_CHARS and not vcfg.get("cache_all")):
            return None
        key = hashlib.sha1(f"{voice}|{vcfg.get('speed', 1.0)}|{vcfg['model']}|{text}".encode()).hexdigest()
        return self.cache_dir / f"{key}.flac"

    def _speak(self, k, paragraph: str, vcfg: dict, styles: dict) -> tuple[np.ndarray, int]:
        """One paragraph as float32 samples (from the cache when it was spoken before)."""
        voice, text = split_voice(paragraph)
        voice = voice or vcfg["voice"]
        path = self._cache_path(voice, text, vcfg)
        if path and path.exists():
            data, sr = sf.read(path, dtype="float32")
            os.utime(path)
            return data, sr
        if voice not in styles:
            styles[voice] = self._style(k, voice)
        lang = voice_lang(voice.split(":")[0].split("+")[0])
        if has_marks(text):  # titles or names in other languages: each part with its own sounds
            samples, sr = k.create(phonemes(k.tokenizer, text, lang), voice=styles[voice],
                                   speed=float(vcfg.get("speed", 1.0)), is_phonemes=True)
        else:
            samples, sr = k.create(text, voice=styles[voice], speed=float(vcfg.get("speed", 1.0)), lang=lang)
        samples = samples.astype(np.float32)
        if path:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                sf.write(path.with_suffix(".tmp.flac"), samples, sr)
                path.with_suffix(".tmp.flac").replace(path)
            except OSError as e:
                log.warning("speech cache: %s", e)
        return samples, sr

    def _clip(self, song_id: str, start: float, seconds: float, sr: int) -> np.ndarray:
        """A few seconds of a song as mono samples at the voice's rate, faded in and out and brought
        to about the voice's level. Silence if the song can't be read."""
        src = self.clip_source(song_id) if self.clip_source else None
        return self._decode(src, start, seconds, sr, CLIP_RMS)

    def _decode(self, src: str | None, start: float, seconds: float, sr: int, level: float) -> np.ndarray:
        if not src:
            return np.zeros(int(sr * 0.5), dtype=np.float32)
        try:
            r = subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-ss", f"{start:.2f}",
                                "-i", src, "-t", f"{seconds:.2f}", "-vn", "-ac", "1", "-ar", str(sr), "-f", "f32le", "-"],
                               capture_output=True, timeout=60)
            x = np.frombuffer(r.stdout, dtype=np.float32).copy()
        except (subprocess.TimeoutExpired, OSError) as e:
            log.warning("song sample: %s", e)
            return np.zeros(int(sr * 0.5), dtype=np.float32)
        if len(x) < sr:
            return np.zeros(int(sr * 0.5), dtype=np.float32)
        rms = float(np.sqrt(np.mean(x ** 2))) or 1.0
        x *= level / rms
        fade = int(sr * 0.4)
        x[:fade] *= np.linspace(0, 1, fade)
        x[-fade:] *= np.linspace(1, 0, fade)
        return np.clip(x, -0.98, 0.98).astype(np.float32)

    def warm(self, paragraphs: list[str], vcfg: dict) -> int:
        """Speak long paragraphs ahead of time into the cache, one at a time (other segments can render
        in between). Returns how many were spoken now."""
        done = 0
        for p in paragraphs:
            voice, text = split_voice(p)
            path = self._cache_path(voice or vcfg["voice"], text, vcfg)
            if not path or path.exists():
                continue
            with self._lock:
                k = self._load(vcfg["model"], vcfg["voices"])
                self._speak(k, p, vcfg, {})
                self._last_used = time.time()
            done += 1
        self.prune()
        return done

    def prune(self) -> None:
        if not self.cache_dir or not self.cache_dir.exists():
            return
        old = time.time() - CACHE_DAYS * 86400
        for f in self.cache_dir.glob("*.flac"):
            try:
                if f.stat().st_mtime < old:
                    f.unlink()
            except OSError:
                pass

    def voices(self, vcfg: dict) -> list[str]:
        with self._lock:
            return sorted(self._load(vcfg["model"], vcfg["voices"]).get_voices())

    def _style(self, k, voice: str):
        """'af_heart' or a blend like 'af_heart:0.7+bf_emma:0.3'."""
        if "+" not in voice and ":" not in voice:
            return voice
        parts = []
        for chunk in voice.split("+"):
            name, _, w = chunk.partition(":")
            parts.append((k.get_voice_style(name.strip()), float(w or 1)))
        total = sum(w for _, w in parts)
        return sum(s * (w / total) for s, w in parts)

    def render(self, paragraphs: list[str], out_path: str, vcfg: dict, jingles: dict) -> float:
        """Speak the paragraphs into a broadcast-ready WAV; returns its duration in seconds."""
        with self._lock:
            k = self._load(vcfg["model"], vcfg["voices"])
            t0 = time.time()
            chunks, sr = [], 24000
            styles: dict[str, object] = {}
            starts, pos = [], 0
            for p in paragraphs:
                starts.append(pos)
                if p in ("[[break]]", "[[results]]") or p.startswith("[[jingle:"):  # handled by the planner
                    continue
                clip = parse_clip(p)
                rec = parse_audio(p)
                try:
                    if clip:  # a few seconds of a song, between the words
                        samples = self._clip(*clip, sr)
                    elif rec:  # a whole recording, e.g. a listener's voice message
                        samples = self._decode(rec, 0.0, MAX_RECORDING, sr, VOICE_RMS)
                    else:
                        samples, sr = self._speak(k, p, vcfg, styles)
                except Exception as e:
                    # one sentence the voice can't say (an odd character, a broken sample) shouldn't
                    # silence a whole corner: try it plainer, else leave that sentence out
                    log.warning("couldn't say %r (%s)", p[:80], e)
                    plain_text = re.sub(r"[^\w\s,.!?'-]", " ", p) if not (clip or rec) else ""
                    try:
                        samples, sr = self._speak(k, plain_text, vcfg, styles) if plain_text.strip() else (
                            np.zeros(1, dtype=np.float32), sr)
                    except Exception:
                        samples = np.zeros(1, dtype=np.float32)
                chunks.append(samples)
                chunks.append(np.zeros(int(sr * PARAGRAPH_PAUSE), dtype=np.float32))
                pos += len(samples) + int(sr * PARAGRAPH_PAUSE)
            self._last_used = time.time()
        audio = np.concatenate(chunks) if chunks else np.zeros(sr, dtype=np.float32)
        log.info("spoke %.1fs of audio in %.1fs", len(audio) / sr, time.time() - t0)
        with tempfile.TemporaryDirectory() as td:
            raw = os.path.join(td, "voice.wav")
            sf.write(raw, audio, sr)
            _master(raw, out_path, vcfg, jingles, len(audio) / sr)
        total = sf.info(out_path).duration
        # where each paragraph starts in the finished file (the sting and a short lead come first)
        lead = max(0.0, total - len(audio) / sr - 0.5)
        self.marks[out_path] = [round(lead + x / sr, 2) for x in starts]
        return total


STING_LOUDNESS = -16.0  # the jingles stay where they are when the voice is made louder or softer


def cpu_limit() -> float:
    """How much CPU this process may really use: the container's CPU limit if there is one (e.g. 1.5)."""
    n = float(len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1))
    try:  # cgroup v2: "max 100000" or "150000 100000"
        quota, period = open("/sys/fs/cgroup/cpu.max").read().split()[:2]
        if quota != "max":
            n = min(n, int(quota) / int(period))
    except (OSError, ValueError):
        try:  # cgroup v1
            quota = int(open("/sys/fs/cgroup/cpu/cpu.cfs_quota_us").read())
            period = int(open("/sys/fs/cgroup/cpu/cpu.cfs_period_us").read())
            if quota > 0:
                n = min(n, quota / period)
        except (OSError, ValueError):
            pass
    return max(0.1, n)


def cpu_budget() -> int:
    """Threads for the voice: the CPU limit rounded UP (1.5 CPUs -> 2 threads, so the half CPU is used too)."""
    return max(1, math.ceil(cpu_limit() - 0.01))


def _master(voice_wav: str, out_path: str, vcfg: dict, jingles: dict, voice_seconds: float) -> None:
    """Loudness-normalise the voice, optionally put a music bed under it and a sting before it."""
    target = float(vcfg.get("loudness", -16))
    sting = jingles.get("sting") or ""
    bed = jingles.get("bed") or ""
    sting = sting if sting and os.path.isfile(sting) else ""
    bed = bed if bed and os.path.isfile(bed) else ""

    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", voice_wav]
    fmt = f"aresample={RATE},aformat=sample_fmts=fltp:channel_layouts=stereo"
    graph = [f"[0:a]{fmt},loudnorm=I={target}:TP=-1.5:LRA=11,{fmt},adelay=250|250,apad=pad_dur=0.5[v]"]
    last = "v"
    n = 1
    if bed:
        cmd += ["-stream_loop", "-1", "-i", bed]
        vol = float(jingles.get("bed_volume", 0.12))
        total = voice_seconds + 0.75
        graph.append(f"[{n}:a]{fmt},volume={vol},atrim=0:{total:.3f},afade=t=in:d=0.5,"
                     f"afade=t=out:st={max(0.0, total - 1.5):.3f}:d=1.5[b]")
        graph.append("[v][b]amix=inputs=2:duration=first:normalize=0[vb]")
        last = "vb"
        n += 1
    if sting:
        cmd += ["-i", sting]
        graph.append(f"[{n}:a]{fmt},loudnorm=I={STING_LOUDNESS}:TP=-1.5[s]")  # jingles keep their level
        graph.append(f"[s][{last}]concat=n=2:v=0:a=1[out]")
        last = "out"
    cmd += ["-filter_complex", ";".join(graph), "-map", f"[{last}]",
            "-ar", str(RATE), "-ac", "2", "-c:a", "pcm_s16le", out_path]
    subprocess.run(cmd, check=True)
