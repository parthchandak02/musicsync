"""A quick live look for the Claude connector, so its answers are not only "as of the last sync".

Only cheap reads: the newest page of liked songs and the playlist lists (Spotify: a request or
two; YouTube Music: free through the Mac, else the last sync's copy). Never a search. Each look
is kept 5 minutes. Nothing here changes what the sync does: songs go in the tracks cache only,
likes and playlists tables stay the sync's own.
"""
from __future__ import annotations

import threading
import time

from . import db, relay, spotify, ytm

TTL = 300     # seconds a look is kept
PAGE = 50     # newest liked songs read

_cache: dict[str, tuple[float, object]] = {}
why: dict[str, str] = {}   # service: why the last live look could not be made
_lock = threading.Lock()


def clear() -> None:
    with _lock:
        _cache.clear()
        why.clear()


def _cached(key: str, fn):
    with _lock:
        hit = _cache.get(key)
    if hit and time.time() - hit[0] < TTL:
        return hit
    got = (time.time(), fn())
    with _lock:
        _cache[key] = got
    return got


def _mac(con) -> bool:
    return relay.configured() and relay.signed_in(con)


def liked(con, service: str) -> tuple[float, list[tuple[dict, float | None]]] | None:
    """(when, [(song, liked_at or None)]) newest first, or None when no live look is possible."""
    try:
        if service == "spotify":
            if not db.get(con, "spotify_token"):
                return None
            at, page = _cached("sp_liked", lambda: _sp_liked(con))
        else:
            at, page = _cached("yt_liked", lambda: _yt_liked(con))
    except Exception as e:  # noqa: BLE001 - the last sync's copy answers instead
        why[service] = _say(e)
        return None
    why.pop(service, None)
    for t, _ in page:
        db.upsert_track(con, service, t)
    return at, page


def _sp_liked(con):
    from datetime import datetime
    j = spotify.Spotify(con).get("/me/tracks", limit=PAGE)
    out = []
    for it in j.get("items", []):
        t = it.get("track") or it.get("item")
        if t and t.get("id"):
            when = it.get("added_at")
            out.append((spotify.norm(t), datetime.fromisoformat(when.replace("Z", "+00:00")).timestamp() if when else None))
    return _with_total(out, j.get("total"))


class _Page(list):
    total: int | None = None


def _with_total(items, total):
    p = _Page(items)
    p.total = total
    return p


def _say(e: Exception) -> str:
    from .relay import SignedOut
    if isinstance(e, SignedOut):
        return "your Mac is signed out of YouTube Music"
    return str(e)[:120] or type(e).__name__


def _official_ok(con) -> bool:
    """The official API as the fallback: a page costs 1-2 of the day's units; never near the limit."""
    return bool(db.get(con, "ytm_auth")) and ytm.quota_left(con) > 500


def _yt_liked(con):
    if _mac(con):
        try:
            c = ytm.headers_client(con)
            j = c.get_liked_songs(limit=PAGE) or {}
            songs = [(n, None) for n in (ytm.norm(t) for t in (j.get("tracks") or [])[:PAGE]) if n]
            why.pop("mac", None)
            return _with_total(songs, j.get("trackCount"))
        except Exception as e:  # noqa: BLE001 - the official API answers instead, if it can
            why["mac"] = _say(e)
            if not _official_ok(con):
                raise
    elif not _official_ok(con):
        raise RuntimeError("your Mac is offline or signed out")
    return _yt_liked_official(con)


def _yt_liked_official(con):
    """Newest liked videos through the official API, with the date each was liked (2 units at most)."""
    from datetime import datetime
    y = ytm.YTM(con, allow_search=False)
    try:
        j = y.api.call("GET", "playlistItems", ytm.LIST, {"part": "snippet,contentDetails", "playlistId": ytm.LIKED,
                                                          "maxResults": PAGE})
        when = {}
        for it in j.get("items", []):
            vid = (it.get("contentDetails") or {}).get("videoId")
            at = (it.get("snippet") or {}).get("publishedAt")
            if vid and vid not in when:
                when[vid] = datetime.fromisoformat(at.replace("Z", "+00:00")).timestamp() if at else None
        songs = [(t, when[t["id"]]) for t in y._details(list(when))]
        return _with_total(songs, (j.get("pageInfo") or {}).get("totalResults"))
    finally:
        y.close()


def playlists(con, service: str) -> tuple[float, list[dict]] | None:
    """(when, [{id, name, songs, owned}]) read now, or None (the last sync's copy answers)."""
    try:
        if service == "spotify":
            if not db.get(con, "spotify_token"):
                return None
            return _cached("sp_lists", lambda: _sp_lists(con))
        return _cached("yt_lists", lambda: _yt_lists(con))
    except Exception as e:  # noqa: BLE001
        why[service] = _say(e)
        return None


def _sp_lists(con):
    me = (db.get(con, "spotify_user") or {}).get("id")
    sp = spotify.Spotify(con)
    out = []
    for p in sp.pages("/me/playlists", limit=50):
        if not p or not p.get("id"):
            continue
        n = (p.get("items") or p.get("tracks") or {}).get("total")
        out.append({"id": p["id"], "name": p.get("name") or "", "songs": n,
                    "owned": ((p.get("owner") or {}).get("id") == me) if me else None})
    return out


def _yt_lists(con):
    if _mac(con):
        try:
            out = _yt_lists_mac(con)
            why.pop("mac", None)
            return out
        except Exception as e:  # noqa: BLE001
            why["mac"] = _say(e)
            if not _official_ok(con):
                raise
    elif not _official_ok(con):
        raise RuntimeError("your Mac is offline or signed out")
    y = ytm.YTM(con, allow_search=False)
    try:   # 1 unit per 50 playlists
        return [{"id": p["id"], "name": p["snippet"]["title"], "songs": (p.get("contentDetails") or {}).get("itemCount"),
                 "owned": True} for p in y.api.pages("playlists", {"part": "snippet,contentDetails", "mine": "true"})]
    finally:
        y.close()


def _yt_lists_mac(con):
    c = ytm.headers_client(con)
    owned = {r["service_id"]: bool(r["owned"]) for r in con.execute("SELECT service_id, owned FROM playlists WHERE service='ytm'")}
    out = []
    for p in c.get_library_playlists(limit=None) or []:
        pid = (p.get("playlistId") or "").removeprefix("VL")
        if not pid.startswith("PL"):   # Liked Music, Episodes for later and the like
            continue
        n = p.get("count")
        try:
            n = int(str(n).replace(",", "").split()[0]) if n is not None else None
        except ValueError:
            n = None
        out.append({"id": pid, "name": p.get("title") or "", "songs": n, "owned": owned.get(pid)})
    return out
