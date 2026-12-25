"""YouTube Music through the official YouTube Data API v3.

YouTube Music has no public API of its own, but its library lives in ordinary YouTube objects:
liked songs are the "LM" playlist (and liking a video is videos.rate), and YouTube Music playlists
are YouTube playlists. So the sync uses the official API with your own Google sign-in (device
code, "TVs and Limited Input devices" client, scope youtube). It is reliable and revocable.

The catch is the daily quota of 10,000 units (resets at midnight Pacific): a list call costs 1, a
like, a playlist insert or a new playlist 50, a search 100. Every call is counted in "ytm_quota";
the sync stops at STOP_AT and the rest continues the next day.

To keep searches rare, a Spotify song is first matched against your own YouTube Music library
(liked songs and every playlist, already loaded). Only songs not in it need a search.

Browser headers copied from music.youtube.com are an optional extra (ytmusicapi, unofficial):
used for listening history on the stats page, and for free searches when they work. The daily
sync never needs them.
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx

from . import db, matching

API = "https://www.googleapis.com/youtube/v3/"
TOKEN_URL = "https://oauth2.googleapis.com/token"
DAILY = 10_000
STOP_AT = 9_000          # leave room for retries and the plays job
LIST, WRITE, SEARCH = 1, 50, 100
ONE_BY_ONE = 400         # songs per playlist and run that are added one at a time
LIKED = "LM"             # Liked Music


class YTMError(RuntimeError):
    pass


class PartialAdd(Exception):
    """add_many stopped after this many songs went in."""

    def __init__(self, done: int):
        super().__init__(f"{done} added")
        self.done = done


class IncompleteRead(YTMError):
    """The relay returned only part of the library."""


class QuotaOut(YTMError):
    """The daily YouTube quota (our safety margin) is used up."""


class SearchSkipped(QuotaOut):
    """This pass does not spend searches (a preview, or the writes-first pass)."""


# --- quota ------------------------------------------------------------------------------------
def _quota_day() -> str:
    return datetime.now(ZoneInfo("America/Los_Angeles")).date().isoformat()


def quota(con) -> dict:
    q = db.get(con, "ytm_quota") or {}
    if q.get("day") != _quota_day():
        q = {"day": _quota_day(), "used": 0}
    return q


def quota_left(con) -> int:
    return max(0, STOP_AT - quota(con)["used"])


_SPENT = 0   # units spent by this process; a run's own use is a difference of two readings


def spent() -> int:
    return _SPENT


def _spend(con, units: int) -> None:
    global _SPENT
    _SPENT += units
    q = quota(con)
    q["used"] += units
    db.put(con, "ytm_quota", q)


# --- Google sign-in (device code) -------------------------------------------------------------
def _app(con) -> dict:
    c = db.get(con, "ytm_app") or {}
    if not c.get("client_id") or not c.get("client_secret"):
        raise YTMError("Google OAuth client not set")
    return c


def start_device_login(con) -> dict:
    c = _app(con)
    r = httpx.post("https://oauth2.googleapis.com/device/code", timeout=20,
                   data={"client_id": c["client_id"], "scope": "https://www.googleapis.com/auth/youtube"})
    if r.status_code != 200:
        raise YTMError(f"Google refused the client: {r.json().get('error_description') or r.text[:200]}")
    code = r.json()
    db.put(con, "ytm_pending", {**code, "started": time.time()})
    return code


def finish_device_login(con) -> bool:
    """Poll once. True when signed in."""
    pend = db.get(con, "ytm_pending")
    if not pend:
        return False
    c = _app(con)
    r = httpx.post(TOKEN_URL, timeout=20, data={
        "client_id": c["client_id"], "client_secret": c["client_secret"], "device_code": pend["device_code"],
        "grant_type": "urn:ietf:params:oauth:grant-type:device_code"})
    tok = r.json()
    if "access_token" not in tok:   # why not yet, for the setup page: authorization_pending, expired_token, ...
        db.put(con, "ytm_pending", {**pend, "error": tok.get("error"), "error_text": tok.get("error_description")})
        return False
    tok["expires_at"] = int(time.time()) + int(tok.get("expires_in", 3600))
    db.put(con, "ytm_auth", {"kind": "oauth", "token": tok})
    db.delete(con, "ytm_pending")
    return True


def _token(con, force=False) -> str:
    auth = db.get(con, "ytm_auth")
    if not auth or auth.get("kind") != "oauth":
        raise YTMError("YouTube Music is not connected")
    tok = auth["token"]
    if force or tok.get("expires_at", 0) < time.time() + 60:
        c = _app(con)
        r = httpx.post(TOKEN_URL, timeout=20, data={
            "client_id": c["client_id"], "client_secret": c["client_secret"],
            "refresh_token": tok["refresh_token"], "grant_type": "refresh_token"})
        if r.status_code != 200:
            raise YTMError(f"Google sign-in expired or was revoked ({r.json().get('error', r.status_code)}); sign in again")
        d = r.json()
        tok.update(access_token=d["access_token"], expires_at=int(time.time()) + int(d.get("expires_in", 3600)))
        db.put(con, "ytm_auth", auth)
    return tok["access_token"]


def check(con) -> dict:
    """One read-only Data API call (1 unit). Stores and returns {"ok", "error", "at"}."""
    try:
        api = DataAPI(con)
        try:
            api.call("GET", "channels", LIST, {"part": "id", "mine": "true"})
        finally:
            api.close()
        res = {"ok": True, "error": None, "at": time.time()}
    except Exception as e:  # noqa: BLE001 - shown on Setup
        res = {"ok": False, "error": " ".join(str(e).split())[:200], "at": time.time()}
    db.put(con, "ytm_check", res)
    return res


class DataAPI:
    def __init__(self, con):
        self.con = con
        self.http = httpx.Client(timeout=30)

    def close(self):
        self.http.close()

    def call(self, method, path, cost, params=None, body=None):
        if quota(self.con)["used"] + cost > STOP_AT:
            raise QuotaOut("YouTube daily limit reached")
        _spend(self.con, cost)
        force = False
        for attempt in range(3):
            r = self.http.request(method, API + path, params=params, json=body,
                                  headers={"Authorization": "Bearer " + _token(self.con, force)})
            if r.status_code == 401 and not force:
                force = True
                continue
            if r.status_code in (500, 503) and attempt < 2:
                time.sleep(2 + attempt * 3)
                continue
            break
        if r.status_code >= 400:
            try:
                err = r.json()["error"]
                reason = (err.get("errors") or [{}])[0].get("reason", "")
                msg = err.get("message", "")
            except Exception:  # noqa: BLE001
                reason, msg = "", r.text[:200]
            if reason in ("quotaExceeded", "dailyLimitExceeded"):
                q = quota(self.con)
                q["used"] = max(q["used"], DAILY)
                db.put(self.con, "ytm_quota", q)
                raise QuotaOut("YouTube daily limit reached")
            raise YTMError(f"YouTube API {r.status_code} {reason}: {re.sub(r'<[^>]+>', '', msg)[:200]}")
        return r.json() if r.content else {}

    def pages(self, path, params):
        params = {**params, "maxResults": 50}
        while True:
            j = self.call("GET", path, LIST, params)
            yield from j.get("items", [])
            if not j.get("nextPageToken"):
                return
            params["pageToken"] = j["nextPageToken"]


# --- turning a YouTube video into a song ------------------------------------------------------
_DUR = re.compile(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?")
_SUFFIX = re.compile(r"(\d{4}\s+)?(remaster\w*|version|edit|live|mono|stereo|radio|single|from|extended)\b", re.I)   # "Song - Live", not "Artist - Song"
_CHANNEL_NOISE = re.compile(r"\s*-\s*Topic$|VEVO$|\s+Official$", re.I)


def _duration_ms(iso: str | None) -> int | None:
    m = _DUR.fullmatch(iso or "")
    if not m or not any(m.groups()):
        return None
    d, h, mi, s = (int(x or 0) for x in m.groups())
    return ((d * 24 + h) * 3600 + mi * 60 + s) * 1000


def from_video(v: dict) -> dict:
    """Songs uploaded by labels ("Provided to YouTube by …") carry title, artists and album in the
    description; for music videos the artist is the channel or the part before " - "."""
    sn = v.get("snippet") or {}
    title = sn.get("title") or ""
    channel = _CHANNEL_NOISE.sub("", sn.get("channelTitle") or "").strip()
    desc = sn.get("description") or ""
    artists, album, kind = [], None, "video"
    if desc.startswith("Provided to YouTube by"):
        parts = [p.strip() for p in desc.split("\n\n")]
        if len(parts) > 1 and " · " in parts[1]:
            bits = [b.strip() for b in parts[1].split(" · ")]
            title, artists = bits[0] or title, [b for b in bits[1:] if b]
        if len(parts) > 2 and parts[2] and not parts[2].startswith(("℗", "©", "Released on")):
            album = parts[2]
        kind = "song"
    if not artists:
        left, sep, right = title.partition(" - ")
        if sep and right.strip() and not _SUFFIX.match(right.strip()):
            artists = [left.strip()] + ([channel] if channel and matching.clean(channel) != matching.clean(left) else [])
            title = right.strip()
        else:
            artists = [channel] if channel else []
    thumbs = sn.get("thumbnails") or {}
    img = (thumbs.get("high") or thumbs.get("medium") or thumbs.get("default") or {}).get("url")
    return {
        "id": v["id"],
        "title": title,
        "artists": db.uniq(artists),
        "album": album,
        "duration_ms": _duration_ms((v.get("contentDetails") or {}).get("duration")),
        "extra": {k: x for k, x in {"video_type": kind, "image": img}.items() if x},
    }


def _uniq_songs(tracks) -> list[dict]:
    seen, out = set(), []
    for t in tracks:
        n = norm(t)
        if n and n["id"] not in seen:
            seen.add(n["id"])
            out.append(n)
    return out


def _merge(*lists) -> list[dict]:
    seen, out = set(), []
    for lst in lists:
        for t in lst:
            if t["id"] not in seen:
                seen.add(t["id"])
                out.append(t)
    return out


def norm(t: dict) -> dict | None:
    """A ytmusicapi result (browser headers) as a song."""
    vid = t.get("videoId")
    if not vid:
        return None
    album = t.get("album") or {}
    dur = t.get("duration_seconds")
    thumbs = [x for x in (t.get("thumbnails") or []) if isinstance(x, dict) and str(x.get("url", "")).startswith("https://")]
    img = max(thumbs, key=lambda x: x.get("width") or 0)["url"] if thumbs else None
    return {"id": vid, "title": t.get("title") or "",
            "artists": db.uniq(a.get("name") for a in (t.get("artists") or [])),
            "album": album.get("name") if isinstance(album, dict) else None,
            "duration_ms": int(dur * 1000) if dur else None,
            "extra": {k: x for k, x in {"video_type": t.get("videoType"), "image": img}.items() if x}}


# --- optional browser headers -----------------------------------------------------------------
def save_browser_headers(con, headers_raw: str) -> None:
    from ytmusicapi import setup
    cfg = setup(filepath=None, headers_raw=headers_raw.replace("\r\n", "\n").replace("\r", "\n").strip())
    db.put(con, "ytm_headers", json.loads(cfg))


def headers_client(con):
    """ytmusicapi signed in: through the home relay's sign-in when there is one, else with
    browser headers pasted in Setup (used from this server directly)."""
    from ytmusicapi import YTMusic

    from . import relay
    if relay.configured() and relay.signed_in(con):
        return YTMusic(auth=dict(relay.RELAY_AUTH), requests_session=relay.session(signed_in=True))
    h = db.get(con, "ytm_headers")
    if not h:
        return None
    return YTMusic(auth=h)


def can_read_history(con) -> bool:
    """Signed in as a browser: through the home relay, or with headers pasted in Setup."""
    from . import relay
    return bool(db.get(con, "ytm_headers")) or (relay.configured() and relay.signed_in(con))


def read_history(con) -> list[dict]:
    """The YouTube Music history, newest first. YouTube groups it by day ("Today"), so it is told
    the app's time zone: otherwise late plays could land on the wrong day, or on two."""
    from datetime import datetime

    from . import config
    c = headers_client(con)
    if not c:
        return []
    client = (getattr(c, "context", None) or {}).get("context", {}).get("client")
    if client is not None:
        client.update(timeZone=config.TZ_NAME, utcOffsetMinutes=int(datetime.now(config.TZ).utcoffset().total_seconds() // 60))
    return c.get_history()


def headers_ok(con) -> bool:
    chk = db.get(con, "ytm_headers_check") or {}
    return bool(db.get(con, "ytm_headers")) and bool(chk.get("ok")) and not chk.get("expired")


def search_client(con):
    """Free YouTube Music search: signed in through the relay if possible, else signed out
    through the relay, else with pasted headers."""
    from . import relay
    if relay.configured():
        if relay.signed_in(con):
            return headers_client(con)
        from ytmusicapi import YTMusic
        return YTMusic(requests_session=relay.session())
    if headers_ok(con):
        return headers_client(con)
    return None


def check_headers(con) -> dict:
    try:
        headers_client(con).get_history()
        res = {"ok": True, "error": None, "at": time.time()}
    except Exception as e:  # noqa: BLE001
        res = {"ok": False, "error": " ".join(str(e).split())[:200], "at": time.time()}
    db.put(con, "ytm_headers_check", res)
    return res


def migrate_settings(con) -> None:
    """Earlier versions kept browser headers in ytm_auth."""
    auth = db.get(con, "ytm_auth")
    if auth and auth.get("kind") == "browser":
        db.put(con, "ytm_headers", auth["headers"])
        db.delete(con, "ytm_auth")
        db.delete(con, "ytm_check")


# --- the library ------------------------------------------------------------------------------
def _tracks_from_db(con, ids):
    out = []
    for vid in ids:
        t = db.track(con, "ytm", vid)
        if t:
            out.append({k: t[k] for k in ("id", "title", "artists", "album", "duration_ms")})
    return out


def library_from_db(con) -> dict | None:
    """A saved library rebuilt from what earlier syncs stored (likes, playlists, snapshots)."""
    lists = [{"playlistId": r["service_id"], "title": r["name"], "owned": True}
             for r in con.execute("SELECT service_id, name FROM playlists WHERE service='ytm' AND owned=1")]
    if not lists:
        return None
    items = {LIKED: [r["track_id"] for r in con.execute(
        "SELECT track_id FROM likes WHERE service='ytm' AND removed_at IS NULL ORDER BY first_seen DESC")]}
    for p in lists:
        r = con.execute("SELECT items FROM playlist_snapshots WHERE service='ytm' AND playlist_id=? ORDER BY taken DESC LIMIT 1",
                        (p["playlistId"],)).fetchone()
        items[p["playlistId"]] = json.loads(r["items"]) if r else []
    at = con.execute("SELECT MAX(last_seen) FROM playlists WHERE service='ytm'").fetchone()[0] or time.time()
    return {"at": at, "cost": 150, "lists": lists, "items": items}



def _relay_problem(e: Exception) -> bool:
    """The relay or its sign-in failed, not just this one request."""
    from . import relay
    return isinstance(e, relay.RelayError) or (isinstance(e, KeyError) and "signInEndpoint" in str(e))


def _patiently(fn):
    """Run one relay request; an odd answer from YouTube is tried again after a moment."""
    for wait in (2, 5, None):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            if wait is None or _relay_problem(e):
                raise
            time.sleep(wait)


class YTM:
    """Your YouTube Music library through the Data API. Reads are cached for the run, so the
    whole library (likes + playlists) is loaded once and also used for local matching."""

    def __init__(self, con, allow_search=True):
        self.con = con
        self.api = DataAPI(con)
        self.allow_search = allow_search      # previews never spend 100-unit searches
        self.preview = False                  # set by run_sync for dry runs: no searches at all
        self._items: dict[str, list[dict]] = {}
        self._raw: dict[str, set[str]] = {}
        self._lists: list[dict] | None = None
        self._index = None
        self._hdr = None
        self._hdr_tried = False
        self._inner = None          # signed-in ytmusicapi through the relay: writes with no quota
        self._inner_tried = False
        self._retry_at = 0.0     # relay offline: try it again from this time (same run)
        self.notes: list[str] = []  # why free writes / searches stopped, for the run summary
        self.liked_before = None   # likes this same route saw last time (see _note_likes)
        self.stale_at = None   # set when the library comes from the last saved read, not YouTube

    def close(self):
        self.api.close()

    def _details(self, ids: list[str]) -> list[dict]:
        """Songs for video ids, from the local cache where known (videos.list costs 1 per 50)."""
        known, missing = {}, []
        for vid in ids:
            t = db.track(self.con, "ytm", vid)
            if t and t.get("duration_ms") and t.get("artists"):
                known[vid] = {k: t[k] for k in ("id", "title", "artists", "album", "duration_ms")}
            else:
                missing.append(vid)
        for i in range(0, len(missing), 50):
            j = self.api.call("GET", "videos", LIST, {"part": "snippet,contentDetails", "id": ",".join(missing[i:i + 50]),
                                                      "maxResults": 50})
            for v in j.get("items", []):
                t = from_video(v)
                db.upsert_track(self.con, "ytm", t)
                known[v["id"]] = t
        self.con.commit()
        return [known[v] for v in ids if v in known]   # deleted / private videos drop out

    def _playlist_ids(self, pid) -> list[str]:
        seen, out = set(), []
        for it in self.api.pages("playlistItems", {"part": "contentDetails", "playlistId": pid}):
            vid = (it.get("contentDetails") or {}).get("videoId")
            if vid and vid not in seen:
                seen.add(vid)
                out.append(vid)
        return out

    def added_at(self, pid) -> dict[str, str]:
        """{video: when it was added}. Only the official API tells (1 unit per 50 songs). The playlist's
        own order does not: many playlists put new songs on top. Empty when it can't be read."""
        try:
            return {it["contentDetails"]["videoId"]: it["snippet"]["publishedAt"]
                    for it in self.api.pages("playlistItems", {"part": "snippet,contentDetails", "playlistId": pid})}
        except (YTMError, KeyError, httpx.HTTPError):
            return {}

    def present(self, pid) -> set[str]:
        """Every video id in a playlist as read this run, including deleted or private videos
        that have no details (adding one of those again only gets 'already exists')."""
        return self._raw.get(pid, set())

    def items(self, pid) -> list[dict]:
        if pid not in self._items:
            ids = self._playlist_ids(pid)
            self._raw[pid] = set(ids)
            self._items[pid] = self._details(ids)
            self._index = None
        return self._items[pid]

    def liked(self):
        return list(self.items(LIKED))   # newest first, like Spotify

    def playlists(self):
        if self._lists is None:
            self._lists = [{"playlistId": p["id"], "title": p["snippet"]["title"], "owned": True}
                           for p in self.api.pages("playlists", {"part": "snippet", "mine": "true"})]
        return self._lists

    def playlist(self, playlist_id):
        meta = next((p for p in self.playlists() if p["playlistId"] == playlist_id), {"owned": True})
        return meta, self.items(playlist_id)

    def load_library(self, fresh=False):
        """Read likes and every playlist. Saved as "ytm_library" so that, when today's allowance
        is used up, previews and Spotify-side changes still work from the last read (stale_at)."""
        if fresh:
            self._items, self._lists, self._index = {}, None, None
        saved = db.get(self.con, "ytm_library")
        before = quota(self.con)["used"]
        if self._load_via_relay():   # signed in on the home relay: free
            return
        if saved and quota_left(self.con) < saved.get("cost", 150) + 20:
            return self._use_saved(saved)
        try:
            self.liked()
            for p in self.playlists():
                self.items(p["playlistId"])
        except QuotaOut:
            saved = saved or library_from_db(self.con)
            if not saved:
                raise
            return self._use_saved(saved)
        self.stale_at = None
        self._note_likes("api")
        db.put(self.con, "ytm_library", {"at": time.time(), "cost": quota(self.con)["used"] - before, "lists": self._lists,
                                         "items": {pid: [t["id"] for t in items] for pid, items in self._items.items()}})

    def _load_via_relay(self) -> bool:
        """Read likes and your own playlists through the home relay (no allowance used)."""
        if not self.free_writes:
            return False
        try:
            inner = self._inner
            liked = _patiently(lambda: inner.get_liked_songs(limit=None)).get("tracks") or []
            lists, items, raw = [], {}, {}
            for p in _patiently(lambda: inner.get_library_playlists(limit=None)):
                pid = p.get("playlistId") or ""
                if not pid.startswith(("PL", "VLPL")):   # Liked Music, Episodes for later and the like
                    continue
                pid = pid.removeprefix("VL")
                pl = _patiently(lambda: inner.get_playlist(pid, limit=None))
                if not pl.get("owned"):
                    continue
                tracks = pl.get("tracks") or []
                raw[pid] = {t["videoId"] for t in tracks if t.get("videoId")}
                items[pid] = _uniq_songs(tracks)
                lists.append({"playlistId": pid, "title": pl.get("title") or p.get("title") or "", "owned": True})
            self._check_complete(len(liked), {p["playlistId"] for p in lists})
        except Exception as e:  # noqa: BLE001 - the official API reads it instead
            self._inner_failed(e, "library read")
            return False
        raw[LIKED] = {t["videoId"] for t in liked if t.get("videoId")}
        items[LIKED] = _uniq_songs(liked)
        self._lists, self._items, self._raw, self._index, self.stale_at = lists, items, raw, None, None
        self._note_likes("relay")
        for songs in items.values():
            for t in songs:
                db.upsert_track(self.con, "ytm", t)
        db.put(self.con, "ytm_library", {"at": time.time(), "cost": 0, "lists": lists,
                                         "items": {pid: [t["id"] for t in songs] for pid, songs in items.items()}})
        return True

    def _check_complete(self, liked: int, lists: set[str]) -> None:
        """When the sign-in drops halfway, YouTube answers with an empty or cut-off library instead of
        an error (Dec 22: no playlists, 1,500 of 3,066 likes). Taken as real, that would mark every
        playlist as deleted and create copies, so such a read is refused."""
        linked = {r["ytm_id"] for r in self.con.execute("SELECT ytm_id FROM playlist_links WHERE enabled=1")}
        found = len(linked & lists)
        if len(linked) >= 4 and found < len(linked) / 2:
            raise IncompleteRead(f"{found} of {len(linked)} paired playlists")
        before = len(((db.get(self.con, "ytm_library") or {}).get("items") or {}).get(LIKED) or [])
        if before >= 100 and liked < before * 0.8:
            raise IncompleteRead(f"{liked} of {before} liked songs")

    def _note_likes(self, route: str) -> None:
        """The two routes never list quite the same likes (the official API also has several hundred
        plain videos). So a like only counts as taken back when the route that listed it last time
        no longer does, not when the other route never showed it."""
        seen = db.get(self.con, "ytm_likes_seen") or {}
        self.liked_before = set(seen.get(route) or [])
        seen[route] = [t["id"] for t in self._items[LIKED]]
        db.put(self.con, "ytm_likes_seen", seen)

    def _use_saved(self, saved):
        self.stale_at = saved["at"]
        self._lists = saved["lists"]
        self._items = {pid: _tracks_from_db(self.con, ids) for pid, ids in saved["items"].items()}
        self._index = None

    def local_candidates(self, src: dict) -> list[dict]:
        """Songs in your own library that share an artist or a title with src (free)."""
        if self._index is None:
            self._index = {}
            for items in self._items.values():
                for t in items:
                    for k in list(matching._artists(t["artists"])) + [matching.clean(t["title"])]:
                        if k:
                            self._index.setdefault(k, {})[t["id"]] = t
        cands = {}
        for k in list(matching._artists(src["artists"])) + [matching.clean(src["title"])]:
            cands.update(self._index.get(k, {}))
        return list(cands.values())

    @property
    def cheap_search(self) -> bool:
        """Searches go through the Mac (no allowance used), so a song may get a few."""
        return getattr(self, "_hdr", None) is not None

    def search_songs(self, q: str, limit=10, kind="songs"):
        if self.preview:
            raise SearchSkipped("previews don't search")
        self._maybe_retry_relay()
        if not self._hdr_tried:
            self._hdr_tried = True
            try:
                self._hdr = search_client(self.con)
            except Exception:  # noqa: BLE001
                self._hdr = None
        if self._hdr is not None:
            try:
                found = self._relay_search(q, kind, limit)
                self._search_fails, self._relay_searched = 0, True
                return _merge(self._signed_out_search(q, kind, limit), found)
            except Exception as e:  # noqa: BLE001
                if _relay_problem(e):   # no relay or no sign-in: the official search takes over
                    self._inner_failed(e, "search")
                    self._hdr = None
                else:                   # YouTube hiccup: only this song waits, unless they keep failing
                    self._search_fails += 1
                    if self._search_fails < self.SEARCH_FAILS:
                        raise SearchSkipped(f"YouTube did not answer this search ({type(e).__name__})") from e
                    self.notes.append(f"YouTube Music searches kept failing ({type(e).__name__}); using the official API.")
                    self._hdr = None
        if self._relay_searched:    # the free search dropped out mid-run: the rest wait for the next run,
            raise SearchSkipped("the home relay stopped")   # not 100 units each for poorer results
        if kind != "songs":
            return []
        if not self.allow_search:
            raise SearchSkipped("no YouTube searches in this pass")
        try:
            j = self.api.call("GET", "search", SEARCH, {"part": "id", "q": q, "type": "video", "videoCategoryId": "10",
                                                        "maxResults": limit})
        except YTMError as e:
            if "rateLimitExceeded" in str(e):   # too many a minute: this song waits, the run goes on
                raise SearchSkipped("YouTube's searches per minute are used up") from e
            raise
        ids = [i["id"]["videoId"] for i in j.get("items", []) if i.get("id", {}).get("videoId")]
        return self._details(ids)

    SEARCH_FAILS = 5   # searches in a row that fail before the run gives up on them
    _search_fails = 0
    _relay_searched = False   # a search through the relay has worked in this run

    def _relay_search(self, q: str, kind: str, limit: int) -> list[dict]:
        return [n for n in (norm(r) for r in _patiently(lambda: self._hdr.search(q, filter=kind, limit=limit))) if n]

    def _signed_out_search(self, q: str, kind: str, limit: int) -> list[dict]:
        """The same search as a signed-out visitor, through the relay. A signed-in search is
        personalised and can leave out the artist's own song (Dec 15: "Attention Charlie Puth"
        signed in listed Bryson Tiller, The Weeknd and a sound-alike, but not Charlie Puth)."""
        from . import relay
        if not relay.configured():
            return []
        try:
            if getattr(self, "_anon", None) is None:
                from ytmusicapi import YTMusic
                self._anon = YTMusic(requests_session=relay.session())
            return [n for n in (norm(r) for r in self._anon.search(q, filter=kind, limit=limit)) if n]
        except Exception:  # noqa: BLE001 - the signed-in results still count
            return []

    # --- writes: free through the relay when signed in, else the Data API (quota) -----------
    @property
    def free_writes(self) -> bool:
        from . import relay
        self._maybe_retry_relay()
        if not self._inner_tried:
            self._inner_tried = True
            if relay.configured() and relay.signed_in(self.con):
                try:
                    self._inner = headers_client(self.con)
                except Exception as e:  # noqa: BLE001
                    self._inner_failed(e, "sign-in")
        return self._inner is not None

    RELAY_RETRY = 300   # seconds

    def _maybe_retry_relay(self) -> None:
        """After the relay went offline (the home computer lost its network, say), try it again every
        few minutes, so a run does not stay on the official API once it is back."""
        if self._retry_at and time.time() >= self._retry_at:
            self._retry_at = 0.0
            self._hdr_tried = self._inner_tried = False

    def _inner_failed(self, e: Exception, what: str) -> None:
        """Stop using the free path for this run; the official API takes over."""
        from . import relay
        if isinstance(e, KeyError) and "signInEndpoint" in str(e):   # YouTube answered as if signed out
            e = relay.SignedOut("YouTube answered as signed out")
        if isinstance(e, relay.SignedOut):
            relay.mark_signed_out(self.con, str(e))
            msg = "YouTube Music needs signing in again on your Mac (Settings › Fast YouTube Music). Using the official API meanwhile."
        elif isinstance(e, relay.Blocked):
            msg = "YouTube asked the home relay to slow down; the rest goes through the official API."
        elif isinstance(e, relay.RelayError):
            msg = f"Home relay unavailable ({e}); using the official API."
        elif isinstance(e, IncompleteRead):
            msg = f"Your Mac returned only part of your YouTube library ({e}); it was read through the official API instead."
        else:
            msg = f"YouTube Music {what} through the relay failed ({type(e).__name__}); using the official API."
        if msg not in self.notes:
            self.notes.append(msg[:200])
        self._inner = None
        if isinstance(e, (relay.SignedOut, relay.Blocked, relay.RelayError)):
            self._hdr = None
        if isinstance(e, relay.RelayError):
            self._retry_at = time.time() + self.RELAY_RETRY

    def _free(self, fn, *args, **kw):
        """Run a free write; None means it could not (and the caller uses the official API)."""
        if not self.free_writes:
            return None
        try:
            return fn(self._inner, *args, **kw)
        except Exception as e:  # noqa: BLE001
            self._inner_failed(e, "write")
            return None

    def like(self, video_id):
        if self._free(lambda c: c.rate_song(video_id, "LIKE") or True):
            return
        try:
            self.api.call("POST", "videos/rate", WRITE, {"id": video_id, "rating": "like"})
        except YTMError as e:
            if "videoRatingDisabled" in str(e):   # never likeable: don't try (and pay) again
                skip = set(db.get(self.con, "ytm_no_rate") or [])
                db.put(self.con, "ytm_no_rate", sorted(skip | {video_id}))
            raise

    def add_many(self, playlist_id, video_ids: list[str]) -> bool:
        """Add songs through the relay, in the order given. False when the free path is
        not available or failed (nothing partial is assumed: the caller adds one by one)."""
        # one request gives all its songs the same "date added"; small additions go one at a time
        size = 1 if len(video_ids) <= ONE_BY_ONE else 100
        for i in range(0, len(video_ids), size):
            chunk = video_ids[i:i + size]
            r = self._free(lambda c: c.add_playlist_items(playlist_id, chunk, duplicates=False))
            ok = isinstance(r, dict) and r.get("status") == "STATUS_SUCCEEDED"
            if not ok:
                if r is not None:
                    self._inner_failed(YTMError(f"add_playlist_items: {str(r)[:80]}"), "playlist add")
                if i:   # earlier chunks went in: report them by raising with the count
                    raise PartialAdd(i)
                return False
        return True

    def create_playlist(self, name, description=""):
        r = self._free(lambda c: c.create_playlist(name, description, privacy_status="PRIVATE"))
        if isinstance(r, str) and r:
            return r
        if r is not None:
            self._inner_failed(YTMError(f"create_playlist: {str(r)[:80]}"), "create")
        j = self.api.call("POST", "playlists", WRITE, {"part": "snippet,status"},
                          {"snippet": {"title": name, "description": description}, "status": {"privacyStatus": "private"}})
        return j["id"]

    def add_one(self, playlist_id, video_id):
        try:
            self.api.call("POST", "playlistItems", WRITE, {"part": "snippet"},
                          {"snippet": {"playlistId": playlist_id, "resourceId": {"kind": "youtube#video", "videoId": video_id}}})
        except YTMError as e:
            if "alreadyExists" not in str(e):   # already in the playlist: that is the goal, so done
                raise

    # --- removals (only the Claude connector uses these; the daily sync never removes) ---------
    def unlike(self, video_id) -> str:
        """Take the like off (rating none). Returns the route used: 'mac' or 'official'."""
        if self._free(lambda c: c.rate_song(video_id, "INDIFFERENT") or True):
            return "mac"
        self.api.call("POST", "videos/rate", WRITE, {"id": video_id, "rating": "none"})
        return "official"

    def playlist_entries(self, playlist_id) -> list[dict]:
        """The playlist as it is now, with each entry's own id (needed to remove it):
        [{"id": videoId, "entry": setVideoId or playlistItem id, "route": ...} + song fields]."""
        if self.free_writes:
            try:
                pl = self._inner.get_playlist(playlist_id, limit=None)
                out = []
                for t in pl.get("tracks") or []:
                    n = norm(t)
                    if n:
                        out.append({**n, "entry": t.get("setVideoId"), "route": "mac"})
                return out
            except Exception as e:  # noqa: BLE001 - the official API reads it instead
                self._inner_failed(e, "playlist read")
        entries = [(it["id"], (it.get("contentDetails") or {}).get("videoId"))
                   for it in self.api.pages("playlistItems", {"part": "id,contentDetails", "playlistId": playlist_id})]
        songs = {t["id"]: t for t in self._details([v for _, v in entries if v])}
        return [{**songs.get(v, {"id": v, "title": "", "artists": []}), "entry": e, "route": "official"}
                for e, v in entries if v]

    def remove_from_playlist(self, playlist_id, video_ids) -> int:
        """Take songs out of a playlist (every copy of each). Returns how many entries went."""
        want = set(video_ids)
        entries = [e for e in self.playlist_entries(playlist_id) if e["id"] in want and e.get("entry")]
        if not entries:
            return 0
        if entries[0]["route"] == "mac":
            r = self._free(lambda c: c.remove_playlist_items(
                playlist_id, [{"videoId": e["id"], "setVideoId": e["entry"]} for e in entries]))
            if r == "STATUS_SUCCEEDED" or (isinstance(r, dict) and r.get("status") == "STATUS_SUCCEEDED"):
                return len(entries)
            if r is not None:
                self._inner_failed(YTMError(f"remove_playlist_items: {str(r)[:80]}"), "playlist remove")
            entries = [e for e in self.playlist_entries(playlist_id) if e["id"] in want and e.get("entry")]
        for e in entries:
            self.api.call("DELETE", "playlistItems", WRITE, {"id": e["entry"]})
        return len(entries)

    def history(self):
        c = headers_client(self.con)
        return c.get_history() if c else []
