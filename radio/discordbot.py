"""Listener messages from Discord.

A bot watches one channel of your server. A text message is read on air, a voice message (or any
audio file) is played, each with a short introduction, right after the song or segment that is
playing. The bot reacts 📻 when it has the message and ✅ when it goes on air.

Setup: create a bot in the Discord developer portal, turn on its Message Content intent, invite it
to your server, put its token in DISCORD_BOT_TOKEN and the channel's ID in discord.channel_id.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from pathlib import Path

from . import speech

log = logging.getLogger("radio.discord")

AUDIO_EXT = (".ogg", ".oga", ".opus", ".mp3", ".m4a", ".wav", ".flac", ".aac", ".webm")
ITALIAN = {"il", "lo", "la", "gli", "le", "un", "una", "che", "di", "da", "per", "con", "non", "sono", "è", "ciao",
           "grazie", "questa", "questo", "della", "delle", "nel", "nella", "anche", "come", "perché", "molto", "ma",
           "ho", "hai", "abbiamo", "oggi", "domani", "sei", "siamo", "buongiorno", "buonasera", "canzone", "radio"}
ENGLISH = {"the", "a", "an", "and", "is", "are", "you", "i", "it", "of", "to", "in", "this", "that", "for", "with",
           "hello", "hi", "thanks", "song", "please", "my", "we", "your", "today", "tomorrow"}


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


class DiscordInbox:
    def __init__(self, cfg, planner):
        self.cfg = cfg
        self.planner = planner
        self.folder = Path(planner.data) / "discord"
        self.client = None

    @property
    def settings(self) -> dict:
        return self.cfg.data.get("discord") or {}

    async def run(self) -> None:
        token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
        s = self.settings
        if not s.get("enabled") or not token:
            return
        if not int(s.get("channel_id") or 0):
            log.warning("discord: set discord.channel_id in radio.yaml")
            return
        import discord  # only needed when the bot is used

        intents = discord.Intents.default()
        intents.message_content = True
        client = discord.Client(intents=intents)
        self.client = client

        @client.event
        async def on_ready():
            ch = client.get_channel(int(self.settings.get("channel_id") or 0))
            log.info("discord: connected as %s, listening to #%s", client.user, getattr(ch, "name", "?"))

        @client.event
        async def on_message(msg):
            try:
                await self._handle(msg)
            except Exception:
                log.exception("discord message")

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

    async def _handle(self, msg) -> None:
        s = self.settings
        if msg.author.bot or msg.channel.id != int(s.get("channel_id") or 0):
            return
        allowed = [int(x) for x in s.get("allowed_users") or []]
        if allowed and msg.author.id not in allowed:
            return
        name = getattr(msg.author, "display_name", None) or msg.author.name
        audio = [a for a in msg.attachments
                 if (a.content_type or "").startswith("audio") or a.filename.lower().endswith(AUDIO_EXT)]
        text = tidy(msg.clean_content or "", int(s.get("max_chars", 800)))
        if not text and not audio:
            return
        await msg.add_reaction("📻")
        P = self.planner.writer.phrases()
        args = {"name": name, "station": self.cfg["station"]["name"]}
        paragraphs = [P.pick("discord_intro_voice" if audio else "discord_intro", **args)]
        if audio:
            self.folder.mkdir(parents=True, exist_ok=True)
            a = audio[0]
            if a.size > 25 * 1024 * 1024:
                await msg.add_reaction("⚠️")
                return
            path = self.folder / f"{msg.id}{Path(a.filename).suffix.lower() or '.ogg'}"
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
        asyncio.create_task(self._mark_on_air(msg, seg["start"]))
        self._prune()

    def _voiced(self, P, text: str, args: dict, lead_key: str | None) -> str:
        """The message itself; in Italian with the Italian voice."""
        if looks_italian(text):
            voice = self.settings.get("italian_voice", "if_sara")
            return speech.with_voice(text, voice)
        if lead_key:
            return P.pick(lead_key, text=text.rstrip("."), **args)
        return text

    async def _mark_on_air(self, msg, start: float) -> None:
        await asyncio.sleep(max(0.0, start - time.time()))
        try:
            await msg.add_reaction("✅")
        except Exception:
            pass

    def _prune(self) -> None:
        """Keep voice messages for a week."""
        old = time.time() - 7 * 86400
        for f in self.folder.glob("*"):
            try:
                if f.stat().st_mtime < old:
                    f.unlink()
            except OSError:
                pass
