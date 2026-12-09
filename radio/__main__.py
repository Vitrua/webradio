"""Entry point.

  python -m radio                      run the station
  python -m radio check                check config, Navidrome, weather and every news feed
  python -m radio preview <segment>    render one segment to /data/preview.wav and print its script
"""
from __future__ import annotations

import argparse
import asyncio
import random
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
    tts.threads = int(cfg["voice"].get("threads") or 0)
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
    planner.writer.features.nav = nav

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
        wanted |= {(cfg.data.get("riddle") or {}).get("sting", "auto:riddle"), "auto:think"}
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
    asyncio.create_task(DiscordInbox(cfg, planner, nav).run())
    while True:
        try:
            if cfg.reload_if_changed():
                nav.update(cfg["navidrome"])
                await planner.replan()
            await pron.refresh()
            feats = planner.writer.features
            if not feats.riddle_bank.building and time.time() - getattr(feats, "_riddle_try", 0) > 3600:
                asyncio.create_task(feats.refresh_riddles())  # the big riddle bank, built in the background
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
    import builtins
    problems = []
    real_print = builtins.print

    def noting(*a, **k):
        line = " ".join(str(x) for x in a)
        if "ERROR" in line or "NOT AVAILABLE" in line or "NO ITEMS" in line or "SLOW" in line or "FEW CLUES" in line:
            problems.append(line)
        real_print(*a, **k)
    builtins.print = noting
    try:
        await _check()
    finally:
        builtins.print = real_print
    print("\n" + (f"{len(problems)} problem(s):\n  " + "\n  ".join(problems) if problems else "All good."))


async def _check() -> None:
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
    if kinds & {"pokemon_of_day", "anime_of_day", "popculture", "holo", "riddle"}:
        feats = Features(cfg, sources, data_dir)
        from .formats import pick_of_turn, turn_of
        today = datetime.now(cfg.tz).replace(hour=12, minute=0)

        def turns(kind):
            """Today's airings of a corner: (time, turn)."""
            out = []
            for r in cfg["segments"]:
                if any(i["type"] == kind for i in r["_items"]):
                    for m in sorted(r.get("_at") or []):
                        when = today.replace(hour=m // 60, minute=m % 60)
                        out.append((when.strftime("%H:%M"), turn_of(r, when)))
            return out

        checks = [("pokemon_of_day", "Pokémon corner", feats.pokemon_data, lambda x: f"#{x['number']} {x['name']}"),
                  ("anime_of_day", "anime/manga corner", feats.anime_data, lambda x: f"{x['kind'].lower()}: {x['title']}"),
                  ("popculture", "pop culture corner", feats.pop_data, lambda x: f"{x['category']}: {x['title']}")]
        for kind, label, fn, show in checks:
            if kind in kinds:
                try:
                    shown = [f"{t} {show(await fn(n))}" for t, n in turns(kind)]
                    print(f"{label}: OK, today " + "; ".join(shown))
                except Exception as e:
                    print(f"{label}: ERROR {e}")
        if "riddle" in kinds:
            try:
                bank = feats.riddle_bank
                if not bank.bank() or bank.age_days() > 30:
                    print("riddle corner: building the riddle bank (downloads ~9,000 riddles, a minute or two)…")
                    print("  " + (await feats.refresh_riddles(force=True) or "nothing new"))
                rs = feats.riddles()
                left = bank.left(rs)
                per_day = sum(len(r.get("_at") or []) for r in cfg["segments"] if any(i["type"] == "riddle" for i in r["_items"])) or 3
                by = {}
                for r in rs:
                    by[r.get("src", "builtin")] = by.get(r.get("src", "builtin"), 0) + 1
                verdict = "OK" if bank.bank() else "ERROR the riddle bank couldn't be downloaded (only the built-in riddles)"
                print(f"riddle corner: {verdict}, {len(rs)} riddles (" + ", ".join(f"{k} {v}" for k, v in by.items())
                      + f"), {len(rs) - left} asked so far, {left} never asked: enough for "
                      f"{left / per_day / 365:.1f} years at {per_day} a day without a repeat")
                sample = random.sample([r for r in rs if r.get("src") not in ("builtin", "yours")] or rs, k=min(3, len(rs)))
                for r in sample:
                    print(f"  e.g. {r['q']} -> {r['a']}")
            except Exception as e:
                print(f"riddle corner: ERROR {e}")
        if "holo" in kinds:
            try:
                members = await feats.holo_members()
                shown = [f"{t} {pick_of_turn(members, n, 'holomem')['name']}" for t, n in turns("holo")]
                print(f"holo corner: OK, {len(members)} members; today " + "; ".join(shown))
            except Exception as e:
                print(f"holo corner: ERROR {e}")
        await feats.close()
    for cat, meta in cfg["feeds"].items():
        fb = (meta.get("fallback") or {}).get("feeds", [])
        for f in meta["feeds"] + fb:
            url = feed_url(f)
            items = await sources._feed(url)
            status = f"{len(items)} items, e.g. '{items[0]['title']}'" if items else "NO ITEMS (check the URL)"
            print(f"feed [{cat}{' fallback' if f in fb else ''}] {url}: {status}")
    await _check_more(cfg, nav, sources, data_dir, kinds)
    await nav.close()
    await sources.close()


def _cpu_report() -> str:
    """How busy the whole machine is, and whether this container hits its CPU limit."""
    parts = []
    try:
        load = open("/proc/loadavg").read().split()[:3]
        cores = os.cpu_count() or 1
        parts.append(f"machine load {load[0]} / {load[1]} / {load[2]} (1/5/15 min) on {cores} cores")
    except OSError:
        pass
    try:
        stat = dict(line.split() for line in open("/sys/fs/cgroup/cpu.stat"))
        periods, throttled = int(stat.get("nr_periods", 0)), int(stat.get("nr_throttled", 0))
        if periods:
            parts.append(f"radio held back by its CPU limit in {100 * throttled / periods:.0f}% of moments since start")
    except (OSError, ValueError):
        pass
    return "cpu: " + ("; ".join(parts) if parts else "no figures available")


async def _check_more(cfg, nav, sources, data_dir, kinds) -> None:
    """The newer parts: voice, song levels, song corner, horror corner, countdown, Discord, jingles."""
    import time as _t
    from .levels import Levels
    from .tts import cpu_budget, cpu_limit
    # the voice: how fast it speaks on this machine. Segments are spoken while songs play, up to
    # 'lookahead_minutes' before they air, so it may be a bit slower than real time, but not much.
    try:
        tts = TTS()
        tts.threads = int(cfg["voice"].get("threads") or 0)
        vcfg = dict(cfg["voice"])
        ensure = _t.time()
        k = await asyncio.to_thread(tts._load, vcfg["model"], vcfg["voices"])
        loaded = _t.time() - ensure
        await asyncio.to_thread(k.create, "Hello.", voice=vcfg["voice"])  # the first run is always slow
        text = ("Coming up on the radio: a song from the eighties, then the weather for Lugano and Zurich. "
                "Stay with us, there is a lot more music on the way.")
        t0 = _t.time()
        samples, sr = await asyncio.to_thread(k.create, text, voice=vcfg["voice"])
        took, length = _t.time() - t0, len(samples) / sr
        speed = took / length
        if speed < 0.9:
            verdict = "OK"
        elif speed < 1.6:
            verdict = "OK but tight (long corners are spoken while the songs before them play)"
        else:
            verdict = "SLOW (give the container more CPUs: 'cpus' in the compose file)"
        print(f"voice: {verdict}, {length:.1f}s of speech in {took:.1f}s (x{speed:.2f} real time), "
              f"CPU limit {cpu_limit():g} -> {tts.threads or cpu_budget()} thread(s), model loaded in {loaded:.1f}s")
    except Exception as e:
        print(f"voice: ERROR {e}")
    print(_cpu_report())
    # song levels and the song corner, on a few songs of the library
    try:
        lib = await nav.library()
        print(f"library: {len(lib)} songs")
        if lib:
            import random as _r
            sample = _r.sample(lib, min(8, len(lib)))
            lv = Levels(cfg, nav, "/tmp/radio-check-levels.json")
            t0 = _t.time()
            song = await lv.apply(sample[0])
            print(f"song levels: OK, '{song['title']}' by {song['artist']}: gain {song.get('gain_db', 0):+.1f} dB, "
                  f"crossfade {song.get('xfade', '-')} s, measured in {_t.time() - t0:.1f}s")
            if "song_story" in kinds:
                feats = Features(cfg, sources, data_dir)
                best = None
                for sng in sample:
                    info = await feats.song_info(sng)
                    if info["lead"] or info["artist_lead"]:
                        best = (sng, info)
                        if info["lead"]:
                            break
                if best:
                    sng, info = best
                    what = f"article '{info['article']}', {len(info['facts'])} curiosities" if info["lead"] \
                        else "no song article, but the artist has one"
                    print(f"song corner: OK, e.g. '{sng['title']}' by {sng['artist']}: {what}")
                else:
                    print(f"song corner: OK, but none of {len(sample)} random songs has a Wikipedia article "
                          "(it will use the album, year and genre tags)")
                # the guessing game: how many clues a song gets before the sample
                from .formats import _who
                from .pronounce import Pronunciation
                from .segments import SegmentWriter
                feats.nav = nav
                feats.pron = Pronunciation(cfg, nav)
                await feats.pron.refresh(force=True)
                sng = (best or (sample[0], None))[0]
                lines = await feats.song_story(SegmentWriter(cfg, None, {}).phrases(), sng, {"station": cfg["station"]["name"]})
                clip = next((i for i, x in enumerate(lines) if x.startswith("[[clip:")), 0)
                n = max(0, clip - 3)
                prof = await feats.artist_profile(sng["artist"])
                print(f"song quiz: {'OK' if n >= 4 else 'FEW CLUES'}, '{sng['title']}' gets {n} clues before the sample; "
                      f"MusicBrainz: {_who(prof) or 'nothing found for ' + repr(sng['artist'])}")
                await feats.close()
    except Exception as e:
        print(f"library / song corner: ERROR {e}")
    # the horror corner: the list of stories and tonight's one
    if "horror" in kinds:
        try:
            feats = Features(cfg, sources, data_dir)
            from .formats import horror_night
            rule = next(r for r in cfg["segments"] if any(i["type"] == "horror" for i in r["_items"]))
            stories = await feats.horror_list()
            night, _ = horror_night(rule, datetime.now(cfg.tz).replace(hour=22, minute=0))
            story = await feats.horror_data(night)
            if not stories or not story:
                print("horror corner: ERROR no stories could be read from the Creepypasta Wiki")
            else:
                print(f"horror corner: OK, {len(stories)} stories to choose from; tonight: '{story['title']}' "
                      f"by {story.get('author') or 'unknown'}, {story.get('words', 0)} words")
            await feats.close()
        except Exception as e:
            print(f"horror corner: ERROR {e}")
    # countdown appointments in the calendar
    if cfg.data.get("calendar", {}).get("ics") and cfg["countdown"].get("enabled", True):
        personal = Personal(cfg)
        try:
            now = datetime.now(cfg.tz)
            evs = await personal.countdowns(now, now + timedelta(days=7))
            if evs:
                for e in evs:
                    print(f"countdown: '{e['name']}' on {e['start']:%a %d %b %H:%M} "
                          f"(reminders from {cfg['countdown'].get('minutes_before', 90)} minutes before)")
            else:
                print("countdown: OK, no 'radio countdown' appointments in the next 7 days")
        except Exception as e:
            print(f"countdown: ERROR {e}")
        await personal.close()
    # Discord: the token, the bot, the channel and the Message Content intent
    d = cfg.data.get("discord") or {}
    if d.get("enabled"):
        token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
        if not token:
            print("discord: ERROR no token: set RADIO_DISCORD_TOKEN in ~/traefik/.env and recreate the container")
        else:
            import discord
            client = discord.Client(intents=discord.Intents.none())
            try:
                await client.login(token)
                app = await client.application_info()
                ch = await client.fetch_channel(int(d.get("channel_id") or 0))
                intent = app.flags.gateway_message_content or app.flags.gateway_message_content_limited
                print(f"discord: {'OK' if intent else 'ERROR'}, bot '{app.name}', channel #{ch.name} on '{ch.guild.name}'"
                      + ("" if intent else ": turn on Message Content Intent in the developer portal (Bot page)"))
                # what the bot may do in the channel
                try:
                    me = await ch.guild.fetch_member(app.id)
                    perms = ch.permissions_for(me)
                    need = {"View Channel": perms.view_channel, "Send Messages": perms.send_messages,
                            "Add Reactions": perms.add_reactions, "Read Message History": perms.read_message_history,
                            "Embed Links": perms.embed_links}
                    missing = [k for k, v in need.items() if not v]
                    print("discord permissions: " + ("OK" if not missing else "ERROR missing " + ", ".join(missing))
                          + ("" if perms.manage_messages else " (without Manage Messages the control panel isn't pinned)"))
                except Exception as e:
                    print(f"discord permissions: couldn't check ({e})")
                feats = [f"{k} {'on' if (d.get(k) or {}).get('enabled', True) else 'off'}" for k in ("quiz", "requests", "timers")]
                print("discord features: " + ", ".join(feats) + f", control panel {'on' if d.get('panel', True) else 'off'}"
                      + ". Slash commands need the bot invited with the 'applications.commands' scope.")
            except discord.LoginFailure:
                print("discord: ERROR the token was refused (reset it on the Bot page and update .env)")
            except discord.NotFound:
                print(f"discord: ERROR channel {d.get('channel_id')} not found: copy its ID again (Developer Mode)")
            except discord.Forbidden:
                print("discord: ERROR the bot can't see the channel: invite it, and give it View Channels")
            except Exception as e:
                print(f"discord: ERROR {e}")
            finally:
                await client.close()
    else:
        print("discord: off (discord.enabled in radio.yaml)")
    # the stream key, for cover-art links in the stream
    print("cover art links: " + ("OK" if os.environ.get("RADIO_STREAM_KEY") and cfg["station"].get("public_url")
                                 else "off (needs station.public_url and RADIO_STREAM_KEY)"))
    # jingles: all of them composed and ready
    try:
        from .jingles import Jingles, NAMES
        j = Jingles(cfg, TTS(), os.path.join(data_dir, "jingles"))
        t0 = _t.time()
        ready = [n for n in NAMES if await asyncio.to_thread(j.resolve, f"auto:{n}")]
        # every jingle the settings ask for must exist (an unknown one used to silence its segment)
        asked = {r.get("sting") for r in cfg["segments"]} | {cfg["jingles"].get("sting")}
        asked |= {(cfg.data.get(k) or {}).get("sting") for k in ("riddle", "discord", "countdown", "sports")}
        bad = sorted(a for a in asked if a and str(a).startswith("auto:") and a[5:] not in NAMES)
        print(f"jingles: {'OK' if not bad else 'ERROR unknown ' + ', '.join(bad) + ';'} {len(ready)} of {len(NAMES)} "
              f"ready ({_t.time() - t0:.0f}s)")
    except Exception as e:
        print(f"jingles: ERROR {e}")


async def preview(name: str) -> None:
    cfg_path, data_dir = _paths()
    cfg = Config(cfg_path)
    sources = Sources()
    ptts = TTS(os.path.join(data_dir, "tts-cache"))
    ptts.threads = int(cfg["voice"].get("threads") or 0)
    planner = Planner(cfg, Navidrome(cfg["navidrome"]), sources, ptts, data_dir)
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
