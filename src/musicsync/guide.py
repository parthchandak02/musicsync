"""The guided setup: which screens there are, which one is next, and errors in plain words.

One task per screen. A screen the app can check (keys saved, signed in) is passed by itself; for the
ones only the person can see (Google's console pages) the furthest screen reached is remembered in
the setting `setup_step`, so setup resumes there on any device."""
from __future__ import annotations

import re

from . import db

# (screen, part): the parts are the three bars at the top
SCREENS = [("welcome", ""), ("spotify-app", "Spotify"), ("spotify-keys", "Spotify"),
           ("google-api", "YouTube Music"), ("google-consent", "YouTube Music"), ("google-publish", "YouTube Music"),
           ("google-client", "YouTube Music"), ("google-code", "YouTube Music"),
           ("first-sync", "First sync"), ("done", "First sync")]
NAMES = [s for s, _ in SCREENS]
PARTS = ["Spotify", "YouTube Music", "First sync"]
SPOTIFY = ("spotify-app", "spotify-keys")
GOOGLE = ("google-api", "google-consent", "google-publish", "google-client", "google-code")


def synced(con) -> bool:
    """A real sync was started at least once (finished or not): setup is over."""
    return bool(con.execute("SELECT 1 FROM sync_runs WHERE kind='sync' AND dry_run=0").fetchone())


def next_screen(con, st: dict) -> str | None:
    """Where setup goes on, or None when it is finished."""
    at = db.get(con, "setup_step")
    if not st["spotify"]:
        return "spotify-keys" if st["spotify_app"] else at if at in SPOTIFY else "welcome"
    if not st["ytm_ok"]:
        if st["ytm"] and api_off((st["ytm_check"] or {}).get("error")):
            return "google-api"
        if st["ytm_app"]:
            return "google-code"
        return at if at in GOOGLE[:4] else "google-api"
    return None if synced(con) else "first-sync"


def allowed(screen: str, st: dict) -> bool:
    """A screen opens only when what it needs is there."""
    if screen == "google-code":
        return st["ytm_app"]
    if screen in ("first-sync", "done"):
        return bool(st["spotify"]) and st["ytm_ok"]
    return True


def progress(screen: str) -> list[dict]:
    """The three bars: each part with how much of it is behind the person (0 to 100)."""
    i = NAMES.index(screen)
    out = []
    for part in PARTS:
        mine = [n for n, (_, p) in enumerate(SCREENS) if p == part]
        done = sum(n < i for n in mine) if screen != "done" else len(mine)
        out.append({"name": part, "now": i in mine, "done": done, "of": len(mine), "step": i - mine[0] + 1 if i in mine else 0})
    return out


def back(screen: str, st: dict) -> str | None:
    """The screen before, skipping a service that is already connected."""
    i = NAMES.index(screen)
    for s in reversed(NAMES[:i]):
        if s in SPOTIFY and st["spotify"] or s in GOOGLE and st["ytm_ok"]:
            continue
        return None if s == "welcome" and st["spotify"] else s
    return None


# --- errors in plain words --------------------------------------------------------------------
def api_off(error: str | None) -> bool:
    return bool(re.search(r"has not been used in project|it is disabled|accessNotConfigured|SERVICE_DISABLED", error or ""))


PLAIN = [
    (r"invalid client type", "This client is the wrong type. Create a new one and choose “TVs and Limited Input devices”."),
    (r"has not been used in project|it is disabled|accessNotConfigured|SERVICE_DISABLED",
     "YouTube Data API v3 is still off in your Google project. Turn it on, wait a minute, then test again."),
    (r"client secret is invalid", "That secret doesn’t match. Google won’t show it again, so create a new client and paste both values from its window."),
    (r"invalid client secret|unauthorized.*secret|secret.*(wrong|mismatch)", "The secret doesn’t belong to this Client ID. Copy both again."),
    (r"oauth client was not found|invalid_client|invalid client", "Those keys weren’t recognised. Copy the Client ID and the secret again, from the same app."),
    (r"not registered in the developer dashboard|user not registered|user may not be registered",
     "This Spotify account isn’t on your app’s list. Sign in with the account that made the app, or add this one under User Management."),
    (r"premium", "Spotify needs Premium on the account that made the app."),
    (r"invalid_grant|refresh token (revoked|expired)|token has been (expired|revoked)", "The sign-in ran out. Sign in again and syncing goes on."),
    (r"access_denied", "Access wasn’t allowed. Try again and choose Agree."),
    (r"redirect", "The Redirect URI in your Spotify app doesn’t match. Copy it again from the step before."),
    (r"app restarted during", "Music sync was restarted in the middle of it. Start it again."),
    (r"timed? ?out|connection|name or service not known|network", "The service couldn’t be reached. Check the connection and try again."),
]


def plain(error: str | None) -> str:
    """One sentence that says what to do; '' when there is nothing better than the raw text."""
    for pattern, words in PLAIN:
        if re.search(pattern, error or "", re.I):
            return words
    return ""


def fix(error: str | None) -> dict | None:
    """The button that solves a failed sync, when trying again alone would not."""
    e = error or ""
    yt = "ytm" in e.lower().split(":")[0] or "youtube" in e.lower()
    if api_off(e):
        return {"text": "Turn on YouTube", "to": "/setup/google-api"}
    if re.search(r"premium", e, re.I):
        return {"text": "Check your Spotify plan", "to": "https://www.spotify.com/account/overview/"}
    if re.search(r"invalid_grant|refresh token (revoked|expired)|token has been (expired|revoked)|not connected|sign.?in", e, re.I):
        return {"text": "Sign in to YouTube Music", "to": "/settings#google"} if yt else {"text": "Sign in to Spotify", "to": "/auth/spotify"}
    if re.search(r"invalid_client|invalid client|client secret", e, re.I):
        return {"text": "Check your keys", "to": "/setup/google-client" if yt else "/setup/spotify-keys"}
    return None


def looks_wrong(service: str, client_id: str, secret: str) -> str:
    """What can be told from the pasted text alone, before asking the service."""
    if not client_id or not secret:
        return "Paste both the Client ID and the secret."
    if client_id == secret:
        return "You pasted the same text twice. The second box needs the secret."
    if service == "google":
        if client_id.startswith("GOCSPX-") or secret.endswith(".apps.googleusercontent.com"):
            return "These two are swapped. The Client ID ends in .apps.googleusercontent.com."
        if not client_id.endswith(".apps.googleusercontent.com"):
            return "That isn’t a Google Client ID. It ends in .apps.googleusercontent.com."
    return ""
