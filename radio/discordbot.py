"""The radio's Discord channel.

A bot watches one channel of your server:
- a text message is read on air, a voice message (or any audio file) is played, each with a short
  introduction, right after the song or segment that is playing (📻 when it has it, ✅ on air);
- quiz: five minutes before a guessing game (Pokémon, anime, pop culture, holo, song corner) the bot
  announces it; while the clues are on air, messages in the channel are guesses (🤔), checked at the
  reveal (✅/❌). Points for guessing early, a monthly scoreboard, and the winners named on air;
- "timer 19:00 pizza" / "timer 25m": a countdown on air and an alarm at that time;
- "request Bohemian Rhapsody - Queen": the song plays right after the song or block on air, with an
  introduction. If it isn't certain which song you mean, the bot offers a list to pick from (also when
  you only write an artist);
- a control panel message with buttons (message on air, request, timer, timers, scores), and the
  slash commands /request (suggests songs as you type), /timer, /timers, /score, /onair.

Setup: create a bot in the Discord developer portal, turn on its Message Content intent, invite it
to your server, put its token in DISCORD_BOT_TOKEN and the channel's ID in discord.channel_id.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from datetime import datetime
from pathlib import Path

from . import speech
from .discordtools import find_songs, guess_matches, norm, parse_timer, similar

log = logging.getLogger("radio.discord")

AUDIO_EXT = (".ogg", ".oga", ".opus", ".mp3", ".m4a", ".wav", ".flac", ".aac", ".webm")
ITALIAN = {"il", "lo", "la", "gli", "le", "un", "una", "che", "di", "da", "per", "con", "non", "sono", "è", "ciao",
           "grazie", "questa", "questo", "della", "delle", "nel", "nella", "anche", "come", "perché", "molto", "ma",
           "ho", "hai", "abbiamo", "oggi", "domani", "sei", "siamo", "buongiorno", "buonasera", "canzone", "radio"}
ENGLISH = {"the", "a", "an", "and", "is", "are", "you", "i", "it", "of", "to", "in", "this", "that", "for", "with",
           "hello", "hi", "thanks", "song", "please", "my", "we", "your", "today", "tomorrow"}

CMD_TIMER = {"timer", "alarm", "sveglia", "remind", "countdown"}
CMD_TIMERS = {"timers", "alarms"}
CMD_CANCEL = {"cancel", "annulla", "stop"}
CMD_REQUEST = {"request", "req", "play", "metti", "suona", "richiesta", "richiedi"}
CMD_SCORE = {"score", "scores", "leaderboard", "classifica", "punti"}
CMD_HELP = {"help", "aiuto", "?"}
CMD_PANEL = {"panel", "pannello"}
CMD_ANSWER = {"answer", "guess", "riddle", "risposta", "indovinello"}
RIDDLE_POINTS = 3     # a solved riddle (+1 for the first)
CORNER_NAMES = {"Pokémon": "Pokémon", "anime": "anime", "manga": "manga", "pop culture": "pop culture",
                "hololive": "holo", "song": "song"}
MAX_GUESSES = 3      # per person and quiz; the first right one counts
GUESS_EARLY = 30     # seconds before the first clue that guesses already count


def looks_italian(text: str) -> bool:
    words = re.findall(r"[a-zàèéìòù']+", text.lower())
    it = sum(w in ITALIAN for w in words)
    en = sum(w in ENGLISH for w in words)
    return it >= 2 and it > en


def tidy(text: str, max_chars: int) -> str:
    """A chat message made readable aloud: no links, custom emoji by name, no markdown symbols."""
    t = re.sub(r"https?://\S+", "", text) if re.sub(r"https?://\S+", "", text).strip() else re.sub(r"https?://\S+", "a link", text)
    t = re.sub(r"<a?:(\w+):\d+>", r"\1", t)                 # custom emoji -> its name
    t = re.sub(r"[*_~`|>#]+", "", t)                         # markdown
    t = re.sub(r"[\U0001F000-\U0001FAFF☀-➿️]", "", t)  # pictographs
    t = re.sub(r"\s+", " ", t).strip()
    if len(t) > max_chars:
        cut = t.rfind(" ", 0, max_chars)
        t = t[:cut if cut > 0 else max_chars].rstrip(",;:") + "…"
    return t


def ts(t: float, style: str = "t") -> str:
    """A Discord timestamp: shown in each reader's own time zone ('R' = 'in 5 minutes')."""
    return f"<t:{int(t)}:{style}>"


class DiscordInbox:
    def __init__(self, cfg, planner, nav=None):
        self.cfg = cfg
        self.planner = planner
        self.nav = nav or getattr(planner, "nav", None)
        self.folder = Path(planner.data) / "discord"
        self.state_file = self.folder / "state.json"
        self.client = None
        self.channel = None
        self.guesses: dict[str, list[dict]] = {}
        self._pending: dict[str, dict] = {}  # a corner's scored quiz, posted once the answer is on air
        self.requests: dict[int, list[float]] = {}  # user -> times of their requests (rate limit)
        try:
            self.state = json.loads(self.state_file.read_text())
        except Exception:
            self.state = {}
        for k in ("announced", "done", "scores", "riddles", "scored"):
            self.state.setdefault(k, {})

    @property
    def settings(self) -> dict:
        return self.cfg.data.get("discord") or {}

    def _part(self, name: str) -> dict:
        return self.settings.get(name) or {}

    def _save(self) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=1))
        os.replace(tmp, self.state_file)

    # ---- connection --------------------------------------------------------
    async def run(self) -> None:
        token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
        s = self.settings
        if not s.get("enabled") or not token:
            return
        if not int(s.get("channel_id") or 0):
            log.warning("discord: set discord.channel_id in radio.yaml")
            return
        import discord  # only needed when the bot is used
        from discord import app_commands

        intents = discord.Intents.default()
        intents.message_content = True
        client = discord.Client(intents=intents)
        tree = app_commands.CommandTree(client)
        self.client = client
        self._commands(tree, discord, app_commands)
        loop_task = None

        @client.event
        async def on_ready():
            nonlocal loop_task
            ch = client.get_channel(int(self.settings.get("channel_id") or 0))
            self.channel = ch
            log.info("discord: connected as %s, listening to #%s", client.user, getattr(ch, "name", "?"))
            if ch is not None:
                try:
                    tree.copy_global_to(guild=ch.guild)
                    await tree.sync(guild=ch.guild)
                except Exception as e:
                    log.warning("discord: slash commands not available (%s). Re-invite the bot with the "
                                "'applications.commands' scope to get them; everything else works.", e)
                if self.settings.get("panel", True):
                    try:
                        await self._ensure_panel()
                    except Exception as e:
                        log.warning("discord: control panel: %s", e)
            if loop_task is None or loop_task.done():
                loop_task = asyncio.create_task(self._loop())

        @client.event
        async def on_message(msg):
            try:
                await self._handle(msg)
            except Exception:
                log.exception("discord message")

        @client.event
        async def on_interaction(inter):
            try:
                await self._component(inter)
            except Exception:
                log.exception("discord button")

        while True:
            try:
                await client.start(token)
            except discord.LoginFailure:
                log.error("discord: the bot token was refused; check DISCORD_BOT_TOKEN")
                return
            except discord.PrivilegedIntentsRequired:
                log.error("discord: turn on 'Message Content Intent' for the bot in the developer portal")
                return
            except Exception as e:
                log.warning("discord: disconnected (%s), retrying in a minute", e)
                await asyncio.sleep(60)

    def _allowed(self, user) -> bool:
        allowed = [int(x) for x in self.settings.get("allowed_users") or []]
        return not allowed or user.id in allowed

    @staticmethod
    def _name(user) -> str:
        return getattr(user, "display_name", None) or user.name

    # ---- messages in the channel ---------------------------------------------
    async def _handle(self, msg) -> None:
        s = self.settings
        if msg.author.bot or msg.channel.id != int(s.get("channel_id") or 0) or not self._allowed(msg.author):
            return
        name = self._name(msg.author)
        content = (msg.content or "").strip()
        word, _, rest = content.partition(" ")
        word = word.lower().lstrip("!/").rstrip(":")
        reply = lambda text, view=None: msg.reply(text, view=view, mention_author=False)  # noqa: E731
        if word in CMD_HELP and not rest:
            return await reply(self._help())
        if word in CMD_PANEL and not rest:
            return await self._ensure_panel(force=True)
        if word in CMD_TIMERS and not rest:
            return await reply(*self._timers_text())
        if word in CMD_CANCEL and (not rest or rest.lower().startswith(("timer", "alarm", "sveglia"))):
            return await reply(*self._timers_text(cancel=True))
        if word in CMD_TIMER and rest and self._part("timers").get("enabled", True):
            return await reply(*await self._set_timer(rest, name))
        if word in CMD_REQUEST and rest and self._part("requests").get("enabled", True):
            text, view = await self._request(msg.author, rest, "")
            return await reply(text, view)
        if word in CMD_SCORE and not rest:
            return await reply(self._scoreboard())
        audio = [a for a in msg.attachments
                 if (a.content_type or "").startswith("audio") or a.filename.lower().endswith(AUDIO_EXT)]
        riddle = self._riddle_for(msg, word)
        if riddle and not audio:
            guess = rest if word in CMD_ANSWER and rest else content
            return await self._riddle_guess(msg, riddle, guess)
        quiz = self._open_quiz()
        if quiz and not audio and content:
            return await self._guess(msg, quiz, content)
        await self._air(msg.author, msg.clean_content or "", audio, msg)

    async def _air(self, user, raw: str, audio: list, msg=None) -> float | None:
        """A listener message on air (text read out, or a recording played). Returns when it airs."""
        s = self.settings
        name = self._name(user)
        text = tidy(raw, int(s.get("max_chars", 800)))
        if not text and not audio:
            return None
        if msg is not None:
            await msg.add_reaction("📻")
        P = self.planner.writer.phrases()
        args = {"name": name, "station": self.cfg["station"]["name"]}
        paragraphs = [P.pick("discord_intro_voice" if audio else "discord_intro", **args)]
        if audio:
            self.folder.mkdir(parents=True, exist_ok=True)
            a = audio[0]
            if a.size > 25 * 1024 * 1024:
                if msg is not None:
                    await msg.add_reaction("⚠️")
                return None
            path = self.folder / f"{getattr(msg, 'id', int(time.time()))}{Path(a.filename).suffix.lower() or '.ogg'}"
            await a.save(path)
            paragraphs.append(speech.audio_marker(str(path)))
            if text:  # a caption with the recording
                paragraphs.append(self._voiced(P, text, args, "discord_caption"))
            paragraphs.append(P.pick("discord_after_voice", **args))
        else:
            paragraphs.append(self._voiced(P, text, args, None))
            paragraphs.append(P.pick("discord_after", **args))
        seg = await self.planner.insert_next(
            [self.planner.writer._clean(p) for p in paragraphs], title=f"💬 Message from {name}",
            voice=s.get("voice") or None, sting=s.get("sting", "auto:discord"))
        if msg is not None:
            asyncio.create_task(self._react_at(msg, seg["start"], "✅"))
        self._prune()
        return seg["start"]

    def _voiced(self, P, text: str, args: dict, lead_key: str | None) -> str:
        """The message itself; in Italian with the Italian voice."""
        if looks_italian(text):
            voice = self.settings.get("italian_voice", "if_sara")
            return speech.with_voice(text, voice)
        if lead_key:
            return P.pick(lead_key, text=text.rstrip("."), **args)
        return text

    async def _react_at(self, msg, start: float, emoji: str) -> None:
        await asyncio.sleep(max(0.0, start - time.time()))
        try:
            await msg.add_reaction(emoji)
        except Exception:
            pass

    def _prune(self) -> None:
        """Keep voice messages for a week."""
        old = time.time() - 7 * 86400
        for f in self.folder.glob("*"):
            if f.name.startswith("state"):
                continue
            try:
                if f.stat().st_mtime < old:
                    f.unlink()
            except OSError:
                pass

    def _help(self) -> str:
        return ("**📻 What you can do here**\n"
                "• Write anything, or send a voice message: it goes **on air** after the song that's playing.\n"
                "• `request Bohemian Rhapsody - Queen` (or just an artist): **request a song**.\n"
                "• `timer 19:00 pizza`, `timer 25m`, `timer 1h30 laundry`: a **countdown** on air and an alarm.\n"
                "• `timers` lists them, `cancel timer` removes one.\n"
                "• During a **quiz**, your messages here are guesses: the earlier you get it, the more points.\n"
                "• **Riddles**: reply to the riddle post (or write `answer …`) before the answer goes on air.\n"
                "• `score`: this month's quiz scoreboard. `panel`: the buttons again.\n"
                "Slash commands too: /request, /timer, /timers, /score, /onair.")

    # ---- quiz ----------------------------------------------------------------
    @staticmethod
    def _quiz_key(seg: dict) -> str:
        return seg.get("slot") or f"{seg['quiz']['corner']}:{seg['quiz']['answer']}:{int(seg['start'] // 600)}"

    def _quizzes(self) -> list[dict]:
        return [it for it in self.planner.items if it.get("quiz")]

    def _open_quiz(self) -> dict | None:
        """The guessing game on air right now (from just before its first clue to the reveal)."""
        if not self._part("quiz").get("enabled", True):
            return None
        now = time.time()
        for it in self._quizzes():
            q = it["quiz"]
            if q["corner"].startswith("riddle"):
                continue
            end = q.get("deadline") or q.get("reveal") or float("inf")
            if q["clues"] and q["clues"][0] - GUESS_EARLY <= now <= max(end, q.get("reveal") or end):
                return it
        return None

    # ---- riddles: posted when asked on air, answered by replying, solved an hour later ----
    def _riddle_for(self, msg, word: str) -> dict | None:
        """The open riddle this message answers: a reply to its post, or 'answer …'."""
        open_ = {rid: r for rid, r in self.state["riddles"].items() if not r.get("solved")}
        if not open_:
            return None
        ref = getattr(getattr(msg, "reference", None), "message_id", None)
        for rid, r in open_.items():
            if ref and ref == r.get("post"):
                return r
        if word in CMD_ANSWER:
            return max(open_.values(), key=lambda r: r["asked"])
        return None

    async def _riddle_guess(self, msg, r: dict, text: str) -> None:
        mine = [g for g in r["guesses"] if g["uid"] == msg.author.id]
        if len(mine) >= MAX_GUESSES:
            await msg.add_reaction("✋")
            return
        r["guesses"].append({"uid": msg.author.id, "name": self._name(msg.author), "text": text[:200],
                             "t": time.time(), "msg": msg.id})
        self._save()
        await msg.add_reaction("🤔")

    async def _riddle_post(self, seg: dict) -> None:
        q = seg["quiz"]
        due = next((x["due"] for x in self.planner.state.get("riddles", []) if x["id"] == q["riddle"]),
                   seg["start"] + 3600)
        m = await self.channel.send(
            f"🧩 **Riddle:** {q['question']}\nReply to this message with your answer (or write `answer …`). "
            f"Up to {MAX_GUESSES} guesses each; {RIDDLE_POINTS} points if you get it, +1 for the first. "
            f"The answer is on air around {ts(due)} ({ts(due, 'R')}).")
        self.state["riddles"][q["riddle"]] = {"post": m.id, "question": q["question"], "answer": q["answer"],
                                              "answers": q["answers"], "asked": time.time(), "guesses": []}

    async def _riddle_results(self, seg: dict) -> None:
        q = seg["quiz"]
        r = self.state["riddles"].get(q["riddle"])
        if not r or r.get("solved"):
            return
        r["solved"] = time.time()
        winners, seen = [], set()
        for g in sorted(r["guesses"], key=lambda g: g["t"]):
            mark = "➖" if g["uid"] in seen else "❌"
            if g["uid"] not in seen and guess_matches(g["text"], r["answers"]):
                seen.add(g["uid"])
                winners.append({**g, "points": RIDDLE_POINTS + (1 if not winners else 0)})
                mark = "✅"
            try:
                await (await self.channel.fetch_message(g["msg"])).add_reaction(mark)
            except Exception:
                pass
        month = datetime.now(self.cfg.tz).strftime("%Y-%m")
        board = self.state["scores"].setdefault(month, {})
        for w in winners:
            e = board.setdefault(str(w["uid"]), {"name": w["name"], "points": 0, "wins": 0})
            e["name"] = w["name"]
            e["points"] += w["points"]
            e["wins"] += 1
        lines = [f"🧩 The answer to *{r['question']}* is **{r['answer']}**!"]
        if winners:
            lines.append(" · ".join(f"{'🥇' if i == 0 else '✅'} {w['name']} (+{w['points']})" for i, w in enumerate(winners)))
            lines.append(self._scoreboard(short=True))
        elif r["guesses"]:
            lines.append("Nobody got it this time!")
        try:
            post = await self.channel.fetch_message(r["post"])
            await post.reply("\n".join(lines), mention_author=False)
        except Exception:
            await self.channel.send("\n".join(lines))
        if winners and self._part("quiz").get("on_air_results", True):
            P = self.planner.writer.phrases()
            line = P.pick("riddle_winner", name=winners[0]["name"], points=speech.num(winners[0]["points"]),
                          station=self.cfg["station"]["name"])
            paras = [line]
            if len(winners) > 1:
                paras.append(P.pick("quiz_winner_others", others=_and([w["name"] for w in winners[1:]]),
                                    station=self.cfg["station"]["name"]))
            await self.planner.insert_next([self.planner.writer._clean(p) for p in paras], title="🧩 Riddle results",
                                           voice=self.settings.get("voice") or None, sting="")
        # forget solved riddles after a day
        for rid in [k for k, v in self.state["riddles"].items() if v.get("solved") and v["solved"] < time.time() - 86400]:
            del self.state["riddles"][rid]

    async def _guess(self, msg, seg: dict, text: str) -> None:
        key = self._quiz_key(seg)
        q = seg["quiz"]
        if q.get("deadline") and time.time() > q["deadline"]:
            await msg.add_reaction("⏰")  # the answer is about to be said: too late for this one
            return
        mine = [g for g in self.guesses.get(key, []) if g["uid"] == msg.author.id]
        if len(mine) >= MAX_GUESSES:
            await msg.add_reaction("✋")
            return
        self.guesses.setdefault(key, []).append({"uid": msg.author.id, "name": self._name(msg.author),
                                                 "text": text[:200], "t": time.time(), "msg": msg})
        await msg.add_reaction("🤔")

    async def _loop(self) -> None:
        """Every few seconds: announce the quizzes coming up, score the ones just revealed."""
        while True:
            try:
                await self._quiz_tick()
            except Exception:
                log.exception("discord quiz")
            await asyncio.sleep(10)

    async def _quiz_tick(self) -> None:
        q_cfg = self._part("quiz")
        if not q_cfg.get("enabled", True) or self.channel is None:
            return
        now = time.time()
        ahead = float(q_cfg.get("announce_minutes", 5)) * 60
        changed = False
        for seg in self._quizzes():
            q, key = seg["quiz"], self._quiz_key(seg)
            if q["corner"] == "riddle-ask":
                if q.get("riddle") and q["riddle"] not in self.state["riddles"] and q["reveal"] <= now < q["reveal"] + 1800:
                    await self._riddle_post(seg)
                    changed = True
                continue
            if q["corner"] == "riddle":
                if q.get("riddle") in self.state["riddles"] and not self.state["riddles"][q["riddle"]].get("solved") \
                        and q["reveal"] + 1 <= now:
                    await self._riddle_results(seg)
                    changed = True
                continue
            first = q["clues"][0] if q["clues"] else seg["start"]
            reveal = q.get("reveal") or float("inf")  # a corner's answer is planned with its song
            if key not in self.state["announced"] and now < reveal and first - now <= ahead:
                self.state["announced"][key] = now
                changed = True
                await self.channel.send(self._announcement(seg, first))
            if q.get("tail"):
                # guesses close a little before the song ends: the speaker's lines about them are
                # made in time to follow the answer
                if key not in self.state["scored"] and q["deadline"] <= now < reveal + 600:
                    self.state["scored"][key] = now
                    changed = True
                    res = self._score(seg, key)
                    self._pending[key] = res
                    if res["any"] and self._part("quiz").get("on_air_results", True):
                        paras = self._results_lines(seg, res)
                        if paras:
                            asyncio.create_task(self.planner.insert_after(
                                q["tail"], [self.planner.writer._clean(p) for p in paras], title="🎯 Quiz results",
                                voice=self.settings.get("voice") or None))
                if key not in self.state["done"] and reveal + 1 <= now < reveal + 600:
                    self.state["done"][key] = now
                    changed = True
                    res = self._pending.pop(key, None) or self._score(seg, key)
                    await self._post_results(seg, res)
                continue
            if key not in self.state["done"] and reveal + 1 <= now < reveal + 600:
                self.state["done"][key] = now
                changed = True
                await self._results(seg, key)
        for k in ("announced", "done", "scored"):
            for old in [x for x, t in self.state[k].items() if t < now - 3 * 86400]:
                del self.state[k][old]
        if changed:
            self._save()

    def _announcement(self, seg: dict, first: float) -> str:
        corner = seg["quiz"]["corner"]
        what = {"Pokémon": "a **Pokémon** to guess", "anime": "an **anime** to guess", "manga": "a **manga** to guess",
                "pop culture": "a **pop culture** mystery", "hololive": "a **hololive** member to guess",
                "song": "a **song** to guess"}.get(corner, "a quiz")
        n = len(seg["quiz"]["clues"])
        song = (" You can keep guessing during the song that plays before the answer."
                if seg["quiz"]["corner"] in ("Pokémon", "anime", "manga", "pop culture", "hololive") else "")
        return (f"🎯 Quiz {ts(first, 'R')} on {self.cfg['station']['name']}: {what}! The clues start at "
                f"{ts(first)}. Type your guesses here while they're on air: {n} clues, and the earlier you get "
                f"it, the more points (up to {n + 1}). Up to {MAX_GUESSES} guesses each.{song}")

    def _points(self, q: dict, t: float) -> tuple[int, int]:
        """(clues heard when the guess came, points for it)."""
        heard = max(1, sum(1 for c in q["clues"] if c <= t))
        return heard, max(1, len(q["clues"]) - heard + 1)

    def _score(self, seg: dict, key: str) -> dict:
        """Who got it, who didn't (and with what), points on the scoreboard."""
        q = seg["quiz"]
        guesses = self.guesses.pop(key, [])
        winners, artist_only, seen, marks = [], [], set(), []
        for g in sorted(guesses, key=lambda g: g["t"]):
            mark = "❌"
            if g["uid"] in seen:
                mark = "➖"  # already scored with an earlier guess
            elif guess_matches(g["text"], q["answers"], q.get("parts", False)):
                seen.add(g["uid"])
                heard, pts = self._points(q, g["t"])
                winners.append({**g, "heard": heard, "points": pts + (1 if not winners else 0),
                                "in_song": bool(q["clues"]) and g["t"] > q["clues"][-1] + 20 and bool(q.get("tail"))})
                mark = "✅"
            elif q["corner"] == "song" and q.get("artist") and guess_matches(g["text"], [q["artist"]], True):
                artist_only.append({**g, "points": 1})
                mark = "🎤"
            marks.append((g, mark))
        # someone who first got the artist and later the title only counts once, with the title
        artist_only = [a for i, a in enumerate(artist_only) if a["uid"] not in seen
                       and a["uid"] not in [x["uid"] for x in artist_only[:i]]]
        right = seen | {a["uid"] for a in artist_only}
        missed = {}
        for g in guesses:  # each person's last wrong guess, for "Anna said Raichu"
            if g["uid"] not in right:
                missed[g["uid"]] = g
        month = datetime.now(self.cfg.tz).strftime("%Y-%m")
        board = self.state["scores"].setdefault(month, {})
        for w in winners + artist_only:
            e = board.setdefault(str(w["uid"]), {"name": w["name"], "points": 0, "wins": 0})
            e["name"] = w["name"]
            e["points"] += w["points"]
            e["wins"] += 1 if w in winners else 0
        return {"winners": winners, "artist_only": artist_only, "missed": list(missed.values()), "marks": marks,
                "any": bool(guesses), "month": month}

    async def _post_results(self, seg: dict, res: dict) -> None:
        """In the channel, once the answer has been said on air."""
        q = seg["quiz"]
        for g, mark in res["marks"]:
            try:
                await g["msg"].add_reaction(mark)
            except Exception:
                pass
        await self._champion_of_last_month(res["month"])
        winners, artist_only = res["winners"], res["artist_only"]
        lines = [f"🎯 It was **{q['answer']}**!"]
        if winners:
            medals = ["🥇", "🥈", "🥉"]
            lines.append(" · ".join(f"{medals[i] if i < 3 else '✅'} {w['name']} "
                                    + ("during the song" if w.get("in_song") else
                                       f"after {w['heard']} clue{'s' if w['heard'] > 1 else ''}")
                                    + f" (+{w['points']})" for i, w in enumerate(winners)))
        if artist_only:
            lines.append("🎤 Right artist: " + ", ".join(f"{a['name']} (+1)" for a in artist_only))
        if res["any"] and not winners and not artist_only:
            lines.append("Nobody got it this time!")
        if winners or artist_only:
            lines.append(self._scoreboard(short=True))
        try:
            await self.channel.send("\n".join(lines))
        except Exception as e:
            log.warning("discord: quiz results: %s", e)

    def _results_lines(self, seg: dict, res: dict) -> list[str]:
        """What the speaker says about the Discord guesses: the winners, and who missed with what."""
        P = self.planner.writer.phrases()
        q = seg["quiz"]
        st = self.cfg["station"]["name"]
        winners = res["winners"]
        out = []
        if winners:
            w = winners[0]
            args = {"name": w["name"], "station": st, "points": speech.num(w["points"]), "answer": q["answer"],
                    "clues": speech.num(w["heard"]) + (" clue" if w["heard"] == 1 else " clues")}
            key = ("quiz_res_song" if w.get("in_song") else "quiz_winner_first" if w["heard"] <= 2 else "quiz_winner")
            out.append(P.pick(key, **args))
            if len(winners) > 1:
                out.append(P.pick("quiz_winner_others", others=_and([x["name"] for x in winners[1:]]), station=st))
        for m in res["missed"][:2]:
            guess = tidy(m["text"], 40).rstrip("?!.")
            guess = guess.title() if guess.islower() else guess
            if guess and len(guess.split()) <= 5:
                out.append(P.pick("quiz_res_miss", name=m["name"], guess=guess, answer=q["answer"], station=st))
        if res["missed"] and not winners:
            out.insert(0, P.pick("quiz_res_nobody", answer=q["answer"], station=st))
        # "Cutting it close! two points." -> "... Two points."
        return [re.sub(r"(^|[.!?]\s+)([a-z])", lambda m: m.group(1) + m.group(2).upper(), x) for x in out]

    async def _results(self, seg: dict, key: str) -> None:
        """A quiz without a song before the answer (the song corner): score, post, and say it after."""
        res = self._score(seg, key)
        await self._post_results(seg, res)
        if res["winners"] and self._part("quiz").get("on_air_results", True):
            paras = self._results_lines(seg, res)
            await self.planner.insert_next([self.planner.writer._clean(p) for p in paras], title="🎯 Quiz results",
                                           voice=self.settings.get("voice") or None, sting="")

    async def _champion_of_last_month(self, month: str) -> None:
        """The first quiz of a new month crowns last month's champion."""
        if self.state.get("month") == month:
            return
        last = self.state.get("month")
        self.state["month"] = month
        board = self.state["scores"].get(last or "", {})
        if not board:
            return
        best = max(board.values(), key=lambda e: e["points"])
        await self.channel.send(f"🏆 The quiz champion of {last} is **{best['name']}** with {best['points']} points! "
                                f"New month, new scoreboard.")
        P = self.planner.writer.phrases()
        await self.planner.insert_next([self.planner.writer._clean(P.pick(
            "quiz_champion", name=best["name"], points=speech.num(best["points"]), station=self.cfg["station"]["name"]))],
            title="🏆 Quiz champion", voice=self.settings.get("voice") or None, sting="")

    def _scoreboard(self, short: bool = False) -> str:
        month = datetime.now(self.cfg.tz).strftime("%Y-%m")
        board = sorted(self.state["scores"].get(month, {}).values(), key=lambda e: -e["points"])
        if not board:
            return "🏆 No quiz points yet this month."
        if short:
            return "🏆 This month: " + ", ".join(f"{e['name']} {e['points']}" for e in board[:5])
        medals = ["🥇", "🥈", "🥉"]
        rows = [f"{medals[i] if i < 3 else f'{i + 1}.'} **{e['name']}**: {e['points']} points, {e['wins']} "
                f"quiz{'zes' if e['wins'] != 1 else ''} solved" for i, e in enumerate(board[:10])]
        return f"🏆 **Quiz scoreboard, {datetime.now(self.cfg.tz).strftime('%B %Y')}**\n" + "\n".join(rows)

    # ---- timers ----------------------------------------------------------------
    async def _set_timer(self, text: str, name: str) -> tuple[str, object]:
        now = datetime.now(self.cfg.tz)
        parsed = parse_timer(text, now)
        if not parsed:
            return ("⏰ I couldn't find a time in that. Try `timer 19:00 pizza`, `timer 25m`, `timer 1h30 laundry` "
                    "or `timer in 10 minutes`.", None)
        when, label = parsed
        if (when - now).total_seconds() < 60:
            return "⏰ That's less than a minute away: set it at least a minute ahead.", None
        if (when - now).days >= 7:
            return "⏰ Timers can be up to a week ahead.", None
        timer = await self.planner.add_timer(when.timestamp(), label, name)
        try:  # said on air too, right after the song or segment playing
            P = self.planner.writer.phrases()
            minutes = max(1, round((when.timestamp() - time.time()) / 60))
            line = P.pick("timer_set", name=name, left=speech.duration(minutes), event=label or "your timer",
                          station=self.cfg["station"]["name"])
            await self.planner.insert_next([self.planner.writer._clean(line[:1].upper() + line[1:])],
                                           title="⏰ Timer set", voice=self.settings.get("voice") or None,
                                           sting=self.cfg["countdown"].get("sting", "auto:countdown"))
        except Exception as e:
            log.warning("discord: timer on air: %s", e)
        window = float(self.cfg["countdown"].get("minutes_before", 90))
        start = max(time.time(), when.timestamp() - window * 60)
        text = (f"⏰ Timer set for {ts(when.timestamp())} ({ts(when.timestamp(), 'R')})"
                + (f": **{label}**" if label else "") + ". The radio counts down after every song "
                + (f"from {ts(start)}" if start > time.time() + 60 else "from now")
                + ", and the alarm goes off right on time.")
        return text, self._view([("Cancel this timer", f"timer-cancel:{timer['id']}", "danger")])

    def _timers_text(self, cancel: bool = False) -> tuple[str, object]:
        timers = sorted((x for x in self.planner.state.get("timers", []) if x["at"] > time.time()),
                        key=lambda x: x["at"])
        if not timers:
            return "⏰ No timers set. Set one with `timer 19:00 pizza` or `timer 25m`.", None
        rows = [f"• {ts(x['at'])} ({ts(x['at'], 'R')})" + (f": **{x['name']}**" if x["name"] else "") for x in timers]
        buttons = [(f"Cancel {datetime.fromtimestamp(x['at'], self.cfg.tz).strftime('%H:%M')}"
                    + (f" {x['name'][:30]}" if x["name"] else ""), f"timer-cancel:{x['id']}", "danger")
                   for x in timers[:5]]
        head = "⏰ Which timer should I cancel?" if cancel else "⏰ **Timers**"
        return head + "\n" + "\n".join(rows), self._view(buttons)

    # ---- song requests -----------------------------------------------------------
    async def _request(self, user, title: str, artist: str) -> tuple[str, object]:
        """Find the song; queue it if it's clear which one, else offer a list to pick from."""
        if not self.nav:
            return "🎵 Requests need the music library, which isn't available right now.", None
        limit = int(self._part("requests").get("per_hour", 6))
        recent = [t for t in self.requests.get(user.id, []) if t > time.time() - 3600]
        self.requests[user.id] = recent
        if limit and len(recent) >= limit:
            return f"🎵 That's {limit} requests in the last hour: give the others a chance, and try again a bit later!", None
        try:
            lib = await self.nav.library()
        except Exception as e:
            return f"🎵 I can't reach the music library right now ({e}).", None
        found = await asyncio.to_thread(find_songs, lib, title, artist)
        what = " - ".join(x for x in (title, artist) if x)
        if found["exact"]:
            return await self._queue(user, found["exact"]), None
        if not found["choices"]:
            return f"🎵 Nothing in the library matches **{what}**. Try another spelling, or just the artist.", None
        if found["artist"] and not (artist and title) and norm(found["artist"]) in (norm(title), norm(artist)):
            head = f"🎵 Songs by **{found['artist']}**: pick one."
        else:
            head = f"🎵 I couldn't find exactly **{what}**. Did you mean one of these?"
        return head, self._song_menu(user.id, found["choices"])

    async def _queue(self, user, song: dict) -> str:
        name = self._name(user)
        planned = self.planner.planned_song(song["id"])
        if planned:
            return (f"🎵 **{song['title']}** by {song['artist']} is already coming up, at {ts(planned['start'])} "
                    f"({ts(planned['start'], 'R')}).")
        P = self.planner.writer.phrases()
        w = self.planner.writer
        args = {"name": name, "title": w._title(song), "artist": w._artist(song), "station": self.cfg["station"]["name"]}
        paras = [P.pick("request_intro", **args)]
        seg, item = await self.planner.insert_request(
            song, [w._clean(p) for p in paras], title=f"🎵 Request from {name}",
            sting=self._part("requests").get("sting", ""), voice=self.settings.get("voice") or None)
        self.requests.setdefault(user.id, []).append(time.time())
        return (f"🎵 **{song['title']}** by {song['artist']}: on air at {ts(item['start'])} "
                f"({ts(item['start'], 'R')}), requested by {name}.")

    def _song_menu(self, uid: int, songs: list[dict]):
        import discord
        options = []
        for s in songs[:25]:
            label = s["title"][:100]
            desc = " · ".join(x for x in (s["artist"], s.get("album") or "", str(s.get("year") or "")) if x)[:100]
            options.append(discord.SelectOption(label=label, description=desc or None, value=s["id"]))
        view = discord.ui.View(timeout=None)
        view.add_item(discord.ui.Select(custom_id=f"req-pick:{uid}", placeholder="Choose the song…", options=options))
        return view

    # ---- buttons, lists and forms --------------------------------------------------
    def _view(self, buttons: list[tuple[str, str, str]]):
        if not buttons:
            return None
        import discord
        styles = {"danger": discord.ButtonStyle.danger, "primary": discord.ButtonStyle.primary,
                  "secondary": discord.ButtonStyle.secondary, "success": discord.ButtonStyle.success}
        view = discord.ui.View(timeout=None)
        for label, cid, style in buttons:
            view.add_item(discord.ui.Button(label=label[:80], custom_id=cid, style=styles[style]))
        return view

    def _panel_view(self):
        import discord
        view = discord.ui.View(timeout=None)
        for label, cid, emoji, style in [("Message on air", "panel:msg", "💬", discord.ButtonStyle.primary),
                                         ("Request a song", "panel:req", "🎵", discord.ButtonStyle.success),
                                         ("Set a timer", "panel:timer", "⏰", discord.ButtonStyle.secondary),
                                         ("Timers", "panel:timers", "📋", discord.ButtonStyle.secondary),
                                         ("Quiz scores", "panel:scores", "🏆", discord.ButtonStyle.secondary)]:
            view.add_item(discord.ui.Button(label=label, custom_id=cid, emoji=emoji, style=style))
        return view

    async def _ensure_panel(self, force: bool = False) -> None:
        """The control panel message in the channel (posted once, pinned if the bot may)."""
        if self.channel is None:
            return
        old = self.state.get("panel")
        if old and not force:
            try:
                await self.channel.fetch_message(int(old))
                return
            except Exception:
                pass
        text = (f"📻 **{self.cfg['station']['name']}: control panel**\n"
                "Send a message or a voice note on air, request a song, or set a timer with the radio's countdown "
                "and alarm. You can also just write here: `request …`, `timer 19:00 …`, `help`.")
        m = await self.channel.send(text, view=self._panel_view())
        self.state["panel"] = m.id
        self._save()
        try:
            await m.pin()
        except Exception:
            pass  # no "Manage Messages" permission: it just isn't pinned

    async def _component(self, inter) -> None:
        """Clicks on buttons and lists, wherever they are (they keep working after a restart)."""
        import discord
        if inter.type != discord.InteractionType.component:
            return
        cid = (inter.data or {}).get("custom_id", "")
        if not cid or not self._allowed(inter.user):
            return
        if cid == "panel:msg":
            return await inter.response.send_modal(self._modal("msg"))
        if cid == "panel:req":
            return await inter.response.send_modal(self._modal("req"))
        if cid == "panel:timer":
            return await inter.response.send_modal(self._modal("timer"))
        if cid == "panel:timers":
            text, view = self._timers_text()
            return await inter.response.send_message(text, view=view or discord.utils.MISSING, ephemeral=True)
        if cid == "panel:scores":
            return await inter.response.send_message(self._scoreboard(), ephemeral=True)
        if cid.startswith("timer-cancel:"):
            timer = await self.planner.cancel_timer(cid.split(":", 1)[1])
            text = (f"⏰ Cancelled the timer for {ts(timer['at'])}" + (f" ({timer['name']})" if timer["name"] else "") + "."
                    if timer else "⏰ That timer is already gone.")
            return await inter.response.send_message(text)
        if cid.startswith("req-pick:"):
            if str(inter.user.id) != cid.split(":", 1)[1]:
                return await inter.response.send_message("🎵 This list is for the person who asked. "
                                                         "Make your own request with `request …`!", ephemeral=True)
            sid = ((inter.data or {}).get("values") or [""])[0]
            song = self.planner._songs.get(sid) or next((s for s in await self.nav.library() if s["id"] == sid), None)
            if not song:
                return await inter.response.send_message("🎵 That song isn't in the library anymore.", ephemeral=True)
            await inter.response.defer()
            try:  # the list has done its job
                await inter.edit_original_response(view=None)
            except Exception:
                pass
            await inter.followup.send(await self._queue(inter.user, song))

    def _modal(self, kind: str):
        import discord
        bot = self

        class Form(discord.ui.Modal):
            async def on_submit(self, inter):
                try:
                    await bot._form(kind, inter, {c.custom_id: c.value for c in self.children})
                except Exception:
                    log.exception("discord form")

        if kind == "msg":
            f = Form(title="A message on air")
            f.add_item(discord.ui.TextInput(label="Your message", custom_id="text", style=discord.TextStyle.paragraph,
                                            max_length=int(self.settings.get("max_chars", 800))))
        elif kind == "req":
            f = Form(title="Request a song")
            f.add_item(discord.ui.TextInput(label="Title", custom_id="title", required=False, max_length=150,
                                            placeholder="e.g. Bohemian Rhapsody (or leave empty)"))
            f.add_item(discord.ui.TextInput(label="Artist", custom_id="artist", required=False, max_length=150,
                                            placeholder="e.g. Queen (only the artist = pick from their songs)"))
        else:
            f = Form(title="Set a timer")
            f.add_item(discord.ui.TextInput(label="When", custom_id="when", max_length=40,
                                            placeholder="19:00, 7:30pm, 25m, 1h30, in 10 minutes"))
            f.add_item(discord.ui.TextInput(label="What for (optional)", custom_id="label", required=False,
                                            max_length=80, placeholder="pizza in the oven"))
        return f

    async def _form(self, kind: str, inter, values: dict) -> None:
        if kind == "msg":
            await inter.response.defer(thinking=True)
            start = await self._air(inter.user, values.get("text", ""), [])
            await inter.followup.send(f"📻 Your message goes on air at {ts(start)}." if start else "📻 Nothing to read out.")
        elif kind == "req":
            title, artist = values.get("title", "").strip(), values.get("artist", "").strip()
            if not title and not artist:
                return await inter.response.send_message("🎵 Write a title, an artist, or both.", ephemeral=True)
            await inter.response.defer(thinking=True)
            text, view = await self._request(inter.user, title, artist)
            await inter.followup.send(text, view=view) if view else await inter.followup.send(text)
        else:
            await inter.response.defer(thinking=True)
            text, view = await self._set_timer(f"{values.get('when', '')} {values.get('label', '')}", self._name(inter.user))
            await inter.followup.send(text, view=view) if view else await inter.followup.send(text)

    # ---- slash commands ---------------------------------------------------------------
    def _commands(self, tree, discord, app_commands) -> None:
        bot = self

        async def song_choices(inter, current: str):
            if not bot.nav:
                return []
            lib = await bot.nav.library()
            q = norm(current)
            if not q:
                return []
            hits = [s for s in lib if q in norm(s["title"]) or q in norm(s["artist"])]
            if len(hits) < 10:
                hits += sorted((s for s in lib if s not in hits), key=lambda s: -similar(current, s["title"]))[:10]
            return [app_commands.Choice(name=f"{s['title']} — {s['artist']}"[:100], value=f"id:{s['id']}") for s in hits[:25]]

        @tree.command(name="request", description="Request a song: it plays after the song or block on air")
        @app_commands.describe(song="Title (pick from the suggestions), or title - artist", artist="Optional: the artist")
        @app_commands.autocomplete(song=song_choices)
        async def request(inter, song: str, artist: str = ""):
            if not bot._allowed(inter.user):
                return await inter.response.send_message("Not allowed here.", ephemeral=True)
            await inter.response.defer(thinking=True)
            if song.startswith("id:"):
                pick = next((s for s in await bot.nav.library() if s["id"] == song[3:]), None)
                text = await bot._queue(inter.user, pick) if pick else "🎵 That song isn't in the library anymore."
                return await inter.followup.send(text)
            text, view = await bot._request(inter.user, song, artist)
            await inter.followup.send(text, view=view) if view else await inter.followup.send(text)

        @tree.command(name="timer", description="A countdown on air and an alarm at that time")
        @app_commands.describe(when="19:00, 7:30pm, 25m, 1h30, in 10 minutes", label="What it's for")
        async def timer(inter, when: str, label: str = ""):
            if not bot._allowed(inter.user):
                return await inter.response.send_message("Not allowed here.", ephemeral=True)
            await inter.response.defer(thinking=True)
            text, view = await bot._set_timer(f"{when} {label}", bot._name(inter.user))
            await inter.followup.send(text, view=view) if view else await inter.followup.send(text)

        @tree.command(name="timers", description="The timers that are set, with buttons to cancel them")
        async def timers(inter):
            text, view = bot._timers_text()
            await inter.response.send_message(text, view=view or discord.utils.MISSING)

        @tree.command(name="score", description="This month's quiz scoreboard")
        async def score(inter):
            await inter.response.send_message(bot._scoreboard())

        @tree.command(name="onair", description="Send a message on air")
        async def onair(inter, message: str):
            if not bot._allowed(inter.user):
                return await inter.response.send_message("Not allowed here.", ephemeral=True)
            await inter.response.defer(thinking=True)
            start = await bot._air(inter.user, message, [])
            await inter.followup.send(f"📻 On air at {ts(start)}: “{message[:300]}”" if start else "📻 Nothing to read out.")


def _and(names: list[str]) -> str:
    names = [n for n in names if n]
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]
