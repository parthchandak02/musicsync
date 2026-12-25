"""Small Spotify Web API client (Authorization Code flow, refresh token kept server-side).

Written for the 2026 API: playlist contents at /playlists/{id}/items (each entry's track under
`item`, older `track` as fallback), library writes through PUT /me/library?uris=... (max 40),
new playlists through POST /me/playlists, search limit max 10."""
from __future__ import annotations

import base64
import json
import time
from urllib.parse import urlencode

import httpx

from . import db

AUTH_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
API = "https://api.spotify.com/v1"
SCOPES = " ".join([
    "playlist-read-private", "playlist-read-collaborative", "playlist-modify-private", "playlist-modify-public",
    "user-library-read", "user-library-modify", "user-read-recently-played", "user-top-read", "user-read-private",
    # playback, for the Claude connector (now playing, play, pause, next, queue)
    "user-read-playback-state", "user-modify-playback-state", "user-read-currently-playing",
])
PLAYBACK_SCOPES = {"user-read-playback-state", "user-modify-playback-state", "user-read-currently-playing"}


def has_scopes(con, needed) -> bool:
    """The saved sign-in covers these scopes (an older one has to be renewed on Setup)."""
    tok = db.get(con, "spotify_token") or {}
    return set(needed) <= set((tok.get("scope") or "").split())


class SpotifyError(RuntimeError):
    pass


class RateLimited(SpotifyError):
    def __init__(self, msg, wait):
        super().__init__(msg)
        self.wait = wait


SEARCH_GAP = 1.5   # seconds between searches
# Development Mode apps get a search quota shared by every app of the developer account. Measured
# Dec 2026: about 575 searches, then 429 reason=QUOTA_EXCEEDED with Retry-After running to 24 hours
# after the first search of that window (no extra penalty). Used for the estimate on Home.
SEARCHES_PER_DAY = 575


def creds(con):
    c = db.get(con, "spotify_app") or {}
    return c.get("client_id"), c.get("client_secret")


def authorize_url(con, redirect_uri: str, state: str) -> str:
    cid, _ = creds(con)
    return AUTH_URL + "?" + urlencode({"client_id": cid, "response_type": "code", "redirect_uri": redirect_uri,
                                       "scope": SCOPES, "state": state, "show_dialog": "true"})


def _token_request(con, data: dict) -> dict:
    cid, secret = creds(con)
    basic = base64.b64encode(f"{cid}:{secret}".encode()).decode()
    r = httpx.post(TOKEN_URL, data=data, headers={"Authorization": f"Basic {basic}"}, timeout=30)
    if r.status_code != 200:
        raise SpotifyError(f"token request failed: {r.status_code} {r.text[:200]}")
    return r.json()


def keys_error(client_id: str, secret: str) -> str | None:
    """Ask Spotify whether this ID and secret belong together (no sign-in needed). None when they do,
    or when Spotify could not be asked: the sign-in that follows finds out."""
    basic = base64.b64encode(f"{client_id}:{secret}".encode()).decode()
    try:
        r = httpx.post(TOKEN_URL, data={"grant_type": "client_credentials"}, headers={"Authorization": f"Basic {basic}"}, timeout=15)
    except httpx.HTTPError:
        return None
    if r.status_code not in (400, 401):
        return None
    try:
        return r.json().get("error_description") or r.json().get("error") or "invalid_client"
    except ValueError:
        return "invalid_client"


def exchange_code(con, code: str, redirect_uri: str) -> None:
    tok = _token_request(con, {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri})
    tok["expires_at"] = time.time() + tok.get("expires_in", 3600) - 60
    db.put(con, "spotify_token", tok)
    me = Spotify(con).get("/me")
    db.put(con, "spotify_user", {"id": me["id"], "name": me.get("display_name") or me["id"]})


class Spotify:
    def __init__(self, con):
        self.con = con
        self.http = httpx.Client(base_url=API, timeout=30)

    def _access_token(self) -> str:
        tok = db.get(self.con, "spotify_token")
        if not tok:
            raise SpotifyError("Spotify is not connected")
        if time.time() >= tok.get("expires_at", 0):
            new = _token_request(self.con, {"grant_type": "refresh_token", "refresh_token": tok["refresh_token"]})
            tok.update(new)  # a new refresh_token may or may not come back
            tok["expires_at"] = time.time() + new.get("expires_in", 3600) - 60
            db.put(self.con, "spotify_token", tok)
        return tok["access_token"]

    patient = True   # False (a page someone is waiting for): fail at once instead of sleeping and retrying

    def request(self, method: str, path: str, **kw):
        for attempt in range(6):
            r = self.http.request(method, path, headers={"Authorization": f"Bearer {self._access_token()}"}, **kw)
            if r.status_code == 429:
                wait = int(r.headers.get("Retry-After", "2") or 2)
                if wait > 120 or not self.patient:  # a long pause (it can be a day): stop asking, carry on tomorrow
                    if path == "/search":
                        db.put(self.con, "spotify_search_wait", time.time() + wait)
                    raise RateLimited(f"{method} {path}: Spotify asked to wait " + (f"{wait // 3600}h {wait % 3600 // 60}m" if wait >= 60 else f"{wait}s"), wait)
                time.sleep(wait + 1)
                continue
            if r.status_code >= 500 and attempt < 3 and self.patient:
                time.sleep(2 * (attempt + 1))
                continue
            if r.status_code >= 400:
                raise SpotifyError(f"{method} {path}: {r.status_code} {r.text[:300]}")
            return r.json() if r.content and r.headers.get("content-type", "").startswith("application/json") else None
        raise RateLimited(f"{method} {path}: rate limited", 60)

    def get(self, path, **params):
        return self.request("GET", path, params=params or None)

    def pages(self, path, **params):
        data = self.get(path, **params)
        while True:
            yield from data.get("items", [])
            nxt = data.get("next")
            if not nxt:
                return
            data = self.request("GET", nxt.replace(API, ""))

    # --- reads -------------------------------------------------------------------------------
    def me(self):
        return self.get("/me")

    def saved_tracks(self):
        for it in self.pages("/me/tracks", limit=50):
            t = it.get("track") or it.get("item")
            if t and t.get("id"):
                yield norm(t), it.get("added_at")

    # Playlist reads count against Spotify's Development Mode quota too, so a playlist is only read
    # again when its snapshot_id changed, and when the quota is used up the last copy is used.
    stale = False   # this run uses a saved copy of your playlists (Spotify's quota was used up)

    def playlists(self):
        try:
            lists = list(self.pages("/me/playlists", limit=50))
        except RateLimited:
            saved = db.get(self.con, "spotify_playlists")
            if not saved:
                raise
            self.stale = True
            self._snap = {}
            return saved["lists"]
        keep = ("id", "name", "owner", "snapshot_id", "items", "tracks")
        db.put(self.con, "spotify_playlists", {"at": time.time(), "lists": [
            {k: ({"id": (p.get("owner") or {}).get("id")} if k == "owner" else p.get(k)) for k in keep} for p in lists]})
        self._snap = {p["id"]: p.get("snapshot_id") for p in lists}
        return lists

    def playlist_tracks(self, playlist_id):
        key = f"spotify_playlist:{playlist_id}"
        saved = db.get(self.con, key)
        snap = getattr(self, "_snap", {}).get(playlist_id)
        if saved and (self.stale or (snap and saved.get("snapshot_id") == snap)):
            out = [db.track(self.con, "spotify", i) for i in saved["ids"]]
            if all(out):
                return out
        try:
            out, added = [], {}
            for it in self.pages(f"/playlists/{playlist_id}/items", limit=100, additional_types="track"):
                t = it.get("item") or it.get("track")
                if t and t.get("id") and t.get("type", "track") == "track" and not it.get("is_local"):
                    out.append(norm(t))
                    if it.get("added_at"):
                        added.setdefault(t["id"], it["added_at"])
        except RateLimited:
            if not saved:
                raise
            self.stale = True
            return [t for t in (db.track(self.con, "spotify", i) for i in saved["ids"]) if t]
        for t in out:
            db.upsert_track(self.con, "spotify", t)
        db.put(self.con, key, {"snapshot_id": snap, "ids": [t["id"] for t in out], "added": added})
        return out

    def added_at(self, playlist_id) -> dict[str, str]:
        """{song: when it was added} from the last read of this playlist (ISO times, so they sort)."""
        return (db.get(self.con, f"spotify_playlist:{playlist_id}") or {}).get("added") or {}

    def recently_played(self, after_ms: int | None = None):
        params = {"limit": 50}
        if after_ms:
            params["after"] = after_ms
        return self.get("/me/player/recently-played", **params).get("items", [])

    def top(self, kind: str, time_range: str, limit=50):
        return self.get(f"/me/top/{kind}", time_range=time_range, limit=limit).get("items", [])

    def local_candidates(self, src: dict) -> list[dict]:
        """Spotify songs already known here (your library, playlists, earlier search results) that
        share an artist or the title with src. Free: no search."""
        from . import matching
        if getattr(self, "_index", None) is None:
            self._index = {}
            for r in self.con.execute("SELECT service_id, title, artists, duration_ms FROM tracks WHERE service='spotify'"):
                t = {"id": r["service_id"], "title": r["title"] or "", "duration_ms": r["duration_ms"],
                     "artists": json.loads(r["artists"]) if isinstance(r["artists"], str) else (r["artists"] or [])}
                for k in list(matching._artists(t["artists"])) + [matching.clean(t["title"])]:
                    if k:
                        self._index.setdefault(k, {})[t["id"]] = t
        cands = {}
        for k in list(matching._artists(src["artists"])) + [matching.clean(src["title"])]:
            cands.update(self._index.get(k, {}))
        return list(cands.values())

    def search_tracks(self, q: str, limit=10):
        until = db.get(self.con, "spotify_search_wait") or 0
        if until > time.time():
            raise RateLimited("Spotify search is paused", int(until - time.time()))
        gap = SEARCH_GAP - (time.time() - getattr(self, "_last_search", 0))
        if gap > 0:
            time.sleep(gap)
        self._last_search = time.time()
        data = self.get("/search", q=q, type="track", limit=limit)
        return [norm(t) for t in data.get("tracks", {}).get("items", []) if t and t.get("id")]

    # --- writes ------------------------------------------------------------------------------
    def save_tracks(self, ids):
        ids = list(ids)
        for i in range(0, len(ids), 40):
            uris = ",".join(f"spotify:track:{x}" for x in ids[i:i + 40])
            self.request("PUT", "/me/library", params={"uris": uris})

    def unsave_tracks(self, ids):
        ids = list(ids)
        for i in range(0, len(ids), 40):
            uris = ",".join(f"spotify:track:{x}" for x in ids[i:i + 40])
            self.request("DELETE", "/me/library", params={"uris": uris})

    def remove_from_playlist(self, playlist_id, ids):
        ids = list(ids)
        for i in range(0, len(ids), 100):
            self.request("DELETE", f"/playlists/{playlist_id}/items",
                         json={"items": [{"uri": f"spotify:track:{x}"} for x in ids[i:i + 100]]})

    def track(self, track_id) -> dict:
        return norm(self.get(f"/tracks/{track_id}"))

    def create_playlist(self, name, description=""):
        return self.request("POST", "/me/playlists", json={"name": name, "public": False, "description": description})

    def add_to_playlist(self, playlist_id, ids):
        """Songs added in one request all get the same "date added", so sorting a playlist by recently
        added could not tell them apart: up to ONE_BY_ONE songs go in one at a time."""
        ids = list(ids)
        if 1 < len(ids) <= ONE_BY_ONE:
            for n, x in enumerate(ids):
                if n:
                    time.sleep(ADD_GAP)
                self.request("POST", f"/playlists/{playlist_id}/items", json={"uris": [f"spotify:track:{x}"]})
            return
        for i in range(0, len(ids), 100):
            self.request("POST", f"/playlists/{playlist_id}/items",
                         json={"uris": [f"spotify:track:{x}" for x in ids[i:i + 100]]})


ONE_BY_ONE = 100   # songs per playlist and run; more than that go in batches of 100
ADD_GAP = 1.1      # seconds: Spotify keeps "date added" in whole seconds


def norm(t: dict) -> dict:
    album = t.get("album") or {}
    imgs = album.get("images") or []
    return {
        "id": t["id"],
        "title": t.get("name") or "",
        "artists": db.uniq(a.get("name") for a in t.get("artists", [])),
        "album": album.get("name"),
        "duration_ms": t.get("duration_ms"),
        "isrc": (t.get("external_ids") or {}).get("isrc"),
        "extra": {k: v for k, v in {
            "explicit": t.get("explicit"),
            "image": imgs[0]["url"] if imgs else None,
            "release_date": album.get("release_date"),
            "artist_ids": [a.get("id") for a in t.get("artists", [])],
        }.items() if v is not None},
    }
