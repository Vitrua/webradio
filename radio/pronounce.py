"""Song titles and artist names pronounced in their own language.

Your Navidrome playlists named after a language ("Italiano", "Japanese", "日本語", "Español"...) say
which songs are in which language; an artist's language is the one most of their songs are in. In the
script, a title or name in another language is wrapped like ⟦it|Felicità⟧, and the voice engine turns
each piece into speech sounds with that language's rules (Japanese by way of romaji, read the Finnish
way, which is close to how Japanese sounds) and speaks the whole sentence in one go.
"""
from __future__ import annotations

import logging
import re
import time
from collections import Counter

log = logging.getLogger("radio.pronounce")

# language code -> the espeak voice used to turn its text into speech sounds
ESPEAK = {"it": "it", "es": "es", "fr": "fr-fr", "pt": "pt-br", "de": "de", "nl": "nl", "sv": "sv", "pl": "pl",
          "ru": "ru", "tr": "tr", "el": "el", "hi": "hi", "zh": "cmn", "vi": "vi", "ko": "ko", "ja": "fi",
          "id": "id", "ro": "ro", "ca": "ca", "fi": "fi", "en": "en-us"}

# words in a playlist name that tell its language (English, Italian and the language's own name)
NAMES = {
    "it": ["italian", "italiano", "italiane", "italiana", "italia"],
    "ja": ["japanese", "giapponese", "giappone", "japan", "日本語", "日本", "jpop", "j-pop"],
    "es": ["spanish", "spagnolo", "spagnola", "español", "espanol", "latino", "latina"],
    "fr": ["french", "francese", "français", "francais"],
    "pt": ["portuguese", "portoghese", "português", "portugues", "brasil", "brazil", "brasiliana"],
    "de": ["german", "tedesco", "tedesca", "deutsch"],
    "zh": ["chinese", "cinese", "mandarin", "中文", "華語", "华语", "c-pop", "cpop"],
    "vi": ["vietnamese", "vietnamita", "tiếng việt", "tieng viet", "vpop", "v-pop", "vietnam"],
    "ko": ["korean", "coreano", "coreana", "한국어", "kpop", "k-pop", "korea"],
    "ru": ["russian", "russo", "russa", "русский"],
    "nl": ["dutch", "olandese", "nederlands"],
    "sv": ["swedish", "svedese", "svenska"],
    "pl": ["polish", "polacco", "polski"],
    "tr": ["turkish", "turco", "türkçe"],
    "el": ["greek", "greco", "ελληνικά"],
    "hi": ["hindi", "bollywood"],
    "en": ["english", "inglese", "inglesi"],
}

AND = {"it": "e", "es": "y", "fr": "et", "pt": "e", "de": "und", "nl": "en", "sv": "och", "pl": "i", "ru": "и",
       "tr": "ve", "el": "και", "ja": "ando", "vi": "và", "ko": "and", "zh": "and", "id": "dan", "ro": "și", "ca": "i"}

MARK = re.compile(r"⟦([a-z]{2})\|([^⟧]*)⟧")


def mark(text: str, lang: str | None) -> str:
    """Wrap a title or name in its language (nothing to do for English or unknown)."""
    if not text or not lang or lang == "en" or lang not in ESPEAK:
        return text
    return f"⟦{lang}|{text}⟧"


def unmark(text: str) -> str:
    return MARK.sub(lambda m: m.group(2), text)


def has_marks(text: str) -> bool:
    return "⟦" in text


def language_of(playlist: str, overrides: dict) -> str | None:
    """'Italiano' -> 'it', '日本語 🎌' -> 'ja'; overrides (playlist name -> code) win."""
    for name, code in (overrides or {}).items():
        if name.strip().lower() == playlist.strip().lower():
            return code
    low = playlist.lower()
    for code, words in NAMES.items():
        if any(re.search(r"(^|[^a-zà-ÿ])" + re.escape(w) + r"($|[^a-zà-ÿ])", low) for w in words):
            return code
    return None


_kakasi = None


def _romaji(text: str) -> str:
    """Japanese (kanji, kana or romaji) as romaji spelled the Finnish way, which reads like Japanese."""
    global _kakasi
    if re.search(r"[぀-ヿ㐀-鿿]", text):
        try:
            if _kakasi is None:
                import pykakasi
                _kakasi = pykakasi.kakasi()
            text = " ".join(x["hepburn"] for x in _kakasi.convert(text)).strip()
        except Exception as e:  # converter missing: leave it to the voice as it is
            log.info("romaji: %s", e)
    r = text.lower()
    for a, b in (("shi", "ši"), ("sha", "ša"), ("sho", "šo"), ("shu", "šu"), ("chi", "tši"), ("cha", "tša"),
                 ("cho", "tšo"), ("chu", "tšu"), ("ji", "dži"), ("ja", "dža"), ("jo", "džo"), ("ju", "džu"),
                 ("y", "j"), ("w", "u"), ("ou", "oo")):
        r = r.replace(a, b)
    return r


def phonemes(tokenizer, text: str, base_lang: str) -> str:
    """The speech sounds of a sentence whose marked parts are in other languages."""
    out = []
    pos = 0
    for m in MARK.finditer(text):
        if m.start() > pos:
            out.append(tokenizer.phonemize(text[pos:m.start()], base_lang))
        lang, part = m.group(1), m.group(2)
        part = re.sub(r"\s*&\s*", f" {AND.get(lang, 'and')} ", part)
        part = re.sub(r"\b(feat|ft)\.?\s", "featuring ", part, flags=re.I)
        if lang == "ja":
            part = _romaji(part)
        try:
            ph = tokenizer.phonemize(part, ESPEAK.get(lang, base_lang))
        except Exception:
            ph = tokenizer.phonemize(part, base_lang)
        out.append(ph)
        pos = m.end()
    if pos < len(text):
        out.append(tokenizer.phonemize(text[pos:], base_lang))
    ph = " ".join(p for p in out if p)
    ph = re.sub(r"\([a-z-]+\)", "", ph)          # espeak's "(en)" language-switch flags
    ph = re.sub(r"\s+([,.!?;:])", r"\1", ph)
    return re.sub(r"\s{2,}", " ", ph).strip()


class Pronunciation:
    """Which language each song and artist is in, from the language playlists (refreshed every 6 hours)."""

    def __init__(self, cfg, nav):
        self.cfg = cfg
        self.nav = nav
        self.songs: dict[str, str] = {}
        self.artists: dict[str, str] = {}
        self.playlists: dict[str, str] = {}
        self._at = 0.0

    @property
    def settings(self) -> dict:
        return self.cfg.data.get("pronunciation") or {}

    async def refresh(self, force: bool = False) -> None:
        if not self.settings.get("enabled", True) or self.nav is None:
            return
        if not force and time.time() - self._at < 6 * 3600:
            return
        self._at = time.time()
        try:
            names = await self.nav.playlist_names()
        except Exception as e:
            log.info("pronunciation: can't list playlists: %s", e)
            return
        songs, per_artist = {}, {}
        found = {}
        for name in names:
            lang = language_of(name, self.settings.get("playlists") or {})
            if not lang:
                continue
            try:
                entries = await self.nav.playlist(name)
            except Exception as e:
                log.info("pronunciation: playlist %s: %s", name, e)
                continue
            found[name] = lang
            for s in entries:
                sid = s.get("id")
                if sid:
                    songs[sid] = lang
                artist = (s.get("artist") or "").strip().lower()
                if artist:
                    per_artist.setdefault(artist, Counter())[lang] += 1
        self.songs, self.playlists = songs, found
        self.artists = {a: c.most_common(1)[0][0] for a, c in per_artist.items()
                        if c.most_common(1)[0][1] >= 0.6 * sum(c.values())}
        if found:
            log.info("pronunciation: %s", ", ".join(f"{n} = {l}" for n, l in found.items()))

    def song_lang(self, song: dict) -> str | None:
        return self.songs.get(song.get("id")) or self.artist_lang(song.get("artist") or "")

    def artist_lang(self, artist: str) -> str | None:
        return self.artists.get(artist.strip().lower())

    def title(self, song: dict, text: str) -> str:
        return mark(text, self.song_lang(song))

    def artist(self, song: dict) -> str:
        return mark(song.get("artist") or "", self.artist_lang(song.get("artist") or "") or self.song_lang(song))
