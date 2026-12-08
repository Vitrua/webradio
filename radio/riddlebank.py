"""A big bank of riddles for the riddle corner, built on the server from free riddle collections,
cleaned up and de-duplicated, plus a permanent record of every riddle already asked, so none is ever
asked twice (until the whole bank has been used: with ~3 riddles a day that's years).

Sources (downloaded once, refreshed monthly; the radio uses them for your own, non-commercial listening):
- RiddleSense (USC INK lab): ~4,500 riddles with short answers. Its terms allow non-commercial use only.
- "riddler" on Hugging Face (Apache-2.0): ~4,200 riddles; the short answer is read out of each
  explanation, and the many near-copies are dropped.
"""
from __future__ import annotations

import hashlib
import json
import logging
import random
import re
import time
from pathlib import Path

import aiohttp

from .discordtools import norm

log = logging.getLogger("radio.riddles")

RIDDLESENSE = ["https://inklab.usc.edu/RiddleSense/riddlesense_dataset/rs_train.jsonl",
               "https://inklab.usc.edu/RiddleSense/riddlesense_dataset/rs_dev.jsonl"]
RIDDLER = "https://datasets-server.huggingface.co/rows?dataset=unaidedelf87777/riddler&config=default&split=train"
REFRESH_DAYS = 30
UA = {"User-Agent": "VitruaRadio/1.0 (personal radio; riddle corner)"}

# riddles that don't belong on a friendly radio
BLOCK = re.compile(r"\b(sex\w*|naked|nude|rape\w*|kill\w*|murder\w*|suicide|dead baby|nazi\w*|hitler|gay|lesbian|"
                   r"fat (?:wom|girl|lady|man)|blonde|retard\w*|penis|vagina|boob\w*|breast\w*|butt|ass|bitch|"
                   r"damn|hell|drunk|beer|drugs?|weed|cocaine|gun|bomb|terror\w*|religio\w*|jesus|god|church|"
                   r"jew\w*|muslim|black people|chinese|mexican|indian|republican|democrat|obama|trump|bush|clinton|"
                   r"politic\w*|president)\b", re.I)


def _id(q: str) -> str:
    return hashlib.sha1(q.encode()).hexdigest()[:10]


def tidy_question(q: str) -> str:
    """'what do you call a 100 - year - old ant ?' -> 'What do you call a 100-year-old ant?'"""
    t = re.sub(r"\s+", " ", q or "").strip()
    t = re.sub(r"\s+([?.!,;:])", r"\1", t)
    t = re.sub(r"\s*-\s*", "-", t) if re.search(r"\w - \w", t) else t
    t = re.sub(r"\s+'\s*(s|re|ve|ll|d|m|t)\b", r"'\1", t)
    t = re.sub(r"\s+n't\b", "n't", t)
    t = re.sub(r'"\s+([^"]*?)\s+"', r'"\1"', t)
    t = re.sub(r"([?.!])\1+", r"\1", t)
    t = re.sub(r"\bi\b", "I", t)
    t = re.sub(r"(^|[.!?]\s+)([a-z])", lambda m: m.group(1) + m.group(2).upper(), t)
    if re.search(r"\b(what|who) am I$", t):
        t += "?"
    return t


def tidy_answer(a: str) -> str:
    t = re.sub(r"\s+", " ", a or "").strip().strip("\"'“”‘’ .!")
    t = re.sub(r"\s+'\s*s\b", "'s", t)
    t = re.sub(r"\bi\b", "I", t)
    return t


def good(q: str, a: str) -> bool:
    if not (15 <= len(q) <= 230) or not (1 <= len(a) <= 40) or len(a.split()) > 5:
        return False
    low = q.lower()
    if not (q.endswith("?") or re.search(r"\b(what|who) (am|are) (i|we)\b|\bwhat is it\b", low)):
        return False
    if BLOCK.search(q) or BLOCK.search(a):
        return False
    if re.search(r"[<>\[\]{}|_#@*]|https?:|\d{4,}", q):
        return False
    if len(re.findall(r"[a-z]", low)) < 10:
        return False
    return True


ANSWER_PATTERNS = [
    r"\b(?:the |our )?(?:answer|solution)(?: to (?:this|the|your) riddle)?(?: you(?:'re| are) looking for)? "
    r"(?:is|would be|must be|could be|appears to be|seems to be)(?: likely| probably| simply| indeed| therefore)?:?\s*"
    r"[\"“]?((?:an? |the )?[\"“]?[^\".”\n,;:(]{1,40})",
    r"\banalyze the answer:\s*[\"“]?((?:an? |the )?[\"“]?[^\".”\n,;:(]{1,40})",
    r"\bthe riddle (?:is describing|describes|refers to|is referring to)\s*[\"“]?((?:an? |the )?[\"“]?[^\".”\n,;:(]{1,40})",
]


def answer_from_explanation(text: str) -> str:
    """'...Therefore, the answer to the riddle is a "hole." This clever...' -> 'a hole'."""
    for p in ANSWER_PATTERNS:
        m = re.search(p, text or "", re.I)
        if m:
            a = tidy_answer(re.sub(r"[\"“”]", "", m.group(1)))
            a = re.sub(r"\s+(?:because|since|as|which|that|in|when|if|and so|so)\b.*$", "", a, flags=re.I).strip()
            if a and len(a.split()) <= 5 and not re.match(r"(not|that|this|it|to|a riddle|the riddle)\b", a, re.I):
                return a
    return ""


def _key_words(q: str) -> frozenset:
    stop = {"what", "am", "i", "is", "it", "the", "a", "an", "and", "but", "you", "can", "have", "has", "of", "to",
            "in", "me", "my", "are", "do", "does", "be", "that", "with", "when", "on", "for", "not", "no", "never"}
    return frozenset(w for w in norm(q).split() if w not in stop and len(w) > 1)


def dedupe(riddles: list[dict], existing: list[dict] = ()) -> list[dict]:
    """Drop near-copies: same answer and mostly the same words (or the very same question)."""
    out, by_answer, seen_q = [], {}, set()
    for r in list(existing) + riddles:
        q, a = norm(r["q"]), re.sub(r"^(an?|the) ", "", norm(r["a"]))
        if q in seen_q:
            continue
        kw = _key_words(r["q"])
        dup = False
        for other in by_answer.get(a, []):
            if kw and other and len(kw & other) / len(kw | other) >= 0.45:
                dup = True
                break
        if dup:
            continue
        seen_q.add(q)
        by_answer.setdefault(a, []).append(kw)
        out.append(r)
    return out[len(existing):] if existing else out


async def _riddlesense(s: aiohttp.ClientSession) -> list[dict]:
    out = []
    for url in RIDDLESENSE:
        async with s.get(url) as r:
            r.raise_for_status()
            text = await r.text()
        for line in text.splitlines():
            try:
                x = json.loads(line)
                key = x.get("answerKey")
                choices = {c["label"]: c["text"] for c in x["question"]["choices"]}
                q, a = tidy_question(x["question"]["stem"]), tidy_answer(choices.get(key, ""))
            except Exception:
                continue
            if key and good(q, a):
                others = [tidy_answer(v) for k, v in choices.items() if k != key]
                out.append({"q": q, "a": a, "alt": [], "why": "", "src": "riddlesense", "choices": others})
    return out


async def _riddler(s: aiohttp.ClientSession) -> list[dict]:
    out, offset = [], 0
    while offset < 20000:
        async with s.get(f"{RIDDLER}&offset={offset}&length=100") as r:
            if r.status == 429:  # rate limited: wait a little
                await _sleep(20)
                continue
            r.raise_for_status()
            d = await r.json(content_type=None)
        rows = d.get("rows") or []
        for row in rows:
            x = row.get("row") or {}
            q = tidy_question(x.get("riddle", ""))
            a = answer_from_explanation(x.get("answer", ""))
            if a and good(q, a):
                out.append({"q": q, "a": a, "alt": [], "why": "", "src": "riddler"})
        offset += len(rows)
        if len(rows) < 100:
            break
        await _sleep(0.5)
    return out


async def _sleep(s: float) -> None:
    import asyncio
    await asyncio.sleep(s)


class RiddleBank:
    def __init__(self, data_dir: str | Path):
        self.folder = Path(data_dir) / "riddles"
        self.bank_file = self.folder / "bank.json"
        self.asked_file = self.folder / "asked.json"
        self._bank: list[dict] | None = None
        self._asked: dict[str, float] | None = None
        self.building = False

    # ---- the bank ----------------------------------------------------------
    def bank(self) -> list[dict]:
        if self._bank is None:
            try:
                self._bank = json.loads(self.bank_file.read_text())["riddles"]
            except Exception:
                self._bank = []
        return self._bank

    def age_days(self) -> float:
        try:
            return (time.time() - json.loads(self.bank_file.read_text())["built"]) / 86400
        except Exception:
            return 1e9

    async def refresh(self, builtin: list[dict], force: bool = False) -> str:
        """Download and rebuild the bank if it's missing or a month old. Returns a short report."""
        if self.building or (not force and self.bank() and self.age_days() < REFRESH_DAYS):
            return ""
        self.building = True
        report = []
        try:
            got = []
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120), headers=UA) as s:
                for name, fn in (("RiddleSense", _riddlesense), ("riddler", _riddler)):
                    try:
                        part = await fn(s)
                        got += part
                        report.append(f"{name} {len(part)}")
                    except Exception as e:
                        report.append(f"{name} failed ({e})")
                        log.warning("riddles from %s: %s", name, e)
            if not got:
                return "; ".join(report)
            riddles = dedupe(got, existing=builtin)
            for r in riddles:
                r["id"] = _id(r["q"])
            # keep the ids already asked even if a source disappeared, so the record stays right
            old = {r["id"]: r for r in self.bank()}
            ids = {r["id"] for r in riddles}
            riddles += [r for i, r in old.items() if i not in ids and i in self.asked()]
            self.folder.mkdir(parents=True, exist_ok=True)
            tmp = self.bank_file.with_suffix(".tmp")
            tmp.write_text(json.dumps({"built": time.time(), "riddles": riddles}, ensure_ascii=False))
            tmp.replace(self.bank_file)
            self._bank = riddles
            report.append(f"{len(riddles)} after removing copies")
            log.info("riddle bank: %s", "; ".join(report))
            return "; ".join(report)
        finally:
            self.building = False

    # ---- what's been asked ---------------------------------------------------
    def asked(self) -> dict[str, float]:
        if self._asked is None:
            try:
                self._asked = json.loads(self.asked_file.read_text())
            except Exception:
                self._asked = {}
        return self._asked

    def mark(self, rid: str) -> None:
        self.asked()[rid] = time.time()
        self.folder.mkdir(parents=True, exist_ok=True)
        tmp = self.asked_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._asked))
        tmp.replace(self.asked_file)

    def unmark(self, rid: str) -> None:
        if self.asked().pop(rid, None) is not None:
            self.asked_file.write_text(json.dumps(self._asked))

    def pick(self, riddles: list[dict], builtin_share: float = 0.3) -> dict:
        """A riddle never asked before: some of the hand-written ones, mostly the bank. When every
        riddle has been asked, the one asked longest ago."""
        asked = self.asked()
        fresh = [r for r in riddles if r["id"] not in asked]
        if not fresh:
            return min(riddles, key=lambda r: asked.get(r["id"], 0))
        mine = [r for r in fresh if r.get("src", "builtin") in ("builtin", "yours")]
        other = [r for r in fresh if r.get("src", "builtin") not in ("builtin", "yours")]
        pool = mine if mine and (not other or random.random() < builtin_share) else other
        return random.choice(pool)

    def left(self, riddles: list[dict]) -> int:
        asked = self.asked()
        return sum(1 for r in riddles if r["id"] not in asked)
