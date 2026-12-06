"""Kokoro text-to-speech, loaded only while rendering and freed afterwards."""
from __future__ import annotations

import logging
import os
import subprocess
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

import numpy as np
import soundfile as sf

from .speech import split_voice, voice_lang

log = logging.getLogger("radio.tts")

MODEL_URLS = {
    "kokoro-v1.0.onnx": "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx",
    "kokoro-v1.0.int8.onnx": "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.int8.onnx",
    "voices-v1.0.bin": "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin",
}

PARAGRAPH_PAUSE = 0.45
RATE = 44100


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
    def __init__(self):
        self._kokoro = None
        self._lock = threading.Lock()
        self._last_used = 0.0
        self._paths = ("", "")

    def _load(self, model: str, voices: str):
        if self._kokoro is None or self._paths != (model, voices):
            from kokoro_onnx import Kokoro  # heavy import, deferred
            ensure_models(model, voices)
            t = time.time()
            self._kokoro = Kokoro(model, voices)
            self._paths = (model, voices)
            log.info("voice model loaded in %.1fs", time.time() - t)
        return self._kokoro

    def maybe_unload(self, keep_seconds: float) -> None:
        if self._kokoro is not None and time.time() - self._last_used > keep_seconds:
            with self._lock:
                self._kokoro = None
                log.info("voice model unloaded (idle)")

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
            for p in paragraphs:
                voice, text = split_voice(p)
                voice = voice or vcfg["voice"]
                if voice not in styles:
                    styles[voice] = self._style(k, voice)
                samples, sr = k.create(text, voice=styles[voice], speed=float(vcfg.get("speed", 1.0)),
                                       lang=voice_lang(voice.split(":")[0].split("+")[0]))
                chunks.append(samples.astype(np.float32))
                chunks.append(np.zeros(int(sr * PARAGRAPH_PAUSE), dtype=np.float32))
            self._last_used = time.time()
        audio = np.concatenate(chunks) if chunks else np.zeros(sr, dtype=np.float32)
        log.info("spoke %.1fs of audio in %.1fs", len(audio) / sr, time.time() - t0)
        with tempfile.TemporaryDirectory() as td:
            raw = os.path.join(td, "voice.wav")
            sf.write(raw, audio, sr)
            _master(raw, out_path, vcfg, jingles, len(audio) / sr)
        return sf.info(out_path).duration


STING_LOUDNESS = -16.0  # the jingles stay where they are when the voice is made louder or softer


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
