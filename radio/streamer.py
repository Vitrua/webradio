"""Turns the playout into one shared MP3 stream, but only while someone is listening.

When the first listener connects, the broadcaster looks up what the playout says is on air at this
exact moment, seeks into it and plays on from there, paced by the wall clock. When the last listener
leaves, ffmpeg is stopped after a short grace period and the CPU goes back to idle.
"""
from __future__ import annotations

import asyncio
import os
import collections
import logging
import time

import numpy as np

from .navidrome import redact

TALKOVER_DUCK = 0.3   # song volume while the voice talks over it (about -10 dB)
TALKOVER_RISE = 2.0   # seconds to come up to full volume after the voice
DUCK_VOLUME = 0.15    # song volume under a segment with timing: duck (about -16 dB)


def _same(a: tuple, b: tuple) -> bool:
    """Same item, same start and end (to the millisecond), same fade: the prefetched decoder fits."""
    return a[0] == b[0] and abs(a[1] - b[1]) < 0.01 and abs(a[2] - b[2]) < 0.001 and a[3] == b[3]


def _gain_filter(db: float) -> str:
    """Bring a song to the station's music loudness; a raised one gets a limiter so it can't clip."""
    if db > 0:
        return f"volume={db:.2f}dB,alimiter=limit=0.95:level=disabled"
    return f"volume={db:.2f}dB"

LISTENING_GRACE = 20 * 60  # plan as if someone listens for this long after the last one left
PREFETCH_SECONDS = 6  # start the next item's decoder this long before the current one ends

log = logging.getLogger("radio.stream")

RATE = 44100
FRAME = 4  # s16le stereo
CHUNK = RATE * FRAME // 10  # 100 ms
LEAD = 2.5  # seconds of audio produced ahead of the wall clock


class Listener:
    def __init__(self, icy: bool):
        self.queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=400)
        self.icy = icy
        self.since_meta = 0
        self.sent_title = None
        self.dropped = False


class Broadcaster:
    def __init__(self, planner, cfg):
        self.planner = planner
        self.cfg = cfg
        self.listeners: set[Listener] = set()
        self._pre = None  # (key, process): the next item's decoder, started before the current one ends
        self.last_listener = 0.0  # when someone was last connected
        self.task: asyncio.Task | None = None
        self._stop_timer: asyncio.TimerHandle | None = None
        self.burst: collections.deque[bytes] = collections.deque()
        self.burst_bytes = 0
        self.on_air: dict | None = None
        self.started_at = 0.0

    @property
    def bitrate(self) -> int:
        return int(self.cfg["station"]["bitrate"])

    # ---- listeners -----------------------------------------------------
    def listening(self, within: float = LISTENING_GRACE) -> bool:
        """Someone is connected, or was a moment ago (phone apps drop and reconnect the stream)."""
        return bool(self.listeners) or time.time() - self.last_listener < within

    def add(self, icy: bool) -> Listener:
        self.last_listener = time.time()
        lst = Listener(icy)
        for chunk in self.burst:
            lst.queue.put_nowait(chunk)
        self.listeners.add(lst)
        if self._stop_timer:
            self._stop_timer.cancel()
            self._stop_timer = None
        if not self.task or self.task.done():
            self.task = asyncio.create_task(self._run())
        return lst

    def remove(self, lst: Listener) -> None:
        self.last_listener = time.time()
        self.listeners.discard(lst)
        if not self.listeners and self.task and not self._stop_timer:
            grace = float(self.cfg["station"]["idle_shutdown_seconds"])
            self._stop_timer = asyncio.get_running_loop().call_later(grace, self._stop_if_idle)

    def _stop_if_idle(self) -> None:
        self._stop_timer = None
        if not self.listeners and self.task:
            log.info("no listeners, stopping the encoder")
            self.task.cancel()

    def _publish(self, data: bytes) -> None:
        self.burst.append(data)
        self.burst_bytes += len(data)
        limit = self.bitrate * 1000 // 8 * 2  # ~2 s for quick start
        while self.burst_bytes > limit and len(self.burst) > 1:
            self.burst_bytes -= len(self.burst.popleft())
        for lst in list(self.listeners):
            try:
                lst.queue.put_nowait(data)
            except asyncio.QueueFull:
                log.info("dropping a listener that can't keep up")
                self.listeners.discard(lst)
                lst.dropped = True

    # ---- the audio pipeline --------------------------------------------
    async def _run(self) -> None:
        log.info("listener connected, starting the encoder")
        enc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
            "-f", "s16le", "-ar", str(RATE), "-ac", "2", "-i", "pipe:0",
            "-c:a", "libmp3lame", "-b:a", f"{self.bitrate}k", "-f", "mp3", "-flush_packets", "1", "pipe:1",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
        reader = asyncio.create_task(self._read_encoder(enc))
        try:
            await self._feed(enc)
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("stream pipeline crashed")
        finally:
            reader.cancel()
            if self._pre and self._pre[1].returncode is None:
                self._pre[1].kill()
            self._pre = None
            if enc.returncode is None:
                enc.kill()
            await enc.wait()
            self.burst.clear()
            self.burst_bytes = 0
            self.on_air = None
            for lst in list(self.listeners):
                lst.dropped = True
            self.listeners.clear()

    async def _read_encoder(self, enc) -> None:
        while True:
            data = await enc.stdout.read(4096)
            if not data:
                return
            self._publish(data)

    async def _feed(self, enc) -> None:
        start = time.time()
        written = 0  # samples
        silence = b"\0" * CHUNK

        def pos() -> float:
            return start + written / RATE

        async def write(data: bytes) -> None:
            nonlocal written
            while pos() - time.time() > LEAD:
                await asyncio.sleep(0.05)
            enc.stdin.write(data)
            await enc.stdin.drain()
            written += len(data) // FRAME

        first = True
        while True:
            t = pos()
            item = self.planner.item_at(t)
            if item is None:
                self.on_air = None
                nxt = self.planner.next_start_after(t)
                until = min(nxt if nxt else t + 1.0, t + 1.0)
                n = max(FRAME, int((until - t) * RATE) * FRAME)
                while n > 0:
                    await write(silence[:min(n, CHUNK)])
                    n -= CHUNK
                continue
            self.on_air = item
            offset = t - item["start"]
            samples = int(round((item["end"] - t) * RATE))
            if samples <= 0:
                await write(b"\0" * FRAME)
                continue
            await self._play(item, t, offset, fade_in=first and offset > 0.5, write=write)
            first = False

    def _input(self, item: dict) -> str:
        if item["kind"] == "segment":
            return item["file"]
        song = item["song"]
        return song.get("file") or self.planner.nav.stream_url(song["id"])

    async def _play(self, item: dict, t0: float, offset: float, fade_in: bool, write) -> None:
        """Decode one item from `offset` seconds in. If the planner shortens the item while it plays
        (a live flash), stop at the new end with a quick fade done here on the PCM."""
        planned_end = item["end"]
        pre, self._pre = self._pre, None
        if pre and pre[1].returncode is None and _same(pre[0], (item.get("id"), t0, planned_end, bool(fade_in))):
            dec = pre[1]  # started a few seconds ago, already open and decoding: no gap
        else:
            if pre and pre[1].returncode is None:
                pre[1].kill()
                await pre[1].wait()
            dec = await self._spawn(item, t0, offset, fade_in)
        prefetched = False
        done = 0  # samples sent for this item

        def target() -> int:
            return max(0, int(round((item["end"] - t0) * RATE)))

        try:
            while done < target():
                if not prefetched and target() - done < PREFETCH_SECONDS * RATE:
                    prefetched = True
                    await self._prefetch(item)
                want = min(CHUNK // FRAME, target() - done)
                try:
                    data = await dec.stdout.readexactly(want * FRAME)
                except asyncio.IncompleteReadError as e:
                    data = e.partial
                data = data[:len(data) // FRAME * FRAME]
                if not data:
                    break
                end = target()
                n = len(data) // FRAME
                if item["end"] != planned_end:  # cut short while playing: fade out by hand
                    fade_n = int(float(item.get("fade_out") or 2.0) * RATE)
                    pos = np.arange(done, done + n)
                    gain = np.clip((end - pos) / max(1, fade_n), 0.0, 1.0)
                    if gain.min() < 1.0:
                        pcm = np.frombuffer(data, dtype=np.int16).reshape(-1, 2).astype(np.float32)
                        data = (pcm * gain[:, None]).astype(np.int16).tobytes()
                if done + n > end:
                    n = end - done
                    data = data[:n * FRAME]
                done += n
                await write(data)
        finally:
            if dec.returncode is None:
                dec.kill()
            _, err = await dec.communicate()
            if err and err.strip():
                log.warning("decoder: %s", redact(err.decode(errors="replace").strip())[:300])
        if done < target() - RATE:
            # the source broke (missing file, network trouble...): don't sit in silence for the rest of
            # its slot, move the programme up and go straight on to what comes next
            missing = (target() - done) / RATE
            if self.planner.close_gap(item, t0 + done / RATE):
                log.warning("'%s' stopped %.0f s early: moving on to the next item", item.get("title"), missing)
                return
        # otherwise keep the clock: fill the rest of its slot with silence
        while done < target():
            n = min(CHUNK // FRAME, target() - done)
            await write(b"\0" * (n * FRAME))
            done += n

    async def _prefetch(self, item: dict) -> None:
        """Start the decoder of whatever follows this item, so it's open and ready when this one ends."""
        nxt = self.planner.item_at(item["end"] + 0.001)
        if not nxt or abs(nxt["start"] - item["end"]) > 0.01:
            return
        try:
            proc = await self._spawn(nxt, nxt["start"], 0.0, False)
        except Exception as e:
            log.warning("prefetch: %s", e)
            return
        if self._pre and self._pre[1].returncode is None:
            self._pre[1].kill()
        self._pre = ((nxt.get("id"), nxt["start"], nxt["end"], False), proc)

    async def _spawn(self, item: dict, t0: float, offset: float, fade_in: bool):
        planned_end = item["end"]
        length = planned_end - t0
        filters = []
        if item.get("fade_in") and offset < 0.05:
            filters.append(f"afade=t=in:d={float(item['fade_in']):.2f}")
        elif fade_in:
            filters.append("afade=t=in:d=0.8")
        fade = float(item.get("fade_out") or 0)
        if fade > 0:
            st = max(0.0, length - fade)
            filters.append(f"afade=t=out:st={st:.3f}:d={min(fade, length):.3f}")
        song = item.get("song") if item["kind"] == "song" else None
        pos = offset + float(item.get("src_offset", 0))          # where we are in the item's own timeline
        src_pos = pos + float((song or {}).get("start_at", 0))  # where that is in the file (silence trimmed)
        if song and song.get("gain_db"):
            filters.insert(0, _gain_filter(float(song["gain_db"])))
        cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error"]
        if src_pos > 0.05:
            cmd += ["-ss", f"{src_pos:.3f}"]
        cmd += ["-i", self._input(item)]
        if item.get("duck_out"):
            # right on time for the next segment: drop to the background level by the end of this item
            d, g = float(item["duck_out"]), float(item.get("duck_volume", DUCK_VOLUME))
            span = item["end"] - item["start"]
            filters.append(f"volume=eval=frame:volume='1-{1 - g:.3f}*clip((t+{offset:.3f}-{span - d:.3f})/{d:.3f},0,1)'")
        second = None  # (input, seek, filters): a second sound mixed in under or over this one
        ov = item.get("overlay")
        if ov and pos < float(ov["len"]) - 0.05:
            over = float(ov["len"])
            T = f"(t+{pos:.3f})"
            if ov.get("song"):
                # crossfade: this song comes in at full strength (a short fade so it doesn't click)
                # over the previous song's fade-out, which is eased down to silence
                prev = ov["song"]
                gain = f"min(1,{T}/0.3)"
                left = over - pos
                tail = ([_gain_filter(float(prev["gain_db"]))] if prev.get("gain_db") else []) + [
                    f"atrim=duration={left:.3f}",
                    f"volume=eval=frame:volume='cos(PI/2*min(1,(t+{pos:.3f})/{over:.3f}))'"]
                second = (self._input({"kind": "song", "song": prev}),
                          float(ov["from"]) + pos + float(prev.get("start_at", 0)), tail)
            elif os.path.exists(ov.get("file", "")):
                # the end of the announcement is still talking: the song fades in softly underneath,
                # then comes up to full volume once the voice is done
                duck, rise = TALKOVER_DUCK, TALKOVER_RISE
                gain = (f"if(lt({T},{over:.3f}),{duck}*pow(min(1,{T}/{over:.3f}),0.7),"
                        f"min(1,{duck}+(1-{duck})*({T}-{over:.3f})/{rise}))")
                second = (ov["file"], float(ov["from"]) + pos, [])
            else:
                gain = ""
            if gain:
                filters.append(f"volume=eval=frame:volume='{gain}'")
        un = item.get("underlay")
        if un and offset < float(un["len"]) - 0.5:
            # the song that was playing carries on quietly under the voice, fading out at its end
            # or when the voice is done, whichever comes first
            left = float(un["len"]) - offset
            fo = min(2.5, left)
            usong = un["song"]
            level = float(un["gain"]) * 10 ** (float(usong.get("gain_db", 0)) / 20)
            second = (self._input({"kind": "song", "song": usong}),
                      float(un["from"]) + offset + float(usong.get("start_at", 0)),
                      [f"volume={level:.4f}", f"atrim=duration={left:.3f}",
                       f"afade=t=out:st={left - fo:.3f}:d={fo:.3f}"])
        if second:
            path, seek, extra = second
            fmt = f"aformat=sample_fmts=fltp:sample_rates={RATE}:channel_layouts=stereo"
            if seek > 0.05:
                cmd += ["-ss", f"{seek:.3f}"]
            cmd += ["-i", path]
            graph = (f"[0:a]{','.join([fmt] + filters)}[m];[1:a]{','.join([fmt] + extra)}[x];"
                     f"[m][x]amix=inputs=2:duration=first:normalize=0,apad[out]")
            cmd += ["-filter_complex", graph, "-map", "[out]"]
        else:
            cmd += ["-vn", "-af", ",".join(filters + ["apad"])]
        cmd += ["-t", f"{length:.6f}", "-f", "s16le", "-ar", str(RATE), "-ac", "2", "pipe:1"]
        return await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.PIPE)
