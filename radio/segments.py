"""Writes the script of a spoken segment. Each block returns paragraphs of plain text."""
from __future__ import annotations

import logging
import random
import time
from datetime import datetime, timedelta

from . import speech
from .sources import WMO
from .speech import Phrases


def _cond(code) -> str:
    return WMO.get(int(code or 0), "mixed conditions")

log = logging.getLogger("radio.segments")

# Every list is a pool; one line is drawn at random, never the same one twice in a row.
# Override or extend any key under `phrases:` in radio.yaml.
DEFAULT_PHRASES: dict[str, list[str]] = {
    "greeting": [
        "Good {part}! It's {time} on {date}, and this is {station}.",
        "Hello and good {part}. {date}, {time}, here on {station}.",
        "It's {time}, good {part}, you're tuned to {station}.",
        "Good {part}, everyone. The time is {time}, on this {weekday}.",
        "Hi there, it's {time} on {station}. Hope your {weekday} {part} is going well.",
    ],
    "time": ["It's {time}.", "The time right now is {time}.", "Time check: {time}.", "{time} on {station}."],
    "station_id": [
        "You're listening to {station}.",
        "This is {station}. Stay tuned.",
        "{station}, your music, all day long.",
        "Back to the music, here on {station}.",
        "Stay with us, more music is on the way.",
    ],
    "weather_intro": [
        "Let's take a look at the weather.",
        "Here's your weather update.",
        "Time for the weather.",
        "Now, the weather.",
        "A quick look outside, with the weather.",
    ],
    "weather_now": [
        "In {city}, it's currently {temp} degrees with {cond}.",
        "{city} right now: {temp} degrees and {cond}.",
        "Over in {city}, we have {cond} and {temp} degrees.",
        "It's {temp} degrees in {city} at the moment, with {cond}.",
    ],
    "weather_feels": ["It feels more like {feels}.", "But it feels like {feels}."],
    "weather_today": [
        "Today's high is {high}, with a low of {low}.",
        "Expect a high of {high} and a low of {low} today.",
        "Temperatures today between {low} and {high}.",
    ],
    "weather_tomorrow": [
        "Tomorrow brings {cond}, with a high of {high} and a low of {low}.",
        "Looking ahead to tomorrow: {cond}, from {low} up to {high} degrees.",
        "For tomorrow, expect {cond} and a high of {high}.",
    ],
    "weather_rain": [
        "There's a {pop} percent chance of rain, so maybe keep an umbrella handy.",
        "Chance of precipitation: {pop} percent.",
        "Rain chances are around {pop} percent.",
    ],
    "weather_wind": ["It's windy too, with gusts around {wind} {wind_unit}.", "Winds are blowing at {wind} {wind_unit}."],
    "sun_day": [
        "In {city}, the sun rose at {rise} and will set at {set}.",
        "Sunset in {city} today is at {set}, after a sunrise at {rise}.",
        "{city} gets the sun from {rise} until {set} today.",
    ],
    "sun_morning": [
        "In {city}, the sun rises at {rise} and sets at {set}.",
        "Sunrise in {city} is at {rise}, sunset at {set}.",
        "{city} sees the sun come up at {rise}, and go down at {set}.",
    ],
    "sun_night": [
        "Tomorrow, the sun rises in {city} at {rise}.",
        "Sunrise tomorrow in {city}: {rise}.",
        "In {city}, look for tomorrow's sunrise at {rise}.",
    ],
    "sun_daylight": ["That's {daylight} of daylight.", "Altogether, {daylight} of daylight today."],
    "news_intro": [
        "Here are the latest {topic} headlines.",
        "Let's catch up on {topic} news.",
        "Time for some {topic} news.",
        "What's happening in {topic}? Here's the roundup.",
    ],
    "news_intro_world": [
        "Now, the news from around the world.",
        "Here's what's happening around the globe.",
        "Time for the world headlines.",
        "Let's check in on the world news.",
    ],
    "news_intro_swiss": [
        "Now, news from Switzerland.",
        "Here's what's making headlines in Switzerland.",
        "Closer to home, the Swiss news.",
        "Let's see what's happening around Switzerland.",
    ],
    "news_intro_anime": [
        "Calling all otaku! Here's the latest from the world of anime.",
        "Time for anime news. Grab your snacks.",
        "What's new in anime and manga? Let's find out.",
        "Your anime update, fresh off the press.",
        "And now, the anime corner.",
    ],
    "news_intro_games": [
        "Controllers down for a moment, it's gaming news time.",
        "Level up with the latest video game headlines.",
        "Here's what's new in the world of games.",
        "Press start on today's gaming news.",
        "Gamers, this one's for you. The latest from the gaming world.",
    ],
    "news_intro_tech": [
        "Now, a byte of tech news.",
        "Here's what's new in technology.",
        "Time for the tech headlines.",
    ],
    "news_intro_local": [
        "Now, local news from {topic}.",
        "What's happening in {topic}? Here's the latest.",
        "Let's head to {topic} for the local news.",
        "News from around {topic}.",
    ],
    "news_intro_country": [
        "Now, an overview of the news from {topic}.",
        "Let's see what's making headlines in {topic}.",
        "Here's what's happening in {topic}.",
        "A quick look at {topic}.",
    ],
    "news_intro_italian_sport": [
        "Time for Italian sport.",
        "Now, the sports news from Italy.",
        "Here's the latest from Italian football and beyond.",
        "Forza! It's Italian sports news time.",
    ],
    "news_intro_hololive": [
        "And now, the latest from hololive.",
        "Time for some hololive news. Konnichiwa, everyone!",
        "What are the hololive talents up to? Let's find out.",
        "Your hololive update.",
    ],
    "news_intro_pokemon": [
        "Gotta catch all the news! Here's the latest on Pokemon.",
        "Trainers, listen up. It's Pokemon news time.",
        "A wild news update appeared! Pokemon headlines.",
        "What's new in the world of Pokemon? Let's see.",
    ],
    "news_fallback_more": [
        "And from the Italian press:",
        "There's more from {topic} in Italian:",
        "Here's what the local papers are saying, in Italian:",
    ],
    "news_fallback_only": [
        "Today's {topic} news comes straight from the Italian press.",
        "Not much in English today, so here it is in Italian.",
        "Let's hear it in Italian, from the local papers.",
    ],
    "news_next_it": ["Inoltre,", "Intanto,", "E ancora,", "Poi,", ""],
    "news_next": ["Also,", "Meanwhile,", "In other news,", "Next up,", "", "And,"],
    "news_last": ["And finally,", "Last one,", "One more,", "To wrap up,"],
    "news_outro": [
        "That's the {topic} news for now.",
        "And that's your {topic} update.",
        "More {topic} news later today.",
        "",
    ],
    "news_none": ["No fresh {topic} news right now. Back to the music."],
    # live football flashes
    "sport_flash_intro": ["Sports flash!", "A quick football update.", "Football news, right now.", "Breaking into the music for a moment.", "Live football!"],
    "sport_score_now": ["It's now {score}.", "The score: {score}.", "That makes it {score}."],
    "sport_kickoff": [
        "Kick-off! {home} against {away} is under way, in the {competition}.",
        "And we're off! {home} versus {away} has started.",
        "The referee blows the whistle: {home} against {away} has begun.",
    ],
    "sport_goal_for": [
        "Goal! Goal for {team}! {player} scores {minute}.",
        "Yes! {team} score! It's {player}, {minute}.",
        "Goal for {team}! {player} finds the net {minute}.",
        "What a moment! {player} scores for {team}, {minute}.",
    ],
    "sport_goal_against": [
        "Bad news: {team} have scored. {player}, {minute}.",
        "Goal for {team}, unfortunately. {player} scores {minute}.",
        "{team} score against {opponent}. {player}, {minute}.",
    ],
    "sport_goal": ["Goal for {team}! {player} scores {minute}.", "{player} scores for {team}, {minute}."],
    "sport_own_goal": ["An own goal by {player}, {minute}!", "{player} puts it into his own net, {minute}."],
    "sport_penalty": ["From the penalty spot.", "A penalty, converted.", "Calmly, from the spot."],
    "sport_red_card": [
        "Red card! {player} of {team} is sent off, {minute}.",
        "{team} are down to ten: red card for {player}, {minute}.",
        "Off he goes! {player} sees red, {minute}.",
    ],
    "sport_penalty_miss": ["Penalty missed! {player} fails to score for {team}, {minute}."],
    "sport_halftime": [
        "Half-time between {home} and {away}: {score}.",
        "That's the break. At half-time, {score}.",
        "Half-time in the {competition}: {score}.",
    ],
    "sport_second_half": ["The second half is under way: {score}.", "We're back for the second half, {score}."],
    "sport_full_time": ["Full time! {score}", "It's all over: {score}", "The final whistle: {score}"],
    "sport_after_pens": ["after penalties, {pens}", "on penalties, {pens}"],
    "sport_win": ["A win for {team}!", "Three points for {team}!", "{team} win it! Great result.", "Victory for {team}!"],
    "sport_loss": ["A defeat for {team}, unfortunately.", "Not {team}'s day.", "{team} lose this one."],
    "sport_draw": ["It ends in a draw.", "Honours even.", "Points shared."],
    "sport_winner": ["{team} take it.", "The win goes to {team}."],
    "sport_matches_intro": ["Here's today's football for the teams we follow.", "On the pitch today:", "Football today:"],
    "sport_today": [
        "{home} host {away} at {time}, in the {competition}.",
        "Today at {time}, it's {home} against {away}.",
        "{home} versus {away} kicks off at {time}.",
    ],
    "sport_live_now": ["{home} and {away} are playing right now: {score}.", "Live right now: {score}."],
    "sport_result": ["Earlier today: {score}.", "Today's result: {score}."],
    "sport_postponed": ["{home} against {away} has been postponed."],
    # "coming up" announcements: {list} is built from song_ref / song_join / song_join_last
    "song_ref": ["{title} by {artist}", "{artist} with {title}", "{title} from {artist}", "{title}, by {artist}"],
    "song_join": ["then", "followed by", "after that", "and then"],
    "song_join_last": ["and finally", "and to round it off,", "and last but not least,", "and then"],
    "coming_up": [
        "Coming up on {station}: {list}.",
        "Here's what's next: {list}.",
        "Stay tuned, because next we've got {list}.",
        "Still to come: {list}.",
        "Coming your way: {list}.",
        "Next on the playlist: {list}.",
        "Don't go anywhere. Up next, {list}.",
        "Lined up for you: {list}.",
        "Keep listening for {list}.",
        "In the next few minutes: {list}.",
        "Here's a sneak peek at what's coming: {list}.",
        "Get ready for {list}.",
    ],
    "coming_up_one": ["Coming up next: {list}.", "Next, it's {list}.", "Stay tuned for {list}."],
    "coming_up_then_segment": [
        "Coming up: {list}. Then, at {seg_time}, {segment}.",
        "Next, {list}, and after that it's time for {segment}.",
        "Stick around: {list}, and then {segment} at {seg_time}.",
        "First {list}. After that, {segment}.",
        "Here's the plan: {list}, then {segment}.",
        "Up next, {list}. And at {seg_time}, don't miss {segment}.",
        "{count} more songs before {segment}: {list}.",
        "Still to come: {list}, and then we'll catch up with {segment}.",
    ],
    "coming_up_one_then_segment": [
        "One more song before {segment}: {list}.",
        "Next, {list}, and then it's {segment}.",
        "Coming up: {list}. Then, at {seg_time}, {segment}.",
        "Just {list}, and then we're over to {segment}.",
    ],
    "coming_up_segment_first": [
        "In just a moment, {segment}. After that, {list}.",
        "Coming up right after this: {segment}, and then {list}.",
        "Next up, it's {segment}. Then we'll be back with {list}.",
        "Stay with us: {segment} is just around the corner, followed by {list}.",
        "It's almost {seg_time}, so {segment} is next. Then, {list}.",
    ],
    # your day
    "calendar_intro": [
        "Here's what's on your calendar today.",
        "Let's look at your day.",
        "Your agenda for today.",
        "A quick look at your calendar.",
        "Here's what your {weekday} looks like.",
        "You've got {count} things on the calendar today.",
    ],
    "calendar_event": ["At {at}, {title}.", "{title}, at {at}.", "Then at {at}: {title}.", "{at}: {title}."],
    "calendar_training": [
        "Training at {at}: {title}. Don't forget your shoes!",
        "At {at}, it's training time: {title}.",
        "Workout at {at}: {title}.",
    ],
    "calendar_all_day": ["All day: {title}.", "Today: {title}.", "On for the whole day: {title}."],
    "calendar_last": ["And", "Finally,", "Last but not least,"],
    "calendar_empty": [
        "Your calendar is clear today. Enjoy!",
        "Nothing on the calendar today. A free day!",
        "No appointments today. Time is all yours.",
    ],
    "calendar_moon": ["Tonight's sky: {title}.", "Look up tonight: {title}.", "And in the sky tonight, {title}."],
    "birthday_today": [
        "Today is {title}! Don't forget to send your wishes.",
        "Special day today: {title}. Time to call and celebrate!",
        "Mark it: today it's {title}.",
        "Today we celebrate: {title}!",
    ],
    "birthday_tomorrow": [
        "Reminder: tomorrow is {title}. Maybe it's time to get a present!",
        "Heads up, tomorrow it's {title}. Got a gift ready?",
        "Don't forget: {title} is tomorrow.",
        "One day to go until {title}. Plan something nice!",
        "A friendly reminder: tomorrow is {title}.",
    ],
    "birthday_soon": ["Coming up in {days} days: {title}.", "In {days} days, it's {title}."],
    "back_announce": [
        "That was {title}, by {artist}.",
        "You just heard {artist}, with {title}.",
        "{title}, from {artist}.",
        "That's {artist}, and {title}.",
        "Before that, {artist} with {title}.",
        "That one was {title}, by {artist}.",
        "{artist} there, with {title}.",
        "We just heard {title} from {artist}.",
        "A little {artist} for you, that was {title}.",
    ],
    "up_next": [
        "Coming up next, {title} by {artist}.",
        "Next, it's {artist}.",
        "Up next on {station}, {artist} with {title}.",
        "Stay tuned for {title}.",
    ],
}


class SegmentWriter:
    def __init__(self, cfg, sources, state: dict):
        self.cfg = cfg
        self.sources = sources
        self.state = state
        self.sports = None  # set by __main__ when live football is configured
        self.personal = None  # calendar, set by __main__

    def phrases(self) -> Phrases:
        return Phrases(DEFAULT_PHRASES, self.cfg["phrases"], self.state.setdefault("phrase_memory", {}))

    def _ctx(self, when: datetime) -> dict:
        style = self.cfg["station"]["clock"]
        return {
            "station": self.cfg["station"]["name"],
            "time": speech.spoken_time(when, style),
            "date": speech.spoken_date(when),
            "weekday": speech.DAYS[when.weekday()],
            "part": speech.part_of_day(when),
        }

    async def write(self, rule: dict, when: datetime, prev_song=None, next_song=None,
                    upcoming: list[dict] | None = None, next_segment: dict | None = None) -> tuple[list[str], list[str]]:
        """Returns (paragraphs, headline keys to mark as read)."""
        P = self.phrases()
        ctx = self._ctx(when)
        paragraphs: list[str] = []
        used_keys: list[str] = []
        self._used = used_keys  # so one segment never reads the same story in two blocks
        self._used_titles: list[str] = []
        content = 0  # blocks with real content (not just greetings)
        has_coming_up = any(i["type"] == "coming_up" for i in rule["_items"])
        for item in rule["_items"]:
            kind = item["type"]
            if random.random() > float(item.get("chance", 1.0)):  # a block can be "sometimes"
                continue
            try:
                if kind == "greeting":
                    paragraphs.append(P.pick("greeting", **ctx))
                elif kind == "time":
                    paragraphs.append(P.pick("time", **ctx))
                elif kind == "station_id":
                    paragraphs.append(P.pick("station_id", **ctx))
                elif kind == "text":
                    paragraphs.append(str(item.get("text", "")).format(**ctx))
                    content += 1
                elif kind == "weather":
                    paragraphs += await self._weather(P, when, item)
                    content += 1
                elif kind == "sun":
                    paragraphs += await self._sun(P, when, item)
                    content += 1
                elif kind == "news":
                    paras, keys = await self._news(P, item, ctx)
                    paragraphs += paras
                    used_keys += keys
                    content += bool(keys)
                elif kind == "matches":
                    if self.sports:
                        lines = self.sports.today_lines(P, when)
                        if lines:
                            paragraphs += [P.pick("sport_matches_intro", **ctx)] + lines
                            content += 1
                elif kind == "back_announce":
                    if prev_song:
                        line = P.pick("back_announce", title=speech.song_title(prev_song["title"]),
                                      artist=prev_song["artist"], **ctx)
                        if next_song and not has_coming_up and random.random() < item.get("up_next_chance", 0.5):
                            line += " " + P.pick("up_next", title=speech.song_title(next_song["title"]),
                                                 artist=next_song["artist"], **ctx)
                        paragraphs.append(line)
                        content += 1
                elif kind == "calendar":
                    lines = await self._calendar(P, item, when, ctx)
                    paragraphs += lines
                    content += bool(lines)
                elif kind == "birthdays":
                    lines = await self._birthdays(P, item, when, ctx)
                    paragraphs += lines
                    content += bool(lines)
                elif kind == "coming_up":
                    line = self._coming_up(P, item, ctx, upcoming or [], next_segment)
                    if line:
                        paragraphs.append(line)
                        content += 1
                else:
                    log.warning("segment '%s': unknown block type '%s'", rule["name"], kind)
            except Exception as e:
                log.warning("segment '%s': block '%s' failed: %s", rule["name"], kind, e)
        paragraphs = [self._clean(p) for p in paragraphs if p and speech.split_voice(p)[1].strip()]
        if not content:
            return [], []
        return paragraphs, used_keys

    @staticmethod
    def _clean(p: str) -> str:
        voice, text = speech.split_voice(p)
        if voice is None:
            return speech.clean(text)
        return speech.with_voice(speech.clean(text, speech.voice_lang(voice)[:2]), voice)

    # ---- blocks --------------------------------------------------------
    def _song_list(self, P: Phrases, songs: list[dict]) -> str:
        """'Gurenge by LiSA, then Idol from YOASOBI, and finally Blinding Lights by The Weeknd'."""
        parts = []
        for i, s in enumerate(songs):
            name = P.pick("song_ref", title=speech.song_title(s["title"]), artist=s["artist"])
            if i == 0:
                parts.append(name)
            elif i == len(songs) - 1 and len(songs) > 2:
                parts.append(f"{P.pick('song_join_last')} {name}")
            else:
                parts.append(f"{P.pick('song_join')} {name}")
        return ", ".join(parts)

    # ---- your day --------------------------------------------------------
    async def _calendar(self, P: Phrases, item, when: datetime, ctx) -> list[str]:
        if not self.personal:
            return []
        style = self.cfg["station"]["clock"]
        events = await self.personal.on_day(when.date(), types=("event",))
        if item.get("upcoming_only", True):  # in the afternoon, skip what's already over
            events = [e for e in events if e["all_day"] or e["end"] > when]
        moon = await self.personal.on_day(when.date(), types=("moon",)) if item.get("moon", True) else []
        out = []
        if not events:
            if item.get("say_if_empty", True):
                out.append(P.pick("calendar_empty", **ctx))
        else:
            out.append(P.pick("calendar_intro", count=speech.num(len(events)), **ctx))
            for i, e in enumerate(events[:int(item.get("max", 8))]):
                if e["all_day"]:
                    line = P.pick("calendar_all_day", title=e["title"], **ctx)
                else:
                    t = e["start"]
                    key = "calendar_training" if e["category"] == "training" else "calendar_event"
                    line = P.pick(key, title=e["title"], at=speech.clock(t.hour, t.minute, style), **ctx)
                line = line[0].upper() + line[1:]
                if i == len(events) - 1 and len(events) > 1:
                    line = P.pick("calendar_last") + " " + line[0].lower() + line[1:]
                out.append(line)
        for m in moon:
            out.append(P.pick("calendar_moon", title=m["title"], **ctx))
        return out

    async def _birthdays(self, P: Phrases, item, when: datetime, ctx) -> list[str]:
        if not self.personal:
            return []
        out = []
        if item.get("today", True):
            for e in await self.personal.on_day(when.date(), types=("birthday",)):
                out.append(P.pick("birthday_today", title=e["title"], **ctx))
        days = int(item.get("days_ahead", 1))
        for d in range(1, days + 1):
            for e in await self.personal.on_day(when.date() + timedelta(days=d), types=("birthday",)):
                key = "birthday_tomorrow" if d == 1 else "birthday_soon"
                out.append(P.pick(key, title=e["title"], days=speech.num(d), **ctx))
        return out

    def _coming_up(self, P: Phrases, item: dict, ctx: dict, songs: list[dict], seg: dict | None) -> str:
        songs = songs[:int(item.get("count", 3))]
        if not songs:
            return ""
        if seg and item.get("mention_segments", True):
            rule = seg["rule"]
            name = rule.get("announce_as") or (rule["name"] if rule["name"].lower().startswith("the ")
                                                 else "the " + rule["name"].lower())
            t = datetime.fromtimestamp(seg["time"], self.cfg.tz)
            args = {**ctx, "segment": name, "seg_time": speech.clock(t.hour, t.minute, self.cfg["station"]["clock"])}
            k = seg["songs_before"]
            if k <= 0:
                return P.pick("coming_up_segment_first", list=self._song_list(P, songs[:2]), **args)
            before = songs[:k]
            key = "coming_up_one_then_segment" if k == 1 else "coming_up_then_segment"
            return P.pick(key, list=self._song_list(P, before), count=speech.num(k).capitalize(), **args)
        key = "coming_up_one" if len(songs) == 1 else "coming_up"
        return P.pick(key, list=self._song_list(P, songs), **ctx)


    def _cities(self, item) -> list:
        return item.get("cities") or self.cfg["cities"]

    async def _weather(self, P: Phrases, when: datetime, item) -> list[str]:
        units = self.cfg["units"]
        wind_unit = "miles per hour" if units.get("wind") == "mph" else "kilometers per hour"
        windy = 40 if units.get("wind") != "mph" else 25
        evening = when.hour >= 17
        out = [P.pick("weather_intro")]
        for city in self._cities(item):
            w = await self.sources.weather(city, units)
            cur, daily = w["current"], w["daily"]
            temp = round(cur["temperature_2m"])
            feels = round(cur["apparent_temperature"])
            lines = [P.pick("weather_now", city=w["city"], temp=speech.num(temp),
                            cond=_cond(cur["weather_code"]))]
            if abs(feels - temp) >= 3:
                lines.append(P.pick("weather_feels", feels=speech.num(feels)))
            if cur.get("wind_speed_10m", 0) >= windy:
                lines.append(P.pick("weather_wind", wind=speech.num(round(cur["wind_speed_10m"])), wind_unit=wind_unit))
            day = 1 if evening else 0
            hi, lo = round(daily["temperature_2m_max"][day]), round(daily["temperature_2m_min"][day])
            if evening:
                lines.append(P.pick("weather_tomorrow", cond=_cond(daily["weather_code"][1]),
                                    high=speech.num(hi), low=speech.num(lo)))
            else:
                lines.append(P.pick("weather_today", high=speech.num(hi), low=speech.num(lo)))
            pop = (daily.get("precipitation_probability_max") or [None, None])[day]
            if pop is not None and pop >= 30:
                lines.append(P.pick("weather_rain", pop=speech.num(round(pop))))
            out.append(" ".join(lines))
        return out

    async def _sun(self, P: Phrases, when: datetime, item) -> list[str]:
        style = self.cfg["station"]["clock"]
        out = []
        for i, city in enumerate(self._cities(item)):
            w = await self.sources.weather(city, self.cfg["units"])
            d = w["daily"]
            rise = [datetime.fromisoformat(x) for x in d["sunrise"]]
            sets = [datetime.fromisoformat(x) for x in d["sunset"]]
            local = when.replace(tzinfo=None)
            t = lambda x: speech.clock(x.hour, x.minute, style)  # noqa: E731
            if local >= sets[0]:
                out.append(P.pick("sun_night", city=w["city"], rise=t(rise[1])))
                continue
            key = "sun_morning" if local < rise[0] else "sun_day"
            line = P.pick(key, city=w["city"], rise=t(rise[0]), set=t(sets[0]))
            if i == 0 and d.get("daylight_duration"):
                line += " " + P.pick("sun_daylight", daylight=speech.duration(d["daylight_duration"][0] / 60))
            out.append(line)
        return out

    async def _news(self, P: Phrases, item, ctx) -> tuple[list[str], list[str]]:
        feed = item["feed"]
        meta = self.cfg["feeds"][feed]
        topic = item.get("topic") or meta.get("topic") or feed.replace("_", " ")
        style = item.get("style") or meta.get("style")
        count = int(item.get("count", 3))
        max_age = float(item.get("max_age_hours", meta.get("max_age_hours", 24)))
        heads = await self._headlines(meta["feeds"], count, max_age)

        # Not enough in English? Fill up from the fallback feeds (e.g. Italian press) in their own voice.
        fb = meta.get("fallback") or {}
        extra = []
        if fb.get("feeds") and len(heads) < int(fb.get("min", count)):
            extra = await self._headlines(fb["feeds"], max(1, count - len(heads)),
                                          float(fb.get("max_age_hours", max_age)))
        if not heads and not extra:
            if item.get("say_if_empty", False):
                return [P.pick("news_none", topic=topic, **ctx)], []
            return [], []

        intro_key = next((k for k in (f"news_intro_{feed}", f"news_intro_{style}") if k in P.table), "news_intro")
        out = [P.pick(intro_key, topic=topic, **ctx)]
        for i, h in enumerate(heads):
            text = speech.clean(h["title"])
            if item.get("summaries"):
                summ = speech.clean(h["summary"]).split(". ")[0]
                if 20 < len(summ) < 260 and summ.lower() not in text.lower():
                    text += " " + summ.rstrip(".") + "."
            if i == 0:
                prefix = ""
            elif i == len(heads) - 1 and len(heads) > 2 and not extra:
                prefix = P.pick("news_last")
            else:
                prefix = P.pick("news_next")
            out.append(f"{prefix} {text}".strip())
        if extra:
            voice = fb.get("voice", "if_sara")
            lang = speech.voice_lang(voice)[:2]
            lead = P.pick("news_fallback_only" if not heads else "news_fallback_more", topic=topic, **ctx)
            out.append(lead)
            for i, h in enumerate(extra):
                prefix = "" if i == 0 else P.pick(f"news_next_{lang}") if f"news_next_{lang}" in P.table else ""
                out.append(speech.with_voice(f"{prefix} {speech.clean(h['title'], lang)}".strip(), voice))
        outro = P.pick("news_outro", topic=topic, **ctx)
        if outro:
            out.append(outro)
        return out, [h["key"] for h in heads + extra]

    async def _headlines(self, feeds: list, count: int, max_age: float) -> list[dict]:
        seen = {**self.state.setdefault("seen_headlines", {}), **{k: 0 for k in getattr(self, "_used", [])}}
        heads = await self.sources.headlines(feeds, count, seen, max_age, avoid=getattr(self, "_used_titles", []))
        self._used_titles = getattr(self, "_used_titles", []) + [h["title"] for h in heads]
        self._used = getattr(self, "_used", []) + [h["key"] for h in heads]
        return heads


def mark_seen(state: dict, keys: list[str]) -> None:
    seen = state.setdefault("seen_headlines", {})
    now = time.time()
    for k in keys:
        seen[k] = now
    for k in [k for k, t in seen.items() if now - t > 3 * 86400]:
        del seen[k]
