# webradio

A personal, self-hosted internet radio for **radio.vitrua.top**. It plays music from **Navidrome**, and a natural-sounding voice (Kokoro TTS, free and running locally) reads:

- the weather, sunrise and sunset times;
- local news (Lugano, Zurich, Treviso) and overviews of Italy, Switzerland and Vietnam;
- world, Italian sport, anime, games, Pokémon and hololive news, plus any RSS feed or Google News search you add;
- four daily features, each aired three times a day with new content every time: **Pokémon of the day**, **anime or manga of the day**, a **pop culture corner** (game, film, cartoon, comic, band, J-pop or K-pop) and a **holo corner** (a hololive member, birthdays, latest happenings);
- back-announcements between songs.

It also follows **AC Milan, Italy, Switzerland and Vietnam** live: on kick-off, goals, red cards, half-time and full time, the music fades out, the voice gives the news, and the song fades back in where it stopped.

It works like ErsatzTV does for TV. The schedule always runs on the wall clock, so the 12:00 news is at 12:00 whether or not anyone is listening. Audio is only decoded and encoded while somebody is connected. When nobody is listening, the station costs a few seconds of CPU per scheduled segment and nothing else.

```
           radio.vitrua.top (Traefik, basic auth)
                         │
               ┌─────────▼──────────┐
               │  radio container   │
               │                    │   planner ── keeps a timeline ~8 min ahead (metadata only)
               │  /           page  │      │       renders spoken segments when their slot is planned
               │  /stream.mp3       │      ▼
               │  /api/...          │   timeline: song · song · 🎙 weather · song …
               │                    │      │
               │  ffmpeg encoder ◄──┼── streamer ── runs ONLY while listeners are connected:
               └─────────┬──────────┘      seeks into whatever the timeline says is on air *now*
                         │ Subsonic API (playlists, random, starred, stream)
                    ┌────▼─────┐
                    │ Navidrome│
                    └──────────┘
```

## What it does

- **Programming by day group** (weekday / weekend, or your own groups and single days). Each time block plays a Navidrome playlist (smart playlists work), several playlists, a genre, your starred songs or the whole library shuffled. It avoids repeating songs and artists too soon.
- **Spoken segments** at clock times or every N songs, built from blocks: `greeting`, `time`, `station_id`, `weather`, `sun`, `news:<feed>`, `text:"…"`, `back_announce`.
- **Titles and artists pronounced in their language:** Navidrome playlists named after a language ("Italiano", "Japanese", "日本語", "Español", "K-pop"...) tell the radio which songs, and which artists, are in which language. "Felicità" is then said the Italian way and "Despacito" the Spanish way, in the middle of an English sentence. Japanese titles in kanji or kana are read from their romaji, and Chinese, Korean and Vietnamese titles are read properly instead of being skipped. The radio also reads playlist files (.m3u/.m3u8) straight from the music folder (mounted read-only at `/music`), which covers playlists Navidrome imported from files and doesn't show to the radio's user: songs are matched by the file's "Artist - Title" lines or the music files' tags, even when the paths point to another computer (an iTunes export on Windows). Map playlists with other names under `pronunciation:` in the config; `python -m radio check` lists what it found.
- **Lots of variety:** every line is drawn at random from a phrase pool, and a sentence doesn't come back until at least half of its pool (up to eight others) has been used. You can override any pool in the config. Each segment can use its own voice (the Pokémon of the day in one voice, the holo corner in another).
- **Every song at the same loudness:** each song is measured once (and cached in `data/levels.json`) and played at `voice.music_loudness`, so loud modern masters and quiet old recordings sit at one level and the voice stays a little above them. The silence at the start and end of each file is trimmed, and songs blend into each other like a DJ mix: the next song comes in at full strength where the previous one starts fading out (measured per song, 1.5 to 10 seconds), and its player is opened a few seconds early so there's never a gap.
- **A full shuffle cycle:** in shuffle mode the whole library is one shuffled list, and every song plays once before the list starts over (also across restarts). Playlists, genres and starred songs work the same way. Songs you add to Navidrome join the current cycle at random places within about six hours (the song list is refreshed that often).
- **"Coming up" announcements:** every 3 songs the voice names the next three by title and artist. When a news or weather block comes first, it says so instead ("One more song before the holo corner: Gurenge by LiSA."). Dozens of sentence patterns keep it from sounding repetitive. Like a real DJ, the voice talks over the start of the next song: it fades in softly under the last 7 seconds and comes up to full volume when the voice is done (`talk_over` in the config). When a coming-up stops at a corner or the news ("two songs, then the pop culture corner"), a fresh one follows the corner, so the songs after it are announced too. Now and then a song comes with its album or its year, and the announcer points out what the next songs share: the same decade, year, genre or artist, or a trip from 1975 to 2023.
- **Original jingles,** composed by the radio itself on first start, so there's nothing to license. There's a news sting, a short "up next" groove, a sports sting, and a station ID that speaks the station name over a short musical hit. Each corner has its own themed sting too: 8-bit chiptune for the Pokémon of the day, an anime-opening hit for anime and manga, arcade synthwave for pop culture, idol pop for the holo corner, and a waddling tuba march with a quack for Kugo. Swap any of them for your own MP3 in `config/radio.yaml`.
- **Clean transitions:** segments wait for the current song to end (`segment_timing: after_song`). The morning news is right on time instead (`timing: duck`): at the exact minute the song drops to a quiet background under the voice and plays out its end there. A third mode, `fade`, fades the song out at the segment's time. The voice says which it is: "It's five o'clock, and we interrupt this song for the morning news", or "It's two past three: we're two minutes late with the local news, but that song deserved to finish" (or, now and then, that it's right on time). You can add an optional sting before segments and a music bed under the voice.
- **Live football flashes** from ESPN's public scoreboards (free, no key, usually about a minute behind TV). Between matches it costs one small request per league every 30 minutes. While one of your teams plays, it makes one request every 30 s. The `matches` block adds today's games and results to any scheduled segment.
- **Your day:** in the morning it reads today's calendar events (training, appointments, all-day events, the moon phase) and the birthdays and anniversaries of today and tomorrow. In the evening it reminds you of tomorrow's birthdays.
- **Countdown to appointments:** write "radio countdown" in a calendar event's title or description. From 90 minutes before it, the voice tells you after every song how long is left, friendly at first and then more and more pushy ("Eleven minutes! I'm not playing another song until you're out of that door!"). At the exact time an alarm goes off and the voice tells you it's time. The page's schedule shows it.
- **Kugo updates:** every two hours by day and every hour at night, a report on Kugo's journey from vitrua.top: where he's going, how far he is, his arrival time, a fact about his destination, the weather where he is, the vote for his next stop and the latest cheers. Each report is a different mix. There's also a short bulletin right after he reaches a city.
- **Weather and sun data** from Open-Meteo (free, no key). Cities are configurable (Lugano and Zurich by default). After 17:00 it gives tomorrow's forecast, and after sunset tomorrow's sunrise. The news blocks say how long until sunset by day and how long until sunrise at night, and a night weather update airs at 23:30, 01:30 and 03:30.
- **Italian fallback:** when the English sources have too little on a topic (Treviso, Italian sport), the voice says so and an Italian voice reads headlines from the Italian press. Any category can do this with `fallback:` in the config.
- **News** from any RSS or Atom feed, or straight from a **Google News search** (`google:Treviso`). Headlines are never read twice, the same story from two sources is only read once, and dead feeds are skipped. Local and country news read at most one sports story while there's other news, so Lugano isn't only its hockey team. Segments can air "sometimes" (`chance: 0.5`).
- **No dead air:** if a segment's audio or a song can't be played (a missing file, a network hiccup), the radio moves straight on to what comes next instead of sitting in silence for the rest of its slot. News feeds are fetched in the background half an hour before they're needed, and the programme is planned 12 minutes ahead.
- **Nothing is skipped while you listen:** to save CPU, announcements are left out of stretches planned while nobody is connected. The radio counts you as listening for 20 minutes after you disconnect (phone apps often drop and reconnect), and when you tune in after a quiet stretch, it plans the next minutes again with everything in.
- **The config hot-reloads:** save `config/radio.yaml` and everything not yet on air is re-planned within about 15 s.
- **A web page** at `/` with play/stop, a volume slider, now playing with the cover art, the song's lyrics (synced lines follow the song when the file has them), the script of the segment on air, what's coming up, today's and tomorrow's schedule, and buttons to **preview any segment**.
- **The stream works in any player** (VLC, foobar, phone radio apps, Home Assistant). It sends the current song as "Artist - Title" and a link to its cover art (ICY StreamTitle and StreamUrl), so players that read radio metadata (Feishin, Psysonic, Symfonium...) show them. Navidrome's own web player shows only the station name for any radio stream.

## Setup on the server

1. **Put the repo on the server**, e.g. `git clone … /home/giacomo/webradio` (or copy the folder).

2. **Create a Navidrome user** called `radio` (not an admin). The radio only sees playlists that are **public** or owned by that user. Starred songs are the ones the `radio` user starred.

3. **Create the folders** the container writes to:
   ```bash
   cd /home/giacomo/webradio
   mkdir -p data models && sudo chown -R 1000:1000 data models config
   ```

4. **Secrets:** add two lines from `.env.example` to the `.env` next to your main `docker-compose.yml`:
   ```bash
   htpasswd -nbB giacomo 'a-password'      # apt install apache2-utils if missing
   ```
   ```
   RADIO_NAVIDROME_PASSWORD=the-radio-user-password
   RADIO_BASIC_AUTH='giacomo:$2y$05$....'   # single quotes keep the $ signs literal
   ```

5. **Add the service:** copy the `radio:` block from `docker-compose.radio.yml` into your main compose file.
   - `traefik-public-music` must be the network your **Navidrome** container is on, so that `http://navidrome:4533` resolves. If Navidrome's service name or port is different, change `navidrome.url` in `config/radio.yaml`.
   - The CPU limit (`cpus`, out of the N100's 4 cores) keeps voice rendering from slowing Jellyfin or Navidrome down. The voice uses the limit rounded up as threads (1.5 → 2), or `voice.threads` if you set it.

6. **Start it:**
   ```bash
   docker compose up -d --build radio
   docker compose logs -f radio                    # first start downloads the voice model (~350 MB)
   docker compose exec radio python -m radio check # tests Navidrome, playlists, weather and every feed
   ```

7. **Phone apps** (Symfonium, Android players, smart speakers) can't show a login box. Use the private link instead: `https://radio.vitrua.top/stream.mp3?key=<RADIO_STREAM_KEY>`. Only the stream is reachable with the key, and changing the key in `.env` locks out every old link.
8. **Listen** at https://radio.vitrua.top, or open `https://giacomo:password@radio.vitrua.top/stream.mp3` in VLC or a phone radio app.

## Configuring

Everything lives in **`config/radio.yaml`**. It's commented, but in short:

| You want to… | Edit |
|---|---|
| change cities | `cities:` (names are looked up; use `{name, lat, lon, say}` to pin one) |
| change the music per time of day | `programming:` → `weekday` / `weekend` blocks with `from:` and `source:` |
| add a day-specific schedule (e.g. Fridays) | add `fri:` under `programming:`; a single day beats its group |
| add or move a news slot | `segments:` → copy one, change `at:`, `days:`, `items:` |
| add a news topic | `feeds:` → a new category with RSS URLs or `google:<search>`, then use `news: <category>` in a segment |
| follow another team | `sports.teams:` → name as ESPN writes it, `say:`, and the ESPN league codes it plays in |
| change which match events are announced | `sports.events:` (kickoff, goal, red_card, penalty_miss, halftime, second_half, full_time) |
| change the voice | `voice.voice` (list at `/api/voices`), or `voice:` on a single segment |
| make segments wait for the song to end | `transitions.segment_timing: after_song` |
| add a jingle / bed | put MP3s in `config/jingles/`, set `jingles.sting` / `jingles.bed` |
| change what the voice says | `phrases:`; every key and default is in `radio/phrases.py` |

Use the **Preview** buttons on the web page (or `docker compose exec radio python -m radio preview "Morning show"`) to hear a segment right away without waiting for its time.

**Voices to try:** `af_heart` (warm, the default), `af_bella`, `af_nicole`, `am_michael`, `am_puck`, `am_fenrir`, and British `bf_emma`, `bm_george`, `bm_fable`. You can blend two, e.g. `af_heart:0.6+bf_emma:0.4`.

## Your calendar

Calendar events and birthdays need no new Google setup. The radio reads the `calendar.ics` that your MagicMirror sync script already writes. Each title starts with its calendar's emoji, which `calendar.categories` in `radio.yaml` maps to training, personal, anniversaries (the birthday reminders), moon phases, and so on.

1. In the `radio` service of your compose file, mount the folder where the script writes `calendar.ics` (on the host) at `/calendar`. If the file is on another machine, set `calendar.ics` in `radio.yaml` to an `http(s)://` address where it's served.
2. Make sure the script runs regularly, for example every hour with cron. The radio re-reads the file every 5 minutes.
3. Check with `docker compose exec radio python -m radio check`. It lists today's events and today's and tomorrow's birthdays.

## Wit

The speaker has a sense of humour: about 200 puns and little jokes, slipped in when there's an
opening. A coffee joke in the morning greeting, a Monday sigh, a weather pun that fits the sky
("Fog in Lugano. The mist-ery continues."), a pun right after a corner's reveal (electric Pokémon get
shocking ones, ghost types get spooky ones), a music joke in a back-announcement or before "coming up",
a groan after a riddle's answer, a light joke after the horror story or one of Kugo's updates. Never
after the news. `voice.wit` sets how often (0 = never, 1 = at every chance; default 0.5), `voice.max_quips`
the most in one segment (default 2), and the same joke doesn't come back soon.

## Riddle corner

Three times a day (10:10, 15:00, 18:50) the speaker asks a riddle and says it twice. About an hour later,
at the first break between songs after that, the riddle comes back: repeated, a moment to think, then the
answer and a short explanation. On Discord the bot posts the riddle; reply to that post (or write
`answer …`) with your guess, up to three. At the reveal it marks the guesses, gives 3 points for a right
answer (+1 for the first), and the speaker names who solved it.

Riddles never repeat. Besides 150 hand-written classics, the radio builds a bank of thousands more on
the server (in the background on first start, refreshed monthly, kept in `data/riddles/`), from two
free collections: RiddleSense (USC; its terms allow non-commercial use only, which a personal radio is)
and "riddler" on Hugging Face (Apache-2.0). They're tidied up, near-copies and anything unsuitable for a
friendly radio are dropped, and every riddle asked is recorded for good: none comes back until the
whole bank has been used, which at three a day takes years. `check` shows how many are left and for how
long they last. To add your own, create `config/riddles.yaml`:

```yaml
- q: "What has keys, but can't open a single lock?"
  a: "a piano"
  alt: ["keyboard", "piano"]        # other answers that count as right (optional)
  why: "Eighty-eight keys, and not one door opened."   # read after the answer (optional)
```

## The Discord channel: messages, quiz, requests and timers

One channel of your Discord server is the radio's phone line:

- **On air:** write a message, or record a voice message, and the radio reads it (or plays it) like a
  listener message, with a short jingle and an introduction, right after the song or segment that is
  playing. Italian messages are read with the Italian voice. 📻 = received, ✅ = on air. Several
  messages air in the order they were sent.
- **Quiz:** five minutes before a guessing game (Pokémon, anime, pop culture, holo, song corner) the bot
  announces it in the channel. While the clues are on air, whatever you write there is a guess (🤔, up to
  three each); at the reveal the bot marks them ✅ / ❌ (🎤 = right artist in the song quiz, one point).
  The earlier you get it, the more points: one per clue you didn't need, plus one for being first. The
  speaker names the winners after the corner, `score` shows the month's scoreboard, and the first quiz of
  a new month crowns last month's champion on air.
- **Song requests:** `request Bohemian Rhapsody - Queen` (also `title by artist`, or just the title).
  When it's clear which song you mean, it plays right after the song or block on air (never pushing the
  on-time news or an alarm later) with an introduction ("a request from Giacomo…"), and the bot says
  when. Typos are fine. If it isn't sure, or you only write an artist, the bot answers with a list to
  pick from; if nothing is close, it says so. Max `requests.per_hour` per person.
- **Timers:** `timer 19:00 pizza`, `timer 7:30pm`, `timer 25m`, `timer 1h30 laundry`, `timer in 10
  minutes`, `tra 20 minuti la pasta`. The radio says it on air, counts down after every song like for a
  "radio countdown" appointment, and rings the alarm right on time. `timers` lists them with buttons to
  cancel, `cancel timer` too. They're also on the web page's schedule.
- **Control panel:** the bot posts (and pins, if it may) a message with buttons: message on air, request
  a song, set a timer (each opens a small form), timers, quiz scores. `panel` posts it again, `help`
  explains everything.
- **Slash commands:** `/request` (suggests songs from your library as you type), `/timer`, `/timers`,
  `/score`, `/onair`.

Setup:

1. Go to <https://discord.com/developers/applications>, click **New Application**, name it (e.g. "Vitrua
   Radio") and open **Bot**.
2. On the Bot page, click **Reset Token**, copy the token, and add it to `~/traefik/.env` on the server:
   `RADIO_DISCORD_TOKEN=...`. Keep it secret, like a password.
3. On the same page, under **Privileged Gateway Intents**, turn on **Message Content Intent** and save.
4. Open **OAuth2 → URL Generator**: tick the scopes **bot** and **applications.commands**, then the
   permissions **View Channels**, **Send Messages**, **Read Message History**, **Add Reactions**, **Embed
   Links** and (to pin the panel) **Manage Messages**. Open the generated link and add the bot to your
   server. Already added with fewer permissions? Just open the new link again: it updates them.
5. In Discord, create the channel (e.g. `#radio`) and make sure the bot can see it.
6. Turn on **Developer Mode** (User Settings → Advanced), right-click the channel → **Copy Channel ID**.
7. In `config/radio.yaml`, under `discord:`, set `enabled: true` and `channel_id:` to that number.
   Optionally put your own user ID (right-click your name → Copy User ID) in `allowed_users`, so only you
   can use it. `quiz:`, `requests:` and `timers:` there turn each part on or off.
8. Rebuild and restart: `docker compose up -d --build radio`. The log says
   `discord: connected as ..., listening to #radio`, and `check` shows the bot's permissions.

## Importing your iTunes playlists into Navidrome

`tools/itunes_to_navidrome.py` reads an iTunes export, finds each song in your Navidrome library by title, artist, album and length, and creates the same playlists there. File paths don't need to match, so it works even though iTunes is on Windows and Navidrome is on the server. It only needs Python.

1. In iTunes: **File → Library → Export Library…** and save `Library.xml`. That contains every playlist. For a single playlist, use **File → Library → Export Playlist…** and save it as a text file.
2. See what's in the export: `python tools/itunes_to_navidrome.py Library.xml --list`
3. Do a test run, which creates nothing:
   `python tools/itunes_to_navidrome.py Library.xml --playlist "Morning" --url https://<navidrome address> --user giacomo --dry-run`
4. Run it again without `--dry-run` to create the playlist. Use `--all` for every playlist, and repeat `--playlist` to pick several. Running it again later updates the same playlists.
5. Songs it can't find go to `<playlist> - missing.txt`. Add those files to the music folder, let Navidrome rescan, and run it again.

The playlists are made public so the `radio` user can play them (`source: { playlist: "Morning" }`); `--private` skips that. If matches are too loose or too strict, change `--threshold` (default 0.78).

## Daily features

Each feature airs four times a day (the song corner twelve), spread over the 24 hours so no hour is crowded or empty; `config/radio.yaml` has the whole day at a glance above the segments. Every airing has its own subject (four different Pokémon a day, and so on, never repeating until the whole list has been used), and tells the whole story; only the last of the day says goodbye until tomorrow. The Pokémon, anime, pop culture and holo corners open with a guessing game: four clues from vague to revealing (the name is hidden in them, and a clue that would give it away is dropped). Then the speaker leaves you thinking ("Got a name in mind? Hold that thought: here's Bohemian Rhapsody by Queen, and the answer after the song"), the song fades in under the voice, and when it ends the corner comes back: "Welcome back to the Pokémon corner…", the reveal, what happened on Discord ("Giacomo got it during the song!", "Anna said Raichu. Bold choice!"), and then the story, without repeating the clues. Discord guesses count until 45 seconds before that song ends (`voice.quiz_results_lead`), so the speaker's lines about them are ready in time; `voice.quiz_break: false` goes back to the answer straight after the clues. The song corner keeps its own order (clues, a five-second sample, a longer moment of suspense, the title, the story, then the song).

| Feature | Source | What it covers |
|---|---|---|
| Pokémon of the day | PokéAPI + Wikipedia | number, type, region, size, abilities, habitat, evolutions, best stat, rarity, several Pokédex entries, and design and history curiosities when it has its own Wikipedia article |
| Anime / manga of the day (alternating) | AniList (top 600 by popularity) + Wikipedia | spoiler-free premise, studio or author, episodes, genres, themes, fan score, up to six behind-the-scenes curiosities |
| Pop culture corner | Wikidata (the 150 best-known per category) + Wikipedia | what it is, then up to seven curiosities from every part of its article |
| Holo corner | Virtual YouTuber Wiki + Google News | profile, personality, debut, fan name, birthday, four pieces of trivia, her latest happenings, two hololive headlines |
| Song corner (12 times a day, about every two hours) | Wikipedia, MusicBrainz, your library and tags | one of the upcoming songs gets the spotlight. First a guessing game with about six clues, vague to revealing: decade and genre, the language it's sung in, its length, the exact year, who the artist is (band or solo, where from, since when, from MusicBrainz), how many of their songs you own, the album, little stories about the song or the artist, then a big hint (its description with names hidden, another of the artist's songs in your library, or a line of the lyrics). Then five seconds of the song itself, a little suspense, and the reveal. Then its story: release, album, what it's about, curiosities, a word about the artist, and the song fades in under the closing words. It prefers songs with their own Wikipedia article (looking at the next 15 in the shuffle), else ones whose artist has one; the song still counts in the shuffle cycle |
| Horror corner (21:50, 23:20, 00:45, 02:45) | Creepypasta Wiki | a whole creepypasta / nosleep-style story (about 3 to 10 minutes) read in a slow, deep voice, with its title and author. The evening and the small hours after it share one story; a new one comes each night |

**Horror corner details:** stories come from the Creepypasta Wiki's story categories (Reddit stories, ghosts, monsters, places, rituals, the public-domain archive and more), skipping poems and video-based ones. The user stories there are licensed CC BY-SA, so each reading credits the author and the wiki. Reddit's own r/nosleep isn't used: those stories belong to their authors and Reddit blocks automated reading. Speaking a story takes a few minutes of CPU, so the radio does it in the background about three hours before the first airing and keeps it (in `data/tts-cache`, cleared after three days) for the other airings. If the station starts too late for that, the first airing is skipped and the later ones play it.

The anime, games, Pokémon and hololive headlines are read in the news blocks: the weekday news at 12:00 and 18:00, and the weekend news at 13:00.

- **Pop culture categories** rotate one per day: game, film, cartoon, comic, band, J-pop, K-pop.
- **Spoilers are kept out:** curiosities never come from plot, story, episode or character sections, and AniList's spoiler tags and hidden-spoiler text are dropped.
- **Varied curiosities:** at most two from each part of the article (production, reception, legacy, merchandise...), and at most two about sales or money, so a blockbuster doesn't turn into six box-office figures.
- **Holo corner:** only current hololive members (no HOLOSTARS, no graduates). A member's birthday is announced on the day.
- **Caching:** member profiles and the pop culture lists are refreshed weekly and saved in `data/features-cache.json`.

## Resource use (N100)

| State | CPU | RAM |
|---|---|---|
| nobody listening | ~0 (a timeline check every 15 s) | ~80 MB |
| rendering a segment | 1–2 cores for roughly 0.6 × the segment's length (a 60 s news read takes ~35 s) | +~750 MB, kept for an hour (`voice.keep_loaded_seconds`) so it isn't reloaded for every segment |
| streaming | one ffmpeg decoder + one MP3 encoder, a few % of one core | ~100 MB |

Live football flashes are only produced while someone is listening. Back-announcements are also skipped while nobody is listening (`when_idle: skip`). Scheduled segments are always rendered, so they're on time when you tune in.

## Troubleshooting

- **Silence and "Planner: …" on the page:** usually Navidrome. Run `python -m radio check`. Common causes are a wrong password, a playlist that isn't public, or the wrong network.
- **A team's match isn't followed:** `check` lists the ESPN leagues it can reach and the matches it found for today and tomorrow. A league marked NOT AVAILABLE has a wrong code. To find the right one, open `https://site.api.espn.com/apis/site/v2/sports/soccer/all/scoreboard` and look at the league of a match in that competition.
- **A feed reads nothing:** `check` lists items per feed. Some sites block unknown clients, so swap in another feed.
- **The voice is quieter or louder than the music:** change `voice.loudness` (−11 is louder, −15 is quieter). Songs are all brought to `voice.music_loudness`.
- **voice: SLOW in `check`, or a corner starting late:** look at the `cpu:` line under it. A high machine load means other containers are busy too; a high "held back" share means the radio needs a bigger `cpus`. On the server, `nproc` shows the cores, `docker stats` shows each container's live CPU (100% = one core), and `htop` or `uptime` show the whole machine.
- **Starting over:** stop the container and delete `data/state.json`.

## Code map

| File | Role |
|---|---|
| `radio/playout.py` | the timeline: picks songs, places segments at their times, inserts live flashes, persists state |
| `radio/streamer.py` | on-demand broadcaster: wall-clock-paced PCM → one ffmpeg MP3 encoder → all listeners |
| `radio/segments.py` | writes the segment scripts |
| `radio/phrases.py` | every sentence the voice can say (2,400+, grouped by topic) |
| `radio/sources.py` | Open-Meteo weather/sun, RSS and Google News headlines |
| `radio/sports.py` | live football: finds your teams' matches, turns score changes into flashes |
| `radio/formats.py` | the daily features: Pokémon, anime/manga, pop culture corner, holo corner |
| `radio/kugo.py` | Kugo's journey: reads the Kugo API and the city facts from vitrua.top, builds the updates |
| `radio/pronounce.py` | titles and artist names in their own language, from the language playlists |
| `radio/discordbot.py` | the Discord channel: messages on air, quiz guesses and scores, song requests, timers, control panel, slash commands |
| `radio/riddles.py` | the 150 built-in riddles |
| `radio/riddlebank.py` | the big riddle bank: download, clean-up, no repeats |
| `radio/discordtools.py` | reading timers, checking guesses, finding requested songs |
| `radio/personal.py` | calendar (.ics) events, birthdays and "radio countdown" appointments |
| `radio/levels.py` | measures each song's loudness and silent ends, for even levels and tight crossfades |
| `radio/jingles.py` | composes and synthesizes the jingles (no samples) |
| `radio/tts.py` | Kokoro TTS (loaded on demand) + ffmpeg mastering (loudness, sting, bed) |
| `radio/navidrome.py` | Subsonic API client: songs, cover art, lyrics |
| `radio/web.py`, `radio/static/index.html` | stream endpoint with ICY titles, JSON API, player page |
| `radio/config.py` | YAML loading, defaults, validation, hot reload |
| `tools/itunes_to_navidrome.py` | recreates your iTunes playlists in Navidrome |

The station is set up for **personal use** behind a password. Broadcasting commercial music publicly needs licences (in Italy, SIAE and SCF).
