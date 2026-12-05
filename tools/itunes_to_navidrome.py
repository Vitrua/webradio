#!/usr/bin/env python3
"""Recreate your iTunes / Apple Music playlists in Navidrome.

Reads an iTunes export, finds every song in your Navidrome library by title, artist, album and length
(file paths don't need to match), creates the playlists there, and writes the songs it couldn't find
to "<playlist> - missing.txt". Only Python's standard library is needed.

Exports it understands (in iTunes: File > Library > ...):
  Export Library...        -> Library.xml, every playlist at once
  Export Playlist... (.txt or .xml) -> one playlist

    python itunes_to_navidrome.py Library.xml --list                  # see the playlists in it
    python itunes_to_navidrome.py Library.xml --playlist "Morning" --playlist "Chill" \
        --url https://music.vitrua.top --user giacomo --dry-run
    python itunes_to_navidrome.py Library.xml --all --url ... --user giacomo
    python itunes_to_navidrome.py "Morning.txt" --url ... --user giacomo
"""
from __future__ import annotations

import argparse
import csv
import difflib
import getpass
import hashlib
import io
import json
import os
import plistlib
import re
import secrets
import sys
import unicodedata
import urllib.parse
import urllib.request

JUNK = re.compile(r"\s*[\(\[][^\)\]]*\b(remaster(ed)?|live|mono|stereo|version|edit|explicit|clean|bonus|"
                  r"deluxe|single|album|radio)\b[^\)\]]*[\)\]]", re.I)
FEAT = re.compile(r"\s*[\(\[]?\s*\b(feat\.?|ft\.?|featuring)\b.*$", re.I)


# ---- reading iTunes exports --------------------------------------------------
def read_xml(path: str) -> dict[str, list[dict]]:
    with open(path, "rb") as f:
        lib = plistlib.load(f)
    tracks = lib.get("Tracks", {})
    out: dict[str, list[dict]] = {}
    for pl in lib.get("Playlists", []):
        # skip the built-in ones (Library, Music, Downloaded...) and folders
        if pl.get("Master") or pl.get("Distinguished Kind") or pl.get("Folder") or pl.get("Visible") is False:
            continue
        songs = []
        for item in pl.get("Playlist Items", []):
            t = tracks.get(str(item.get("Track ID")))
            if not t or t.get("Movie") or t.get("Podcast") or t.get("TV Show"):
                continue
            songs.append({"title": t.get("Name", ""), "artist": t.get("Artist") or t.get("Album Artist") or "",
                          "album": t.get("Album", ""), "seconds": (t.get("Total Time") or 0) / 1000})
        if songs:
            name = pl.get("Name", "Playlist")
            while name in out:
                name += " (2)"
            out[name] = songs
    return out


def read_txt(path: str) -> dict[str, list[dict]]:
    raw = open(path, "rb").read()
    for enc in ("utf-16", "utf-8-sig", "cp1252"):
        try:
            text = raw.decode(enc)
            if "\t" in text:
                break
        except UnicodeDecodeError:
            continue
    rows = list(csv.reader(io.StringIO(text.replace("\r\n", "\n").replace("\r", "\n")), delimiter="\t"))
    if not rows:
        return {}
    head = [h.strip().lower() for h in rows[0]]

    def col(*names):
        return next((head.index(n) for n in names if n in head), None)

    ci, ca, cb, ct = col("name", "nome", "nom"), col("artist", "artista", "artiste"), col("album"), col("time", "durata", "durée")
    if ci is None:
        sys.exit(f"{path}: doesn't look like an iTunes playlist export (no Name column)")
    songs = []
    for r in rows[1:]:
        if len(r) <= ci or not r[ci].strip():
            continue
        get = lambda c: r[c].strip() if c is not None and c < len(r) else ""  # noqa: E731
        secs = get(ct)
        if ":" in secs:  # some exports write 3:45
            m, _, s = secs.partition(":")
            secs = str(int(m) * 60 + int(s or 0))
        songs.append({"title": get(ci), "artist": get(ca), "album": get(cb),
                      "seconds": float(secs) if secs.replace(".", "", 1).isdigit() else 0})
    return {os.path.splitext(os.path.basename(path))[0]: songs}


def read_any(path: str) -> dict[str, list[dict]]:
    with open(path, "rb") as f:
        start = f.read(200)
    if b"<plist" in start or b"<?xml" in start or path.lower().endswith(".xml"):
        return read_xml(path)
    return read_txt(path)


# ---- matching ----------------------------------------------------------------
def norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = JUNK.sub("", s)
    s = FEAT.sub("", s)
    s = s.replace("&", " and ")
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    s = re.sub(r"^the ", "", s.strip())
    return re.sub(r"\s+", " ", s).strip()


def sim(a: str, b: str) -> float:
    a, b = norm(a), norm(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if len(a) > 3 and len(b) > 3 and (a in b or b in a):
        return 0.92
    return difflib.SequenceMatcher(None, a, b).ratio()


class Subsonic:
    def __init__(self, url: str, user: str, password: str):
        self.url, self.user, self.password = url.rstrip("/"), user, password
        self._cache: dict[str, list[dict]] = {}

    def call(self, endpoint: str, params: list[tuple[str, str]] | None = None) -> dict:
        salt = secrets.token_hex(6)
        auth = [("u", self.user), ("t", hashlib.md5((self.password + salt).encode()).hexdigest()),
                ("s", salt), ("v", "1.16.1"), ("c", "itunes-import"), ("f", "json")]
        body = urllib.parse.urlencode(auth + (params or [])).encode()
        req = urllib.request.Request(f"{self.url}/rest/{endpoint}", data=body,
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                data = json.load(r)["subsonic-response"]
        except urllib.error.HTTPError as e:
            sys.exit(f"Navidrome answered HTTP {e.code} for {endpoint}. Is --url right?")
        except urllib.error.URLError as e:
            sys.exit(f"Can't reach Navidrome at {self.url}: {e.reason}")
        if data.get("status") != "ok":
            sys.exit(f"Navidrome said: {data.get('error', {}).get('message', data)}")
        return data

    def search(self, query: str) -> list[dict]:
        if query not in self._cache:
            res = self.call("search3", [("query", query), ("songCount", "30"),
                                        ("artistCount", "0"), ("albumCount", "0")])
            self._cache[query] = res.get("searchResult3", {}).get("song", [])
        return self._cache[query]


def score(want: dict, s: dict) -> float:
    t = sim(want["title"], s.get("title", ""))
    a = sim(want["artist"], s.get("artist", "")) if want["artist"] else 0.7
    b = sim(want["album"], s.get("album", "")) if want["album"] else 0.7
    sc = 0.55 * t + 0.30 * a + 0.15 * b
    if want["seconds"] and s.get("duration"):
        diff = abs(want["seconds"] - float(s["duration"]))
        sc += 0.05 if diff <= 3 else -0.15 if diff > 15 else 0
    return sc


def find(nd: Subsonic, want: dict, threshold: float) -> tuple[dict | None, float]:
    best, best_sc = None, 0.0
    title = norm(want["title"])
    for q in dict.fromkeys(q for q in (title, f"{norm(want['artist'])} {title}".strip(), want["title"]) if q):
        for s in nd.search(q):
            sc = score(want, s)
            if sc > best_sc:
                best, best_sc = s, sc
        if best_sc >= 0.97:
            break
    return (best, best_sc) if best_sc >= threshold else (None, best_sc)


# ---- main ----------------------------------------------------------------------
def import_playlist(nd: Subsonic, name: str, songs: list[dict], a) -> None:
    print(f"\n=== {name}: {len(songs)} songs")
    ids, missing = [], []
    for i, want in enumerate(songs, 1):
        label = f"{want['artist']} - {want['title']}" if want["artist"] else want["title"]
        song, sc = find(nd, want, a.threshold)
        if song and song["id"] not in ids:
            ids.append(song["id"])
            if a.verbose or sc < 0.9:
                print(f"  [{i:3}] ok   {label}  ->  {song.get('artist')} - {song.get('title')}  ({sc:.2f})")
        elif not song:
            missing.append(label + (f"  [{want['album']}]" if want["album"] else ""))
            print(f"  [{i:3}] --   {label}  (not found)")
    print(f"  found {len(ids)} of {len(songs)}")
    safe = re.sub(r'[\\/:*?"<>|]', "_", name)
    if missing:
        with open(f"{safe} - missing.txt", "w", encoding="utf-8") as f:
            f.write("\n".join(missing) + "\n")
        print(f"  missing songs listed in '{safe} - missing.txt'")
    if a.dry_run or not ids:
        return
    target = a.prefix + name
    existing = nd.call("getPlaylists").get("playlists", {}).get("playlist", [])
    match = next((p for p in existing if p["name"] == target and p.get("owner") == nd.user), None)
    params = [("songId", i) for i in ids]
    if match:
        nd.call("createPlaylist", [("playlistId", match["id"])] + params)  # replaces its songs
        pid = match["id"]
        print(f"  updated '{target}' in Navidrome")
    else:
        res = nd.call("createPlaylist", [("name", target)] + params)
        pid = res.get("playlist", {}).get("id") or next(
            p["id"] for p in nd.call("getPlaylists")["playlists"]["playlist"] if p["name"] == target)
        print(f"  created '{target}' in Navidrome")
    if not a.private:
        nd.call("updatePlaylist", [("playlistId", pid), ("public", "true")])


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("files", nargs="+", help="iTunes Library.xml, or exported playlist .txt / .xml files")
    ap.add_argument("--list", action="store_true", help="only list the playlists found in the files")
    ap.add_argument("--playlist", action="append", default=[], help="import this playlist (repeatable)")
    ap.add_argument("--all", action="store_true", help="import every playlist in the files")
    ap.add_argument("--url", default=os.environ.get("NAVIDROME_URL", "http://localhost:4533"))
    ap.add_argument("--user", default=os.environ.get("NAVIDROME_USER"))
    ap.add_argument("--password", default=os.environ.get("NAVIDROME_PASSWORD"),
                    help="or set NAVIDROME_PASSWORD; asked for if missing")
    ap.add_argument("--prefix", default="", help="put this before every playlist name, e.g. 'iTunes - '")
    ap.add_argument("--private", action="store_true", help="don't make them public (the radio user won't see them)")
    ap.add_argument("--threshold", type=float, default=0.78, help="how close a match must be, 0-1")
    ap.add_argument("--dry-run", action="store_true", help="only show what would be matched")
    ap.add_argument("--verbose", action="store_true", help="show every match, not only doubtful ones")
    a = ap.parse_args()

    playlists: dict[str, list[dict]] = {}
    for f in a.files:
        playlists.update(read_any(f))
    if a.list or (not a.playlist and not a.all and len(playlists) > 1):
        print("Playlists found:")
        for n, s in playlists.items():
            print(f"  {n}  ({len(s)} songs)")
        if not a.list:
            print("\nChoose with --playlist \"Name\" (repeatable) or --all")
        return
    chosen = playlists if (a.all or not a.playlist) else {}
    for n in a.playlist:
        hit = next((k for k in playlists if k.lower() == n.lower()), None)
        if not hit:
            sys.exit(f"No playlist called '{n}'. Use --list to see the names.")
        chosen[hit] = playlists[hit]

    if not a.user:
        a.user = input("Navidrome user: ")
    nd = Subsonic(a.url, a.user, a.password or getpass.getpass(f"Navidrome password for {a.user}: "))
    nd.call("ping")
    for name, songs in chosen.items():
        import_playlist(nd, name, songs, a)
    if not a.dry_run and not a.private:
        print("\nThe playlists are public, so the radio can use them, e.g.  source: { playlist: \"%s\" }"
              % (a.prefix + next(iter(chosen))))


if __name__ == "__main__":
    main()
