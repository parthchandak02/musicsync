"""YouTube Music through ytmusicapi. Two ways in:

* Browser headers (recommended): request headers copied from music.youtube.com. Works like the
  signed-in browser; never logged. This is what ytmusicapi's maintainer recommends.
* Google sign-in (OAuth, device code with your own "TVs and Limited Input devices" client): scoped to
  YouTube and revocable, but YouTube Music currently refuses OAuth tokens for many accounts
  ("HTTP 400 Request contains an invalid argument", sigma67/ytmusicapi#813), so it is the second choice.

After connecting, a real library call is made; the result is stored as "ytm_check" and the
Setup page only says Connected when it worked.
"""
from __future__ import annotations

import json
import time

from ytmusicapi import LikeStatus, OAuthCredentials, YTMusic, setup

from . import db

SKIP_PLAYLISTS = {"LM", "SE"}  # Liked Music, Episodes for later


class YTMError(RuntimeError):
    pass


def oauth_creds(con) -> OAuthCredentials:
    c = db.get(con, "ytm_app") or {}
    if not c.get("client_id") or not c.get("client_secret"):
        raise YTMError("Google OAuth client not set")
    return OAuthCredentials(client_id=c["client_id"], client_secret=c["client_secret"])


def start_device_login(con) -> dict:
    code = oauth_creds(con).get_code()
    db.put(con, "ytm_pending", {**code, "started": time.time()})
    return code


def finish_device_login(con) -> bool:
    """Poll once. True when signed in."""
    pend = db.get(con, "ytm_pending")
    if not pend:
        return False
    tok = oauth_creds(con).token_from_code(pend["device_code"])
    if "access_token" not in tok:
        return False
    tok["expires_at"] = int(time.time()) + int(tok.get("expires_in", 3600))
    db.put(con, "ytm_auth", {"kind": "oauth", "token": tok})
    db.delete(con, "ytm_pending")
    return True


def save_browser_headers(con, headers_raw: str) -> None:
    cfg = setup(filepath=None, headers_raw=headers_raw.replace("\r\n", "\n").replace("\r", "\n").strip())
    db.put(con, "ytm_auth", {"kind": "browser", "headers": json.loads(cfg)})


def check(con) -> dict:
    """One read-only library call. Stores and returns {"ok", "error", "at"}."""
    try:
        y = YTM(con)
        y.yt.get_library_playlists(limit=1)
        y.close()
        res = {"ok": True, "error": None, "at": time.time()}
    except Exception as e:  # noqa: BLE001 - shown on Setup
        msg = " ".join(str(e).split())[:200]
        res = {"ok": False, "error": msg, "at": time.time()}
    db.put(con, "ytm_check", res)
    return res


def client(con) -> YTMusic:
    auth = db.get(con, "ytm_auth")
    if not auth:
        raise YTMError("YouTube Music is not connected")
    if auth["kind"] == "browser":
        return YTMusic(auth=auth["headers"])
    yt = YTMusic(auth=dict(auth["token"]), oauth_credentials=oauth_creds(con))
    return yt


def persist_refreshed_token(con, yt: YTMusic) -> None:
    """ytmusicapi refreshes the access token in memory; keep the newest one."""
    auth = db.get(con, "ytm_auth")
    tok = getattr(getattr(yt, "_token", None), "as_dict", None)
    if auth and auth["kind"] == "oauth" and callable(tok):
        d = tok()
        if d.get("access_token") and d.get("access_token") != auth["token"].get("access_token"):
            auth["token"].update(d)
            db.put(con, "ytm_auth", auth)


def norm(t: dict) -> dict | None:
    vid = t.get("videoId")
    if not vid:
        return None
    album = t.get("album") or {}
    thumbs = t.get("thumbnails") or []
    dur = t.get("duration_seconds")
    return {
        "id": vid,
        "title": t.get("title") or "",
        "artists": [a.get("name") for a in (t.get("artists") or []) if a.get("name")],
        "album": album.get("name") if isinstance(album, dict) else None,
        "duration_ms": int(dur * 1000) if dur else None,
        "extra": {k: v for k, v in {
            "video_type": t.get("videoType"),
            "image": thumbs[-1]["url"] if thumbs else None,
            "explicit": t.get("isExplicit"),
        }.items() if v is not None},
    }


class YTM:
    def __init__(self, con):
        self.con = con
        self.yt = client(con)

    def close(self):
        persist_refreshed_token(self.con, self.yt)

    def liked(self):
        data = self.yt.get_liked_songs(limit=None)
        for t in data.get("tracks", []):
            n = norm(t)
            if n:
                yield n

    def playlists(self):
        for p in self.yt.get_library_playlists(limit=None):
            if p.get("playlistId") in SKIP_PLAYLISTS or not p.get("playlistId"):
                continue
            yield p

    def playlist(self, playlist_id):
        p = self.yt.get_playlist(playlist_id, limit=None)
        return p, [n for n in (norm(t) for t in p.get("tracks", [])) if n]

    def history(self):
        return self.yt.get_history()

    def search_songs(self, q: str, limit=10):
        out = []
        for r in self.yt.search(q, filter="songs", limit=limit):
            n = norm(r)
            if n:
                out.append(n)
        return out

    def like(self, video_id):
        self.yt.rate_song(video_id, LikeStatus.LIKE)

    def create_playlist(self, name, description=""):
        pid = self.yt.create_playlist(name, description, privacy_status="PRIVATE")
        if not isinstance(pid, str):
            raise YTMError(f"create_playlist failed: {str(pid)[:200]}")
        return pid

    def add_to_playlist(self, playlist_id, video_ids):
        ids = list(video_ids)
        for i in range(0, len(ids), 50):
            res = self.yt.add_playlist_items(playlist_id, ids[i:i + 50], duplicates=False)
            if isinstance(res, dict) and res.get("status") not in (None, "STATUS_SUCCEEDED"):
                raise YTMError(f"add_playlist_items: {str(res)[:200]}")
