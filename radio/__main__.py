"""Entry point.

  python -m radio                      run the station
  python -m radio check                check config, Navidrome, weather and every news feed
  python -m radio preview <segment>    render one segment to /data/preview.wav and print its script
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import shutil
import time

from aiohttp import web

from .config import Config
from .navidrome import Navidrome
from .playout import Planner
from .sources import Sources
from .streamer import Broadcaster
from .tts import TTS
from .web import build_app

log = logging.getLogger("radio")


def _paths():
    return os.environ.get("RADIO_CONFIG", "/config/radio.yaml"), os.environ.get("RADIO_DATA", "/data")


async def run() -> None:
    cfg_path, data_dir = _paths()
    cfg = Config(cfg_path)
    nav = Navidrome(cfg["navidrome"])
    sources = Sources()
    tts = TTS()
    planner = Planner(cfg, nav, sources, tts, data_dir)
    broadcaster = Broadcaster(planner, cfg)

    app = build_app(cfg, planner, broadcaster, tts)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    port = int(os.environ.get("RADIO_PORT", "8000"))
    await web.TCPSite(runner, "0.0.0.0", port).start()
    log.info("%s on air at :%d (stream: /stream.mp3)", cfg["station"]["name"], port)

    try:
        from .tts import ensure_models
        await asyncio.to_thread(ensure_models, cfg["voice"]["model"], cfg["voice"]["voices"])
    except Exception as e:
        log.error("voice model download failed (segments will be skipped): %s", e)

    try:
        await nav.ping()
        log.info("Navidrome reachable at %s", cfg["navidrome"]["url"])
    except Exception as e:
        log.error("Navidrome not reachable yet: %s", e)

    while True:
        try:
            if cfg.reload_if_changed():
                nav.update(cfg["navidrome"])
                await planner.replan()
            await planner.extend(listening=bool(broadcaster.listeners))
            tts.maybe_unload(float(cfg["voice"]["keep_loaded_seconds"]))
            _cleanup(planner)
        except Exception:
            log.exception("planner loop error")
        await asyncio.sleep(15)


def _cleanup(planner) -> None:
    """Remove rendered previews and orphaned segment files older than an hour."""
    used = {it.get("file") for it in planner.items}
    folder = planner.data / "segments"
    for f in folder.glob("*.wav"):
        if str(f) not in used and time.time() - f.stat().st_mtime > 3600:
            f.unlink(missing_ok=True)


async def check() -> None:
    cfg_path, data_dir = _paths()
    cfg = Config(cfg_path)
    print(f"config OK: {len(cfg['segments'])} segments, programming for {list(cfg['programming'])}")
    nav = Navidrome(cfg["navidrome"])
    sources = Sources()
    try:
        await nav.ping()
        print("navidrome: OK")
        for group, blocks in cfg["programming"].items():
            for b in blocks:
                src = b["source"]
                try:
                    planner = Planner(cfg, nav, sources, None, "/tmp/radio-check")
                    n = len(await planner._pool(src))
                    print(f"  {group} {b['from']}: {src} -> {n} songs")
                except Exception as e:
                    print(f"  {group} {b['from']}: {src} -> ERROR {e}")
    except Exception as e:
        print(f"navidrome: ERROR {e}")
    for city in cfg["cities"]:
        try:
            w = await sources.weather(city, cfg["units"])
            print(f"weather {w['city']}: {w['current']['temperature_2m']} degrees, code {w['current']['weather_code']}")
        except Exception as e:
            print(f"weather {city}: ERROR {e}")
    for cat, feeds in cfg["feeds"].items():
        for f in feeds:
            url = f["url"] if isinstance(f, dict) else f
            items = await sources._feed(url)
            status = f"{len(items)} items, e.g. '{items[0]['title']}'" if items else "NO ITEMS (check the URL)"
            print(f"feed [{cat}] {url}: {status}")
    await nav.close()
    await sources.close()


async def preview(name: str) -> None:
    cfg_path, data_dir = _paths()
    cfg = Config(cfg_path)
    sources = Sources()
    planner = Planner(cfg, Navidrome(cfg["navidrome"]), sources, TTS(), data_dir)
    planner.save = lambda: None  # don't touch the live state
    path, text = await planner.preview(name)
    out = os.path.join(data_dir, "preview.wav")
    shutil.move(path, out)
    print(text)
    print(f"\n-> {out}")
    await sources.close()


def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("phonemizer").setLevel(logging.ERROR)
    ap = argparse.ArgumentParser(prog="radio")
    ap.add_argument("command", nargs="?", default="run", choices=["run", "check", "preview"])
    ap.add_argument("name", nargs="?")
    a = ap.parse_args()
    if a.command == "check":
        asyncio.run(check())
    elif a.command == "preview":
        asyncio.run(preview(a.name))
    else:
        asyncio.run(run())


if __name__ == "__main__":
    main()
