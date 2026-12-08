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
from datetime import datetime, timedelta

from aiohttp import web

from .config import Config
from .navidrome import Navidrome
from .formats import Features
from .pronounce import Pronunciation
from .kugo import Kugo
from .personal import Personal
from .playout import Planner
from .sources import Sources, feed_url
from .sports import Sports
from .discordbot import DiscordInbox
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
    tts = TTS(os.path.join(data_dir, "tts-cache"))
    planner = Planner(cfg, nav, sources, tts, data_dir)
    broadcaster = Broadcaster(planner, cfg)
    sports = Sports(cfg, planner, lambda: bool(broadcaster.listeners))
    planner.writer.sports = sports
    planner.writer.personal = Personal(cfg)
    planner.writer.kugo = Kugo(cfg)
    planner.writer.features = Features(cfg, sources, data_dir)
    pron = Pronunciation(cfg, nav)  # titles and names in their own language, from the language playlists
    planner.writer.pron = pron
    planner.writer.features.pron = pron

    app = build_app(cfg, planner, broadcaster, tts, sports)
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

    async def prepare_jingles():
        wanted = {cfg["jingles"].get("sting"), (cfg.data.get("sports") or {}).get("sting", "auto:sports")}
        wanted |= {r.get("sting") for r in cfg["segments"]} | {r.get("file") for r in cfg["segments"]}
        wanted.add((cfg.data.get("discord") or {}).get("sting", "auto:discord"))
        cd = cfg.data.get("countdown") or {}
        wanted |= {cd.get("sting", "auto:countdown"), cd.get("alarm_sting", "auto:alarm")}
        for j in sorted(w for w in wanted if w and str(w).startswith("auto:")):
            try:
                await asyncio.to_thread(planner.jingles.resolve, j)
            except Exception as e:
                log.warning("jingle %s: %s", j, e)
    asyncio.create_task(prepare_jingles())

    try:
        await nav.ping()
        log.info("Navidrome reachable at %s", cfg["navidrome"]["url"])
    except Exception as e:
        log.error("Navidrome not reachable yet: %s", e)

    asyncio.create_task(sports.run())
    asyncio.create_task(DiscordInbox(cfg, planner).run())
    while True:
        try:
            if cfg.reload_if_changed():
                nav.update(cfg["navidrome"])
                await planner.replan()
            await pron.refresh()
            await planner.extend(listening=broadcaster.listening())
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
        pron = Pronunciation(cfg, nav)
        await pron.refresh(force=True)
        if pron.playlists:
            print("pronunciation: " + ", ".join(f"'{n}' = {l}" for n, l in pron.playlists.items())
                  + f" ({len(pron.songs)} songs, {len(pron.artists)} artists)")
        else:
            print("pronunciation: no language playlists found (see 'pronunciation' in radio.yaml)")
    except Exception as e:
        print(f"navidrome: ERROR {e}")
    for city in cfg["cities"]:
        try:
            w = await sources.weather(city, cfg["units"])
            print(f"weather {w['city']}: {w['current']['temperature_2m']} degrees, code {w['current']['weather_code']}")
        except Exception as e:
            print(f"weather {city}: ERROR {e}")
    if (cfg.data.get("sports") or {}).get("teams"):
        sp = Sports(cfg, Planner(cfg, nav, sources, None, "/tmp/radio-check"), lambda: False)
        await sp.discover()
        leagues = sorted({lg for t in sp._teams() for lg in t.get("leagues", [])})
        for lg in leagues:
            print(f"sports league {lg}: {'NOT AVAILABLE' if lg in sp._bad_leagues else 'OK'}")
        for m in sorted(sp.matches.values(), key=lambda m: m["start"]):
            print(f"  match: {m['home']['name']} v {m['away']['name']}, {m['competition']}, "
                  f"{datetime.fromtimestamp(m['start'], cfg.tz):%a %d %b %H:%M}, {m['detail']}")
        if not sp.matches:
            print("  no matches for your teams today or tomorrow")
        await sp.close()
    if cfg.data.get("calendar", {}).get("ics"):
        personal = Personal(cfg)
        today = datetime.now(cfg.tz).date()
        try:
            evs = await personal.events()
            print(f"calendar: OK, {len(evs)} events in {cfg['calendar']['ics']}")
            for e in await personal.on_day(today, types=("event", "moon")):
                when = "all day" if e["all_day"] else f"{e['start']:%H:%M}"
                print(f"  today {when}: {e['title']}  [{e['category'] or 'no category'}]")
            for d in (0, 1):
                for e in await personal.on_day(today + timedelta(days=d), types=("birthday",)):
                    print(f"  {'today' if d == 0 else 'tomorrow'} birthday/anniversary: {e['title']}")
        except Exception as e:
            print(f"calendar: ERROR {e}")
        await personal.close()
    if any(i["type"].startswith("kugo") for r in cfg["segments"] for i in r["_items"]):
        kugo = Kugo(cfg)
        try:
            st = await kugo.state()
            leg = st["traveler"]["leg"]
            facts = await kugo.facts()
            print(f"kugo: OK, {st['traveler']['name']} is going from {leg['from']['name']} to {leg['to']['name']}; "
                  f"{len(facts)} city facts read from {kugo.kcfg['site']}")
            print(f"  about {leg['to']['name']}: {await kugo.describe(leg['to']) or '(no fact found)'}")
        except Exception as e:
            print(f"kugo: ERROR {e}")
        await kugo.close()
    kinds = {i["type"] for r in cfg["segments"] for i in r["_items"]}
    if kinds & {"pokemon_of_day", "anime_of_day", "popculture", "holo"}:
        feats = Features(cfg, sources, data_dir)
        today = datetime.now(cfg.tz).date()
        checks = [("pokemon_of_day", "Pokémon of the day", feats.pokemon_data, lambda x: f"#{x['number']} {x['name']}"),
                  ("anime_of_day", "anime/manga of the day", feats.anime_data, lambda x: f"{x['kind'].lower()}: {x['title']}"),
                  ("popculture", "pop culture corner", feats.pop_data, lambda x: f"{x['category']}: {x['title']}")]
        for kind, label, fn, show in checks:
            if kind in kinds:
                try:
                    print(f"{label}: OK, today it's {show(await fn(today))}")
                except Exception as e:
                    print(f"{label}: ERROR {e}")
        if "holo" in kinds:
            try:
                from .formats import pick_of_day
                members = await feats.holo_members()
                print(f"holo corner: OK, {len(members)} members; today's: {pick_of_day(members, today, 'holomem')['name']}")
            except Exception as e:
                print(f"holo corner: ERROR {e}")
        await feats.close()
    for cat, meta in cfg["feeds"].items():
        for f in meta["feeds"]:
            url = feed_url(f)
            items = await sources._feed(url)
            status = f"{len(items)} items, e.g. '{items[0]['title']}'" if items else "NO ITEMS (check the URL)"
            print(f"feed [{cat}] {url}: {status}")
    await nav.close()
    await sources.close()


async def preview(name: str) -> None:
    cfg_path, data_dir = _paths()
    cfg = Config(cfg_path)
    sources = Sources()
    planner = Planner(cfg, Navidrome(cfg["navidrome"]), sources, TTS(os.path.join(data_dir, "tts-cache")), data_dir)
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
