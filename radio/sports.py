"""Live football: follows chosen teams through ESPN's public scoreboard data and breaks into the
stream with short flashes (kick-off, goals, red cards, half-time, full time).

Light on resources: one small request per league every ~30 min to find today's matches, and only
while one of your teams is playing, one request per 30 s to that match's league.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import aiohttp

from . import speech

log = logging.getLogger("radio.sports")

ESPN = "https://site.api.espn.com/apis/site/v2/sports/soccer/{league}/scoreboard"

CLUB_LEAGUES = ["ita.1", "ita.coppa_italia", "ita.super_cup", "uefa.champions", "uefa.europa",
                "uefa.europa.conf", "club.friendly"]
EUROPE_NATIONS = ["fifa.friendly", "fifa.world", "fifa.worldq.uefa", "uefa.nations", "uefa.euro", "uefa.euroq"]
ASIA_NATIONS = ["fifa.friendly", "fifa.world", "fifa.worldq.afc", "aff.championship", "afc.asian.cup", "afc.cupq"]

ALL_EVENTS = ["kickoff", "goal", "red_card", "penalty_miss", "halftime", "second_half", "full_time"]


def _minute(display: str) -> str:
    """"44'" -> "in the forty-fourth minute", "90'+3'" -> "in stoppage time"."""
    d = (display or "").replace("'", "").strip()
    if "+" in d:
        return "in stoppage time"
    try:
        return f"in the {speech.ordinal(int(d))} minute"
    except ValueError:
        return ""


def _score(n) -> str:
    n = int(n or 0)
    return "nil" if n == 0 else speech.num(n)


class Sports:
    def __init__(self, cfg, planner, is_listening):
        self.cfg = cfg
        self.planner = planner
        self.is_listening = is_listening
        self.matches: dict[str, dict] = {}  # event id -> match info (today/tomorrow)
        self._session: aiohttp.ClientSession | None = None
        self._last_discovery = 0.0
        self._bad_leagues: set[str] = set()

    @property
    def scfg(self) -> dict:
        return self.cfg.data.get("sports") or {}

    @property
    def state(self) -> dict:
        return self.planner.state.setdefault("matches", {})

    def _s(self) -> aiohttp.ClientSession:
        if self._session is None:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20),
                                                  headers={"User-Agent": "webradio/1.0"})
        return self._session

    # ---- data ----------------------------------------------------------
    async def _scoreboard(self, league: str, dates: str | None = None) -> dict:
        params = {"dates": dates} if dates else {}
        async with self._s().get(ESPN.format(league=league), params=params) as r:
            if 400 <= r.status < 500:
                raise ValueError(f"HTTP {r.status}")
            r.raise_for_status()
            return await r.json(content_type=None)

    def _teams(self) -> list[dict]:
        out = []
        for t in self.scfg.get("teams") or []:
            t = dict(t)
            t.setdefault("say", t["name"])
            t["_match"] = {x.lower() for x in (t.get("match") or [t["name"]])}
            out.append(t)
        return out

    def _watched(self, comp: dict, teams: list[dict]) -> list[tuple[dict, dict]]:
        """(competitor, team config) pairs for the teams we follow in this match."""
        hits = []
        for c in comp.get("competitors", []):
            team = c.get("team", {})
            names = {str(team.get(k, "")).lower() for k in ("displayName", "name", "shortDisplayName")}
            for t in teams:
                if t["_match"] & names or str(team.get("id")) in {str(i) for i in t.get("ids", [])}:
                    hits.append((c, t))
        return hits

    def _parse(self, ev: dict, league: str, league_name: str, teams: list[dict]) -> dict | None:
        comp = (ev.get("competitions") or [{}])[0]
        watched = self._watched(comp, teams)
        if not watched:
            return None
        sides = {}
        for c in comp.get("competitors", []):
            team = c.get("team", {})
            mine = next((t for cc, t in watched if cc is c), None)
            sides[c.get("homeAway", "home")] = {
                "id": str(team.get("id")),
                "name": mine["say"] if mine else team.get("displayName", "the opponents"),
                "score": c.get("score", "0"),
                "shootout": c.get("shootoutScore"),
                "watched": mine is not None,
            }
        st = ev.get("status", {})
        return {
            "id": str(ev["id"]), "league": league, "competition": league_name,
            "start": datetime.fromisoformat(ev["date"].replace("Z", "+00:00")).timestamp(),
            "home": sides.get("home"), "away": sides.get("away"),
            "state": st.get("type", {}).get("state", "pre"),
            "status": st.get("type", {}).get("name", ""),
            "detail": st.get("type", {}).get("detail", ""),
            "period": st.get("period", 0),
            "clock": st.get("clock", 0),
            "details": comp.get("details") or [],
        }

    async def discover(self) -> None:
        """Find today's and tomorrow's matches of the followed teams (ESPN takes one date per request)."""
        teams = self._teams()
        today = datetime.now(self.cfg.tz).date()
        days = [today, today + timedelta(days=1)]
        leagues = sorted({lg for t in teams for lg in (t.get("leagues") or [])} - self._bad_leagues)
        # keep matches still being followed (e.g. one that started before midnight)
        found: dict[str, dict] = {k: m for k, m in self.matches.items()
                                  if m["state"] == "in" or self.state.get(k, {}).get("state") == "in"}
        for league in leagues:
            for day in days:
                try:
                    data = await self._scoreboard(league, f"{day:%Y%m%d}")
                except ValueError as e:  # HTTP 4xx: this league code doesn't exist at ESPN
                    log.warning("league %s unavailable (%s); skipping it", league, e)
                    self._bad_leagues.add(league)
                    break
                except Exception as e:  # network hiccup: try again at the next discovery
                    log.warning("league %s: %s", league, e)
                    break
                name = ((data.get("leagues") or [{}])[0]).get("name", "")
                for ev in data.get("events", []):
                    m = self._parse(ev, league, name, teams)
                    if m and m["id"] not in found and time.time() - 6 * 3600 < m["start"] < time.time() + 48 * 3600:
                        found[m["id"]] = m
        self.matches = found
        self._last_discovery = time.time()
        if found:
            log.info("matches followed: %s", "; ".join(
                f"{m['home']['name']} v {m['away']['name']} {datetime.fromtimestamp(m['start'], self.cfg.tz):%a %H:%M}"
                for m in found.values()))

    @staticmethod
    def _match_dates(m: dict) -> set[str]:
        """The date(s) ESPN may file a match under (UTC and US Eastern can differ around midnight)."""
        start = datetime.fromtimestamp(m["start"], ZoneInfo("UTC"))
        return {f"{start:%Y%m%d}", f"{start.astimezone(ZoneInfo('America/New_York')):%Y%m%d}"}

    # ---- main loop -----------------------------------------------------
    async def run(self) -> None:
        while True:
            delay = 600
            try:
                if self.scfg.get("enabled", True) and self.scfg.get("teams"):
                    delay = await self.tick()
            except Exception:
                log.exception("sports loop error")
            await asyncio.sleep(delay)

    async def tick(self) -> float:
        now = time.time()
        if now - self._last_discovery > float(self.scfg.get("discovery_minutes", 30)) * 60:
            await self.discover()
        live = [m for m in self.matches.values()
                if m["start"] - 600 <= now and (m["state"] != "post" or self.state.get(m["id"], {}).get("state") == "in")]
        if not live:
            soon = [m["start"] - 600 for m in self.matches.values() if m["state"] == "pre" and m["start"] > now]
            nxt = min(soon) if soon else now + 1800
            return max(30.0, min(nxt - now, 1800.0))
        teams = self._teams()
        for league, date in {(m["league"], d) for m in live for d in self._match_dates(m)}:
            try:
                data = await self._scoreboard(league, date)
            except Exception as e:
                log.warning("live update for %s failed: %s", league, e)
                continue
            name = ((data.get("leagues") or [{}])[0]).get("name", "")
            for ev in data.get("events", []):
                m = self._parse(ev, league, name, teams)
                if m and m["id"] in self.matches:
                    self.matches[m["id"]] = m
                    await self._update(m)
        return float(self.scfg.get("poll_seconds", 30))

    # ---- turning changes into flashes ----------------------------------
    async def _update(self, m: dict) -> None:
        prev = self.state.get(m["id"])
        lines: list[str] = []
        first_look = prev is None
        if first_look:
            prev = {"state": "pre", "status": "", "seen": []}
        seen = set(prev["seen"])
        P = self.planner.writer.phrases()
        ctx = self._ctx(m)
        enabled = set(self.scfg.get("events") or ["kickoff", "goal", "red_card", "halftime", "full_time"])

        # kick-off (if we only notice it late, say it only within the first 10 minutes)
        if prev["state"] == "pre" and m["state"] == "in" and (not first_look or (m["period"] == 1 and m["clock"] < 600)):
            if "kickoff" in enabled:
                lines.append(P.pick("sport_kickoff", **ctx))
        # goals, cards
        shootout = "SHOOTOUT" in m["status"] or m["period"] >= 5
        goals = 0
        for d in m["details"]:
            key = "|".join(str(x) for x in (d.get("type", {}).get("id"), d.get("clock", {}).get("displayValue"),
                                            d.get("team", {}).get("id"), _athlete(d)))
            if key in seen:
                continue
            seen.add(key)
            if first_look or shootout or d.get("shootout"):
                continue
            line = self._detail_line(P, m, d, ctx, enabled)
            if line:
                lines.append(line)
                goals += bool(d.get("scoringPlay"))
        full_time = not first_look and prev["state"] == "in" and m["state"] == "post" and "full_time" in enabled
        if goals and not full_time:  # the score once, after all the goals of this update
            lines.append(P.pick("sport_score_now", **ctx))
        # half-time / second half / full time
        if not first_look:
            if "HALFTIME" in m["status"] and "HALFTIME" not in prev["status"] and "halftime" in enabled:
                lines.append(P.pick("sport_halftime", **ctx))
            if "HALFTIME" in prev["status"] and m["state"] == "in" and "HALFTIME" not in m["status"] \
                    and "second_half" in enabled:
                lines.append(P.pick("sport_second_half", **ctx))
            if prev["state"] == "in" and m["state"] == "post" and "full_time" in enabled:
                lines.append(self._full_time(P, m, ctx))
        self.state[m["id"]] = {"state": m["state"], "status": m["status"], "seen": sorted(seen), "ts": time.time()}
        for k in [k for k, v in self.state.items() if time.time() - v.get("ts", 0) > 3 * 86400]:
            del self.state[k]

        if not lines:
            return
        if not self.is_listening() and self.scfg.get("when_idle", "skip") == "skip":
            log.info("flash not aired (nobody listening): %s", " ".join(lines))
            return
        paragraphs = [P.pick("sport_flash_intro", **ctx)] + lines
        paragraphs = [speech.clean(p) for p in paragraphs if p]
        await self.planner.insert_flash(paragraphs, voice=self.scfg.get("voice"),
                                        sting=self.scfg.get("sting", "auto:sports"),
                                        title=f"⚽ {ctx['home']} v {ctx['away']}")

    def _ctx(self, m: dict) -> dict:
        h, a = m["home"], m["away"]
        return {"home": h["name"], "away": a["name"], "hs": _score(h["score"]), "as": _score(a["score"]),
                "competition": m["competition"] or "the match",
                "score": f"{h['name']} {_score(h['score'])}, {a['name']} {_score(a['score'])}",
                "station": self.cfg["station"]["name"]}

    def _side(self, m: dict, team_id) -> tuple[dict, dict]:
        h, a = m["home"], m["away"]
        return (h, a) if str(team_id) == h["id"] else (a, h)

    def _detail_line(self, P, m, d, ctx, enabled) -> str | None:
        kind = (d.get("type", {}).get("text") or "").lower()
        team, other = self._side(m, d.get("team", {}).get("id"))
        who = _athlete(d) or "a player"
        minute = _minute(d.get("clock", {}).get("displayValue", ""))
        args = {**ctx, "player": who, "minute": minute, "team": team["name"], "opponent": other["name"]}
        if d.get("scoringPlay") and "goal" in enabled:
            if d.get("ownGoal"):
                return P.pick("sport_own_goal", **args)
            key = "sport_goal_for" if team["watched"] and not other["watched"] else \
                  "sport_goal_against" if other["watched"] and not team["watched"] else "sport_goal"
            how = " " + P.pick("sport_penalty") if d.get("penaltyKick") else ""
            return P.pick(key, **args) + how
        if d.get("redCard") and "red_card" in enabled:
            return P.pick("sport_red_card", **args)
        if "penalty" in kind and "miss" in kind and "penalty_miss" in enabled:
            return P.pick("sport_penalty_miss", **args)
        return None

    def _full_time(self, P, m, ctx) -> str:
        h, a = m["home"], m["away"]
        hs, as_ = int(h["score"] or 0), int(a["score"] or 0)
        extra = ""
        if h.get("shootout") is not None and a.get("shootout") is not None and hs == as_:
            hs, as_ = int(h["shootout"]), int(a["shootout"])
            extra = " " + P.pick("sport_after_pens", pens=f"{speech.num(hs)} {speech.num(as_)}")
        elif "AET" in m["status"] or "ET" in m["detail"]:
            extra = " after extra time"
        line = P.pick("sport_full_time", **ctx) + extra + "."
        if hs == as_:
            return line + " " + P.pick("sport_draw", **ctx)
        winner, loser = (h, a) if hs > as_ else (a, h)
        if winner["watched"] and not loser["watched"]:
            return line + " " + P.pick("sport_win", team=winner["name"], opponent=loser["name"])
        if loser["watched"] and not winner["watched"]:
            return line + " " + P.pick("sport_loss", team=loser["name"], opponent=winner["name"])
        return line + " " + P.pick("sport_winner", team=winner["name"])

    # ---- for the 'matches' block in scheduled segments -----------------
    def today_lines(self, P, when: datetime) -> list[str]:
        style = self.cfg["station"]["clock"]
        out = []
        for m in sorted(self.matches.values(), key=lambda m: m["start"]):
            start = datetime.fromtimestamp(m["start"], self.cfg.tz)
            if start.date() != when.date():
                continue
            ctx = {**self._ctx(m), "time": speech.clock(start.hour, start.minute, style)}
            key = {"pre": "sport_today", "in": "sport_live_now", "post": "sport_result"}[m["state"]]
            if "POSTPONED" in m["status"] or "CANCELED" in m["status"]:
                key = "sport_postponed"
            out.append(P.pick(key, **ctx))
        return out

    async def close(self):
        if self._session:
            await self._session.close()


def _athlete(d: dict) -> str:
    people = d.get("athletesInvolved") or []
    return people[0].get("displayName", "") if people else ""
