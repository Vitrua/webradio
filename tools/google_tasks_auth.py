#!/usr/bin/env python3
"""One-time login so the radio can read your Google Tasks (read-only).

Run it on a computer with a web browser (not the headless server):

    python google_tasks_auth.py client_secret_XXXX.json

where the JSON is the "Desktop app" OAuth client you download from Google Cloud Console
(see the README). A browser opens, you allow access, and the script prints three lines for ~/traefik/.env.
Only Python's standard library is needed.
"""
from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import secrets
import sys
import threading
import urllib.parse
import urllib.request
import webbrowser

AUTH_URL = os.environ.get("GOOGLE_AUTH_URL", "https://accounts.google.com/o/oauth2/v2/auth")
TOKEN_URL = os.environ.get("GOOGLE_TOKEN_URL", "https://oauth2.googleapis.com/token")
TASKS_URL = os.environ.get("GOOGLE_TASKS_URL", "https://tasks.googleapis.com/tasks/v1")
SCOPE = "https://www.googleapis.com/auth/tasks.readonly"


def load_client(argv: list[str]) -> tuple[str, str]:
    if len(argv) == 2 and argv[1].endswith(".json"):
        data = json.load(open(argv[1], encoding="utf-8"))
        c = data.get("installed") or data.get("web") or data
        return c["client_id"], c["client_secret"]
    if len(argv) == 3:
        return argv[1], argv[2]
    sys.exit(__doc__)


def main() -> None:
    client_id, client_secret = load_client(sys.argv)
    result: dict = {}
    state = secrets.token_urlsafe(16)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if q.get("state", [""])[0] != state:
                self.send_response(400)
                self.end_headers()
                return
            result.update({k: v[0] for k, v in q.items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            msg = "Done! You can close this tab and go back to the terminal." if "code" in result \
                else f"Google said: {result.get('error', 'unknown error')}"
            self.wfile.write(f"<h2 style='font-family:sans-serif'>{msg}</h2>".encode())
            threading.Thread(target=self.server.shutdown, daemon=True).start()

        def log_message(self, *a):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    redirect = f"http://127.0.0.1:{server.server_port}/"
    url = AUTH_URL + "?" + urllib.parse.urlencode({
        "client_id": client_id, "redirect_uri": redirect, "response_type": "code", "scope": SCOPE,
        "access_type": "offline", "prompt": "consent", "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256"})
    print("Opening your browser to sign in to Google. If it doesn't open, paste this address into it:\n")
    print(url + "\n")
    webbrowser.open(url)
    server.serve_forever()

    if "code" not in result:
        sys.exit(f"Login failed: {result.get('error', 'no code received')}")
    body = urllib.parse.urlencode({
        "code": result["code"], "client_id": client_id, "client_secret": client_secret,
        "redirect_uri": redirect, "grant_type": "authorization_code", "code_verifier": verifier}).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(TOKEN_URL, data=body), timeout=30) as r:
            tok = json.load(r)
    except urllib.error.HTTPError as e:
        sys.exit(f"Token exchange failed: {e.read().decode(errors='replace')}")
    refresh = tok.get("refresh_token")
    if not refresh:
        sys.exit("Google didn't return a refresh token. Remove the app's access at "
                 "https://myaccount.google.com/permissions and run this again.")

    # quick check: list the task lists
    req = urllib.request.Request(f"{TASKS_URL}/users/@me/lists",
                                 headers={"Authorization": f"Bearer {tok['access_token']}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            names = [x.get("title") for x in json.load(r).get("items", [])]
        print("Connected. Your task lists:", ", ".join(names) or "(none)")
    except urllib.error.HTTPError as e:
        print(f"Logged in, but reading tasks failed (HTTP {e.code}). Is the Google Tasks API enabled in the project?")

    print("\nAdd these three lines to ~/traefik/.env on the server, then: docker compose up -d radio\n")
    print(f"GOOGLE_TASKS_CLIENT_ID={client_id}")
    print(f"GOOGLE_TASKS_CLIENT_SECRET={client_secret}")
    print(f"GOOGLE_TASKS_REFRESH_TOKEN={refresh}")


if __name__ == "__main__":
    main()
