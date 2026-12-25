"""The Claude connector: Music sync's tools over MCP (Streamable HTTP at /mcp, OAuth in oauth.py).

Thin wrappers over spotify.py, ytm.py, matching.py, sync.py and the database. Rules they keep:
- Reads come from the database, topped up by a cheap live look (fresh.py: newest liked songs, playlist
  lists, recent plays; kept 5 minutes, never a search). Every list answer says what it is as of.
- Every write waits for no sync (the same lock the daily sync takes) and is logged as a run of
  kind 'mcp' with its actions. Likes and removals are written to the likes / kept_out tables, so
  the daily sync treats them as your own changes: an unlike or a removal is never undone by it.
- Searches and writes report the quota left. Spotify's search quota is shared by every app of the
  developer account (about 575 a day), so the library is searched first.
- Spotify and Google tokens never leave this server."""
from __future__ import annotations

import functools
import json
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

from . import config, db, fresh, jobs, matching, relay, spotify, sync, ytm
from .spotify import RateLimited, Spotify, SpotifyError
from .ytm import QuotaOut, YTMError

INSTRUCTIONS = """Music sync keeps one person's Spotify and YouTube Music libraries in step (likes and paired
playlists, daily) and keeps their listening stats.

- Before ANY tool that changes something (like, unlike, add, remove, create, play, run_sync, resolve_review,
  toggle_playlist_pair), tell the person exactly what will change and wait for their yes.
- Prefer the *_everywhere / *_paired_playlist tools: they change both services and keep the sync in step.
  Unlikes and removals made here stick: the daily sync never adds them back.
- Search with search_music: it looks in the person's library first (free). Spotify live searches share a
  small daily quota (about 575); YouTube Music searches are free through the person's Mac, else they cost
  100 of 9,000 daily units. Stop when a result says a quota is used up.
- Track ids: Spotify track ids and YouTube video ids. Playlist pairs: see list_playlist_pairs.
- Liked songs, playlists and plays are checked live (kept 5 minutes); each answer's as_of says when, and
  songs marked new_since_sync were liked after the last sync."""

server = MCPServer(name="musicsync", title="Music sync", instructions=INSTRUCTIONS, website_url=config.BASE_URL,
                   version="0.2.0")

READ = ToolAnnotations(read_only_hint=True, open_world_hint=True)
ADD = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=True)
ADD_ONCE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True)
REMOVE = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=True)
Service = Literal["spotify", "ytm"]


# --- serving ------------------------------------------------------------------------------------
_manager = None


class Endpoint:
    """ASGI app at /mcp: hands each request to the session manager of the running app."""

    async def __call__(self, scope, receive, send):
        if _manager is None:
            raise RuntimeError("the MCP session manager is not running")
        await _manager.handle_request(scope, receive, send)


@asynccontextmanager
async def running():
    """Stateless JSON transport: works for 2026-07-28 clients and older session-based ones, and
    survives restarts (nothing is kept between requests)."""
    global _manager
    server.streamable_http_app(stateless_http=True, json_response=True,
                               transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
    _manager = server.session_manager
    async with _manager.run():
        yield
    _manager = None


# --- helpers ------------------------------------------------------------------------------------
class Busy(Exception):
    pass


class Refused(Exception):
    """A polite no, shown to Claude as the error."""


def tool(annotations: ToolAnnotations, title: str):
    """Register a tool; known failures come back as {"ok": false, "error": ...} with the quota."""
    def wrap(fn):
        @functools.wraps(fn)
        def inner(*a, **kw):
            try:
                return fn(*a, **kw)
            except Busy:
                msg = "A sync is running right now. Try again when it is done (sync_status shows it)."
            except RateLimited as e:
                msg = f"Spotify's quota is used up: {e}"
            except QuotaOut:
                msg = "YouTube's daily allowance is used up (and the Mac route is not available)."
            except (SpotifyError, YTMError, Refused) as e:
                msg = str(e)[:400]
            with db.db() as con:
                return {"ok": False, "error": msg, "quota": quota(con)}
        server.add_tool(inner, name=fn.__name__, title=title, description=fn.__doc__, annotations=annotations)
        return inner
    return wrap


def mac_ok(con) -> bool:
    r = db.get(con, "ytm_relay") or {}
    # the relay's own check lags a sign-out by up to 30 minutes; a live look that just met one counts
    return (relay.configured() and bool(r.get("online")) and r.get("signin") == "signed_in"
            and "signed out" not in fresh.why.get("mac", ""))


def quota(con) -> dict:
    wait = db.get(con, "spotify_search_wait") or 0
    q = ytm.quota(con)
    return {"spotify_search": f"paused until {_when(wait)}" if wait > time.time() else "open (about 575 a day, shared)",
            "youtube_route": "your Mac (no daily limit)" if mac_ok(con) else "official API",
            "youtube_units_left_today": max(0, ytm.STOP_AT - q["used"])}


def _when(ts) -> str:
    return datetime.fromtimestamp(ts, config.TZ).strftime("%a %-d %b, %-I:%M %p %Z") if ts else ""


def _dur(ms) -> str | None:
    return f"{ms // 60000}:{ms // 1000 % 60:02d}" if ms else None


def url(service, tid) -> str:
    return f"https://open.spotify.com/track/{tid}" if service == "spotify" else f"https://music.youtube.com/watch?v={tid}"


def show(service, t: dict, **more) -> dict:
    return {"service": service, "id": t["id"], "title": t.get("title"), "artists": db.uniq(t.get("artists")),
            "album": t.get("album"), "duration": _dur(t.get("duration_ms")), "url": url(service, t["id"]), **more}


def _connected(con, service):
    if service == "spotify" and not db.get(con, "spotify_token"):
        raise Refused("Spotify is not connected (Setup).")
    if service == "ytm" and not db.get(con, "ytm_auth") and not mac_ok(con):
        raise Refused("YouTube Music is not connected (Setup).")


def _yt(con, search=True) -> ytm.YTM:
    y = _LibYTM(con, allow_search=search)
    return y


class _LibYTM(ytm.YTM):
    """YTM whose free local matches come from every YouTube song this app knows (no library read)."""

    def local_candidates(self, src):
        if self._index is None:
            self._index = {}
            for r in self.con.execute("SELECT service_id, title, artists, album, duration_ms FROM tracks WHERE service='ytm'"):
                t = {"id": r["service_id"], "title": r["title"] or "", "artists": json.loads(r["artists"] or "[]"),
                     "album": r["album"], "duration_ms": r["duration_ms"]}
                for k in list(matching._artists(t["artists"])) + [matching.clean(t["title"])]:
                    if k:
                        self._index.setdefault(k, {})[t["id"]] = t
        cands = {}
        for k in list(matching._artists(src["artists"])) + [matching.clean(src["title"])]:
            cands.update(self._index.get(k, {}))
        return list(cands.values())


def _track(con, service, tid, sp=None, yt=None) -> dict:
    t = db.track(con, service, tid)
    if t:
        return t
    if service == "spotify":
        t = (sp or Spotify(con)).track(tid)
    else:
        own = yt is None
        yt = yt or _yt(con)
        try:
            found = yt._details([tid])
        finally:
            if own:
                yt.close()
        if not found:
            raise Refused(f"No YouTube video {tid} (deleted, private or a wrong id).")
        t = found[0]
    db.upsert_track(con, service, t)
    con.commit()
    return db.track(con, service, tid)


def _other(con, service, tid, sp=None, yt=None, search=True) -> tuple[str | None, str, list]:
    """The same song on the other service: (id or None, status, candidates for review)."""
    c = matching.cached(con, service, tid)
    if c and c["status"] in ("ok", "review", "rejected"):
        other = c["ytm_id"] if service == "spotify" else c["spotify_id"]
        return (other if c["status"] == "ok" else None), c["status"], json.loads(c["candidates"] or "[]")
    pair = matching.known_pair(con, service, tid)
    if pair:
        return pair, "ok", []
    if not search:
        return None, "unknown", []
    src = _track(con, service, tid, sp, yt)
    other, status = matching.find(con, service, src, sp or Spotify(con), yt or _yt(con))
    con.commit()
    c = matching.cached(con, service, tid) or {}
    return other, status, json.loads(c.get("candidates") or "[]")


def _locked(fn):
    """Run a write while no sync runs (and keep the sync from starting meanwhile)."""
    out = jobs.run_locked(lambda: ("done", fn()))
    if out is None:
        raise Busy()
    return out[1]


def _log(con, actions: list[tuple]) -> int:
    """A run of kind 'mcp' with its actions: (action, service, target, track_id, detail)."""
    now = time.time()
    cur = con.execute("INSERT INTO sync_runs (kind, dry_run, started, finished, status, summary) VALUES ('mcp',0,?,?,'ok',?)",
                      (now, now, json.dumps({"source": "Claude connector", "actions": len(actions)})))
    for a in actions:
        con.execute("INSERT INTO sync_actions (run_id, action, service, target, track_id, detail, done) VALUES (?,?,?,?,?,?,1)",
                    (cur.lastrowid, *a))
    con.commit()
    return cur.lastrowid


def _label(t: dict) -> str:
    return f"{t.get('title')} — {', '.join(db.uniq(t.get('artists')))}"


def _set_like(con, service, tid, liked: bool):
    if liked:
        con.execute("INSERT INTO likes (service, track_id, first_seen, liked_at) VALUES (?,?,?,?) "
                    "ON CONFLICT(service, track_id) DO UPDATE SET removed_at=NULL", (service, tid, time.time(), time.time()))
    else:
        con.execute("UPDATE likes SET removed_at=? WHERE service=? AND track_id=?", (time.time(), service, tid))
        con.execute("INSERT OR IGNORE INTO likes (service, track_id, first_seen, removed_at) VALUES (?,?,?,?)",
                    (service, tid, time.time(), time.time()))
        if service == "ytm":   # the saved copy of the library must not bring it back
            lib = db.get(con, "ytm_library")
            if lib and tid in (lib.get("items") or {}).get(ytm.LIKED, []):
                lib["items"][ytm.LIKED] = [v for v in lib["items"][ytm.LIKED] if v != tid]
                db.put(con, "ytm_library", lib)
    con.commit()


def _ytm_like(con, yt, vid, on: bool) -> str:
    if on:
        yt.like(vid)
        return "mac" if yt.free_writes else "official"
    return yt.unlike(vid)


def _keep_out(con, service, pid, tids, out: bool):
    for t in tids:
        if out:
            con.execute("INSERT OR REPLACE INTO kept_out (service, playlist_id, track_id, at) VALUES (?,?,?,?)",
                        (service, pid, t, time.time()))
        else:
            con.execute("DELETE FROM kept_out WHERE service=? AND playlist_id=? AND track_id=?", (service, pid, t))
    con.commit()


def _ytm_add(yt, pid, vids) -> int:
    if yt.free_writes:
        try:
            if yt.add_many(pid, list(vids)):
                return len(vids)
        except ytm.PartialAdd as e:
            vids = vids[e.done:]
            done = e.done
        else:
            done = 0
    else:
        done = 0
    for v in vids:
        yt.add_one(pid, v)
        done += 1
    return done


def _latest(con, service, pid) -> list[str]:
    r = con.execute("SELECT items FROM playlist_snapshots WHERE service=? AND playlist_id=? ORDER BY taken DESC LIMIT 1",
                    (service, pid)).fetchone()
    return json.loads(r["items"]) if r else []


def _pair(con, playlist: str) -> dict:
    """A paired playlist by name, Spotify id or YouTube id."""
    key = " ".join(playlist.lower().split())
    for r in con.execute("SELECT * FROM playlist_links"):
        if playlist in (r["spotify_id"], r["ytm_id"]) or " ".join(r["name"].lower().split()) == key:
            if not r["enabled"]:
                raise Refused(f"“{r['name']}” is paired but switched off (toggle_playlist_pair turns it on).")
            return dict(r)
    raise Refused(f"No paired playlist called “{playlist}”. list_playlist_pairs shows them; create_paired_playlist makes one.")


def _ok(con, **out) -> dict:
    return {"ok": True, **out, "quota": quota(con)}


def _last_sync(con) -> str:
    r = con.execute("SELECT finished FROM sync_runs WHERE kind='sync' AND dry_run=0 AND status='ok' "
                    "ORDER BY id DESC LIMIT 1").fetchone()
    return f"the last sync, {_when(r['finished'])}" if r and r["finished"] else "the last sync"


def _live(at) -> str:
    return f"checked live {_when(at)}"


def _why_not_live(con, service) -> str:
    return f" (not checked live: {fresh.why.get(service) or 'the live check did not answer'})"


# --- cross-service ------------------------------------------------------------------------------
@tool(READ, "Search music")
def search_music(query: str, service: Literal["both", "spotify", "ytm"] = "both", limit: int = 5,
                 live: bool | None = None) -> dict:
    """Find songs. Looks in the person's own library first (liked songs, playlists, songs seen before:
    free), then searches the services live. live=None searches a service only when the library has
    nothing for it; true always searches; false never. limit is per list, at most 10."""
    limit = max(1, min(10, limit))
    words = [w for w in query.lower().split() if w][:8]
    if not words:
        raise Refused("Give a song, artist or both.")
    svcs = ["spotify", "ytm"] if service == "both" else [service]
    out: dict = {"library": []}
    with db.db() as con:
        cond = " AND ".join(["lower(t.title || ' ' || t.artists || ' ' || COALESCE(t.album,'')) LIKE ?"] * len(words))
        rows = con.execute(f"""SELECT t.*, (l.removed_at IS NULL AND l.track_id IS NOT NULL) liked FROM tracks t
                               LEFT JOIN likes l ON l.service=t.service AND l.track_id=t.service_id
                               WHERE t.service IN ({','.join('?' * len(svcs))}) AND {cond} LIMIT 500""",
                           (*svcs, *[f"%{w}%" for w in words])).fetchall()

        def rank(r):
            """Title and artist both named in the query first, then the person's likes, then real releases."""
            title, artists = r["title"].lower(), r["artists"].lower()
            both = any(w in title for w in words) and any(w in artists for w in words)
            return (not both, not r["liked"], r["album"] is None, -len(set(title.split()) & set(words)), r["first_seen"])
        per: dict[str, int] = {}
        for r in sorted(rows, key=rank):
            if per.get(r["service"], 0) >= limit:
                continue
            per[r["service"]] = per.get(r["service"], 0) + 1
            t = dict(r) | {"id": r["service_id"], "artists": json.loads(r["artists"])}
            out["library"].append(show(r["service"], t, liked=bool(r["liked"])))
        notes = []
        for s in svcs:
            have = any(x["service"] == s for x in out["library"])
            if live is False or (live is None and have):
                continue
            try:
                if s == "spotify":
                    _connected(con, "spotify")
                    found = Spotify(con).search_tracks(query, limit=limit)
                    for t in found:
                        db.upsert_track(con, "spotify", t)
                else:
                    yt = _yt(con)
                    try:
                        found = yt.search_songs(query, limit=limit)
                    finally:
                        yt.close()
                    for t in found:
                        db.upsert_track(con, "ytm", t)
                con.commit()
                out[s] = [show(s, t) for t in found[:limit]]
            except RateLimited as e:
                notes.append(f"Spotify search quota used up: {e}")
            except QuotaOut:
                notes.append("YouTube's daily allowance is used up; the Mac route is not available.")
            except (SpotifyError, YTMError, Refused) as e:
                notes.append(f"{s}: {str(e)[:200]}")
        return _ok(con, **out, notes=notes)


@tool(READ, "Same song on the other service")
def resolve_track(service: Service, track_id: str, search: bool = True) -> dict:
    """The same song on the other service: a remembered match, or a lookup (may use a search).
    status: ok (matched), review (unsure: candidates listed, resolve_review decides), none, rejected."""
    with db.db() as con:
        sp = Spotify(con) if db.get(con, "spotify_token") else None
        yt = _yt(con)
        try:
            src = _track(con, service, track_id, sp, yt)
            other, status, cands = _out_other(con, service, track_id, sp, yt, search)
        finally:
            yt.close()
        osvc = "ytm" if service == "spotify" else "spotify"
        ot = db.track(con, osvc, other) if other else None
        return _ok(con, track=show(service, src), match=show(osvc, ot) if ot else ({"id": other} if other else None),
                   status=status, candidates=[show(osvc, c, score=c.get("score")) for c in cands[:3]] if status == "review" else [])


def _out_other(con, service, tid, sp, yt, search):
    try:
        return _other(con, service, tid, sp, yt, search)
    except (RateLimited, QuotaOut) as e:
        return None, f"not looked up ({'Spotify' if isinstance(e, RateLimited) else 'YouTube'} quota)", []


def _like_both(service, track_id, on: bool) -> dict:
    with db.db() as con:
        _connected(con, service)
        sp = Spotify(con) if db.get(con, "spotify_token") else None
        yt = _yt(con)
        try:
            src = _track(con, service, track_id, sp, yt)
            other, status, _ = (_out_other(con, service, track_id, sp, yt, search=on) if on
                                else _other(con, service, track_id, sp, yt, search=False))
            osvc = "ytm" if service == "spotify" else "spotify"
            done, failed = [], []

            def apply():
                for svc, tid in ((service, track_id), (osvc, other)):
                    if not tid:
                        continue
                    try:
                        if svc == "spotify":
                            if sp is None:
                                raise Refused("Spotify is not connected")
                            (sp.save_tracks if on else sp.unsave_tracks)([tid])
                            route = "spotify"
                        else:
                            route = _ytm_like(con, yt, tid, on)
                        _set_like(con, svc, tid, on)
                        done.append({"service": svc, "id": tid, "route": route})
                    except (SpotifyError, YTMError, Refused) as e:
                        failed.append({"service": svc, "id": tid, "error": str(e)[:200]})
                if done:
                    t = db.track(con, done[0]["service"], done[0]["id"]) or src
                    _log(con, [("like" if on else "unlike", d["service"], "likes", d["id"], _label(t)) for d in done])
            _locked(apply)
        finally:
            yt.close()
        res = {"song": show(service, src), "done": done, "failed": failed}
        if not other:
            res["other_side"] = (f"not found on {'YouTube Music' if osvc == 'ytm' else 'Spotify'} ({status})" if on
                                 else "no known match on the other service")
        return _ok(con, **res) if done else {"ok": False, **res, "error": "nothing changed", "quota": quota(con)}


@tool(ADD, "Like on both services")
def like_everywhere(service: Service, track_id: str) -> dict:
    """Like a song on both Spotify and YouTube Music (finds the match on the other side; an unsure
    match is left for Review and only the given side is liked)."""
    return _like_both(service, track_id, True)


@tool(REMOVE, "Unlike on both services")
def unlike_everywhere(service: Service, track_id: str) -> dict:
    """Take the like off on both services. The daily sync will not like it again."""
    return _like_both(service, track_id, False)


def _pl_change(playlist: str, service: Service, track_id: str, add: bool) -> dict:
    with db.db() as con:
        link = _pair(con, playlist)
        sp = Spotify(con) if db.get(con, "spotify_token") else None
        yt = _yt(con)
        try:
            src = _track(con, service, track_id, sp, yt)
            other, status, _ = (_out_other(con, service, track_id, sp, yt, True) if add
                                else _other(con, service, track_id, sp, yt, search=False))
            ids = {service: track_id, ("ytm" if service == "spotify" else "spotify"): other}
            done, failed, skipped = [], [], []

            def apply():
                for svc, tid in ids.items():
                    if not tid:
                        continue
                    pid = link["spotify_id"] if svc == "spotify" else link["ytm_id"]
                    try:
                        if add and tid in _latest(con, svc, pid):
                            skipped.append({"service": svc, "id": tid, "why": "already in it (last sync)"})
                            _keep_out(con, svc, pid, [tid], False)
                            continue
                        if svc == "spotify":
                            if sp is None:
                                raise Refused("Spotify is not connected")
                            (sp.add_to_playlist if add else sp.remove_from_playlist)(pid, [tid])
                            n = 1
                        else:
                            n = _ytm_add(yt, pid, [tid]) if add else yt.remove_from_playlist(pid, [tid])
                        _keep_out(con, svc, pid, [tid], not add)
                        (done if n else skipped).append({"service": svc, "id": tid, **({} if n else {"why": "was not in it"})})
                    except (SpotifyError, YTMError, Refused) as e:
                        if not add:   # still never added back by the sync
                            _keep_out(con, svc, pid, [tid], True)
                        failed.append({"service": svc, "id": tid, "error": str(e)[:200]})
                if done:
                    _log(con, [("playlist_add" if add else "playlist_remove", d["service"],
                                link["spotify_id"] if d["service"] == "spotify" else link["ytm_id"], d["id"],
                                f"{link['name']}\t{_label(src)}") for d in done])
            _locked(apply)
        finally:
            yt.close()
        res = {"playlist": link["name"], "song": show(service, src), "done": done, "skipped": skipped, "failed": failed}
        if not other:
            res["other_side"] = f"no match on the other service ({status})"
        return _ok(con, **res) if done or skipped else {"ok": False, **res, "error": "nothing changed", "quota": quota(con)}


@tool(ADD_ONCE, "Add to a paired playlist")
def add_to_paired_playlist(playlist: str, service: Service, track_id: str) -> dict:
    """Add a song to a paired playlist on both services (playlist = its name or either id)."""
    return _pl_change(playlist, service, track_id, True)


@tool(REMOVE, "Remove from a paired playlist")
def remove_from_paired_playlist(playlist: str, service: Service, track_id: str) -> dict:
    """Take a song out of a paired playlist on both services. The daily sync will not add it back."""
    return _pl_change(playlist, service, track_id, False)


@tool(ADD_ONCE, "Create a paired playlist")
def create_paired_playlist(name: str, description: str = "") -> dict:
    """Make a new private playlist on both Spotify and YouTube Music, paired so the sync keeps them alike."""
    name = name.strip()
    if not name:
        raise Refused("Give the playlist a name.")
    with db.db() as con:
        _connected(con, "spotify")
        _connected(con, "ytm")
        key = " ".join(name.lower().split())
        for r in con.execute("SELECT service, name FROM playlists WHERE owned=1"):
            if " ".join(r["name"].lower().split()) == key:
                raise Refused(f"A playlist called “{r['name']}” already exists on {r['service']}; add songs to it instead.")
        sp, yt = Spotify(con), _yt(con)
        made = {}
        try:
            def apply():
                made["spotify"] = sp.create_playlist(name, description)["id"]
                made["ytm"] = yt.create_playlist(name, description)
                now = time.time()
                for svc in ("spotify", "ytm"):
                    con.execute("INSERT OR REPLACE INTO playlists (service, service_id, name, owned, track_count, last_seen) "
                                "VALUES (?,?,?,1,0,?)", (svc, made[svc], name, now))
                con.execute("INSERT INTO playlist_links (spotify_id, ytm_id, name, created) VALUES (?,?,?,?)",
                            (made["spotify"], made["ytm"], name, now))
                _log(con, [("playlist_create", "spotify", made["spotify"], None, name),
                           ("playlist_create", "ytm", made["ytm"], None, name)])
            try:
                _locked(apply)
            except (SpotifyError, YTMError) as e:
                if made:
                    raise Refused(f"Made it on {', '.join(made)} only, then: {str(e)[:200]}. Delete it there or retry.") from e
                raise
        finally:
            yt.close()
        return _ok(con, name=name, spotify_id=made["spotify"], ytm_id=made["ytm"],
                   spotify_url=f"https://open.spotify.com/playlist/{made['spotify']}",
                   ytm_url=f"https://music.youtube.com/playlist?list={made['ytm']}")


@tool(READ, "Playlist pairs")
def list_playlist_pairs() -> dict:
    """Every playlist and its pairing: paired (synced), off, waiting, to be created, skipped. key is what
    toggle_playlist_pair takes. From the last sync; no quota."""
    from . import web
    with db.db() as con:
        rows, _plan = web._playlist_rows(con)
        return _ok(con, playlists=[{"key": r["key"], "name": r["name"], "on": r["on"], "status": r["status"],
                                    "spotify_id": r.get("sp_id"), "ytm_id": r.get("yt_id"), "spotify_songs": r.get("sp_count"),
                                    "ytm_songs": r.get("yt_count")} for r in rows])


# --- Spotify ------------------------------------------------------------------------------------
def _sp(con) -> Spotify:
    _connected(con, "spotify")
    return Spotify(con)


def _playlists(con, service) -> dict:
    rows = [{"id": r["service_id"], "name": r["name"], "owned": bool(r["owned"]), "songs": r["track_count"]}
            for r in con.execute("SELECT * FROM playlists WHERE service=?", (service,))]
    live = fresh.playlists(con, service)
    if live is None:
        as_of = _last_sync(con) + _why_not_live(con, service)
    else:
        at, lists = live
        was = {r["id"]: r for r in rows}
        rows = [{**p, "owned": p["owned"] if p["owned"] is not None else was.get(p["id"], {}).get("owned", True),
                 **({"new_since_sync": True} if p["id"] not in was else {})} for p in lists]
        as_of = _live(at)
    rows.sort(key=lambda r: (not r["owned"], r["name"].lower()))
    return {"playlists": rows, "as_of": as_of}


def _db_liked(con, service) -> list[tuple[dict, float]]:
    """(song, liked or first seen, liked as the service said or None)"""
    return [(dict(r) | {"id": r["service_id"], "artists": json.loads(r["artists"])}, r["at"], r["said"]) for r in con.execute(
        """SELECT t.*, COALESCE(l.liked_at, l.first_seen) at, l.liked_at said FROM likes l JOIN tracks t
           ON t.service=l.service AND t.service_id=l.track_id WHERE l.service=? AND l.removed_at IS NULL
           ORDER BY at DESC""", (service,))]


def _liked_now(con, service) -> dict:
    """Liked songs newest first: the newest page read live, the rest from the last sync.
    {items: [(song, liked_at, new)], gone: [(song, at)], total, as_of}"""
    known = _db_liked(con, service)
    live = fresh.liked(con, service)
    if live is None:
        return {"items": [(t, a, False) for t, a, _ in known], "gone": [], "total": len(known),
                "as_of": _last_sync(con) + _why_not_live(con, service)}
    at, page = live
    ids = {t["id"] for t, _ in page}
    have = {t["id"]: a for t, a, _ in known}
    whole = len(page) < fresh.PAGE and service == "spotify"   # the live page is the whole list
    dated = [a for _, a in page if a]
    # Spotify dates every like. (YouTube's two routes list slightly different likes: no unlikes guessed there.)
    oldest = min(dated) if service == "spotify" and dated and len(dated) == len(page) else None
    gone, rest = [], []
    for t, a, said in known:
        if t["id"] in ids:
            continue
        # only a date Spotify gave counts: a song first seen lately may have been liked long ago
        if whole or (oldest is not None and said and said > oldest):
            gone.append((t, a))   # newer than the live page's oldest, yet not in it: unliked since
        else:
            rest.append((t, a, False))
    items = [(t, a or have.get(t["id"]), t["id"] not in have) for t, a in page] + rest
    if dated and len(dated) == len(page):   # the official YouTube route dates its page too: newest first by date
        items.sort(key=lambda x: -(x[1] or 0))
    # YouTube's official count leaves out songs only the Mac's route lists: count what is shown
    total = (getattr(page, "total", None) if service == "spotify" else None) or len(items)
    return {"items": items, "gone": gone, "total": total, "as_of": _live(at)}


def _liked(con, service, limit, offset):
    got = _liked_now(con, service)
    rows = got["items"][max(0, offset):max(0, offset) + max(1, min(limit, 200))]
    songs = [show(service, t, liked=_when(a) if a else "since the last sync", **({"new_since_sync": True} if new else {}))
             for t, a, new in rows]
    return got, songs


@tool(READ, "Spotify playlists")
def spotify_list_playlists() -> dict:
    """Spotify playlists with song counts, checked live (a request or two; kept 5 minutes)."""
    with db.db() as con:
        return _ok(con, **_playlists(con, "spotify"))


@tool(READ, "Spotify playlist songs")
def spotify_get_playlist(playlist_id: str, limit: int = 100) -> dict:
    """The songs in a Spotify playlist, read now (falls back to the last sync's copy when Spotify's quota is out)."""
    with db.db() as con:
        try:
            tracks, note, as_of = list(_sp(con).playlist_tracks(playlist_id)), None, _live(time.time())
        except RateLimited:
            tracks = [t for t in (db.track(con, "spotify", i) for i in _latest(con, "spotify", playlist_id)) if t]
            note = "Spotify's quota is used up: this is the copy from the last sync."
            as_of = _last_sync(con)
        con.commit()
        return _ok(con, total=len(tracks), songs=[show("spotify", t) for t in tracks[:max(1, limit)]], note=note, as_of=as_of)


@tool(READ, "Spotify liked songs")
def spotify_liked(limit: int = 50, offset: int = 0) -> dict:
    """Spotify liked songs, newest first: the newest 50 checked live (kept 5 minutes), older ones from the
    last sync. as_of says when; new_since_sync marks songs liked after the last sync."""
    with db.db() as con:
        got, songs = _liked(con, "spotify", limit, offset)
        return _ok(con, total=got["total"], songs=songs, as_of=got["as_of"])


def _sp_write(action: str, fn, ids: list[str], detail: str, after=None) -> dict:
    ids = [i for i in dict.fromkeys(ids) if i][:50]
    if not ids:
        raise Refused("Give at least one Spotify track id.")
    with db.db() as con:
        sp = _sp(con)

        def apply():
            fn(sp, ids)
            for i in ids:
                if after:
                    after(con, i)
            _log(con, [(action, "spotify", detail, i, _label(db.track(con, "spotify", i) or {"title": i})) for i in ids])
        _locked(apply)
        return _ok(con, done=len(ids))


@tool(ADD, "Like on Spotify")
def spotify_like(track_ids: list[str]) -> dict:
    """Like songs on Spotify only (the daily sync then likes them on YouTube Music too)."""
    return _sp_write("like", lambda sp, ids: sp.save_tracks(ids), track_ids, "likes", lambda con, i: _set_like(con, "spotify", i, True))


@tool(REMOVE, "Unlike on Spotify")
def spotify_unlike(track_ids: list[str]) -> dict:
    """Take the like off on Spotify only (YouTube Music keeps its like; the sync won't re-like it here)."""
    return _sp_write("unlike", lambda sp, ids: sp.unsave_tracks(ids), track_ids, "likes",
                     lambda con, i: _set_like(con, "spotify", i, False))


@tool(ADD_ONCE, "Add to a Spotify playlist")
def spotify_add_to_playlist(playlist_id: str, track_ids: list[str]) -> dict:
    """Add songs to a Spotify playlist (if it is paired, the sync copies them to YouTube Music)."""
    return _sp_write("playlist_add", lambda sp, ids: sp.add_to_playlist(playlist_id, ids), track_ids, playlist_id,
                     lambda con, i: _keep_out(con, "spotify", playlist_id, [i], False))


@tool(REMOVE, "Remove from a Spotify playlist")
def spotify_remove_from_playlist(playlist_id: str, track_ids: list[str]) -> dict:
    """Take songs out of a Spotify playlist (every copy). The sync will not add them back."""
    return _sp_write("playlist_remove", lambda sp, ids: sp.remove_from_playlist(playlist_id, ids), track_ids, playlist_id,
                     lambda con, i: _keep_out(con, "spotify", playlist_id, [i], True))


@tool(ADD_ONCE, "Create a Spotify playlist")
def spotify_create_playlist(name: str, description: str = "") -> dict:
    """Make a private Spotify playlist (the sync makes and pairs a YouTube Music copy once it has songs)."""
    with db.db() as con:
        sp = _sp(con)
        made = {}

        def apply():
            made.update(sp.create_playlist(name.strip(), description))
            con.execute("INSERT OR REPLACE INTO playlists (service, service_id, name, owned, track_count, last_seen) VALUES ('spotify',?,?,1,0,?)",
                        (made["id"], name.strip(), time.time()))
            _log(con, [("playlist_create", "spotify", made["id"], None, name.strip())])
        _locked(apply)
        return _ok(con, id=made["id"], url=f"https://open.spotify.com/playlist/{made['id']}")


def _player(con) -> Spotify:
    sp = _sp(con)
    if not spotify.has_scopes(con, spotify.PLAYBACK_SCOPES):
        raise Refused(f"Playback needs one more Spotify sign-in: open {config.BASE_URL}/setup and press "
                      "“Sign in to Spotify again” in the Claude panel.")
    return sp


def _play_call(fn) -> dict:
    with db.db() as con:
        sp = _player(con)
        try:
            out = fn(sp)
        except SpotifyError as e:
            if "NO_ACTIVE_DEVICE" in str(e) or " 404 " in str(e):
                raise Refused("No Spotify device is active. Open Spotify on a phone, computer or speaker first.") from e
            if "PREMIUM_REQUIRED" in str(e) or " 403 " in str(e):
                raise Refused("Spotify only allows this with Premium.") from e
            raise
        return _ok(con, **(out or {}))


@tool(READ, "Now playing on Spotify")
def spotify_now_playing() -> dict:
    """What Spotify is playing now, and on which device."""
    def go(sp):
        st = sp.get("/me/player")
        if not st:
            return {"playing": False, "note": "Nothing is playing."}
        item = st.get("item") or {}
        song = show("spotify", spotify.norm(item)) if item.get("id") and item.get("type", "track") == "track" else None
        return {"playing": bool(st.get("is_playing")), "song": song, "device": (st.get("device") or {}).get("name"),
                "progress": _dur(st.get("progress_ms")), "shuffle": st.get("shuffle_state"), "repeat": st.get("repeat_state")}
    return _play_call(go)


@tool(ADD_ONCE, "Play on Spotify")
def spotify_play(track_ids: list[str] | None = None, playlist_id: str | None = None) -> dict:
    """Play songs (track_ids), a playlist (playlist_id), or resume (neither) on the active Spotify device."""
    body = {}
    if track_ids:
        body["uris"] = [f"spotify:track:{t}" for t in track_ids[:50]]
    elif playlist_id:
        body["context_uri"] = f"spotify:playlist:{playlist_id}"
    return _play_call(lambda sp: sp.request("PUT", "/me/player/play", json=body or None) and None)


@tool(ADD_ONCE, "Pause Spotify")
def spotify_pause() -> dict:
    """Pause Spotify."""
    return _play_call(lambda sp: sp.request("PUT", "/me/player/pause") and None)


@tool(ADD_ONCE, "Next song on Spotify")
def spotify_next() -> dict:
    """Skip to the next song on Spotify."""
    return _play_call(lambda sp: sp.request("POST", "/me/player/next") and None)


@tool(ADD_ONCE, "Queue on Spotify")
def spotify_queue(track_id: str) -> dict:
    """Add a song to the Spotify queue."""
    return _play_call(lambda sp: sp.request("POST", "/me/player/queue", params={"uri": f"spotify:track:{track_id}"}) and None)


# --- YouTube Music ------------------------------------------------------------------------------
@tool(READ, "YouTube Music playlists")
def ytm_list_playlists() -> dict:
    """YouTube Music playlists with song counts, checked live through the Mac (free; kept 5 minutes)."""
    with db.db() as con:
        return _ok(con, **_playlists(con, "ytm"))


@tool(READ, "YouTube Music playlist songs")
def ytm_get_playlist(playlist_id: str, limit: int = 100) -> dict:
    """The songs in a YouTube Music playlist, read now (free through the Mac, else a few units)."""
    with db.db() as con:
        _connected(con, "ytm")
        yt = _yt(con)
        try:
            items = yt.playlist_entries(playlist_id)
        finally:
            yt.close()
        con.commit()
        return _ok(con, total=len(items), songs=[show("ytm", t) for t in items[:max(1, limit)]], as_of=_live(time.time()))


@tool(READ, "YouTube Music liked songs")
def ytm_liked(limit: int = 50, offset: int = 0) -> dict:
    """YouTube Music liked songs, newest first: the newest 50 checked live through the Mac (free; kept
    5 minutes), older ones from the last sync. as_of says when; new_since_sync marks songs liked after it."""
    with db.db() as con:
        got, songs = _liked(con, "ytm", limit, offset)
        return _ok(con, total=got["total"], songs=songs, as_of=got["as_of"])


def _yt_write(action: str, fn, ids: list[str], detail: str, after=None) -> dict:
    ids = [i for i in dict.fromkeys(ids) if i][:50]
    if not ids:
        raise Refused("Give at least one YouTube video id.")
    with db.db() as con:
        _connected(con, "ytm")
        yt = _yt(con)
        res = {}
        try:
            def apply():
                res["n"] = fn(yt, ids)
                for i in ids:
                    if after:
                        after(con, i)
                _log(con, [(action, "ytm", detail, i, _label(db.track(con, "ytm", i) or {"title": i})) for i in ids])
            _locked(apply)
            route = "your Mac" if yt.free_writes else "official API"
        finally:
            yt.close()
        return _ok(con, done=res["n"], route=route)


@tool(ADD, "Like on YouTube Music")
def ytm_like(video_ids: list[str]) -> dict:
    """Like songs on YouTube Music only (the daily sync then likes them on Spotify too)."""
    def go(yt, ids):
        for v in ids:
            yt.like(v)
        return len(ids)
    return _yt_write("like", go, video_ids, "likes", lambda con, i: _set_like(con, "ytm", i, True))


@tool(REMOVE, "Unlike on YouTube Music")
def ytm_unlike(video_ids: list[str]) -> dict:
    """Take the like off on YouTube Music only (Spotify keeps its like; the sync won't re-like it here)."""
    def go(yt, ids):
        for v in ids:
            yt.unlike(v)
        return len(ids)
    return _yt_write("unlike", go, video_ids, "likes", lambda con, i: _set_like(con, "ytm", i, False))


@tool(ADD_ONCE, "Add to a YouTube Music playlist")
def ytm_add_to_playlist(playlist_id: str, video_ids: list[str]) -> dict:
    """Add songs to a YouTube Music playlist (if it is paired, the sync copies them to Spotify)."""
    return _yt_write("playlist_add", lambda yt, ids: _ytm_add(yt, playlist_id, ids), video_ids, playlist_id,
                     lambda con, i: _keep_out(con, "ytm", playlist_id, [i], False))


@tool(REMOVE, "Remove from a YouTube Music playlist")
def ytm_remove_from_playlist(playlist_id: str, video_ids: list[str]) -> dict:
    """Take songs out of a YouTube Music playlist (every copy). The sync will not add them back."""
    return _yt_write("playlist_remove", lambda yt, ids: yt.remove_from_playlist(playlist_id, ids), video_ids, playlist_id,
                     lambda con, i: _keep_out(con, "ytm", playlist_id, [i], True))


@tool(ADD_ONCE, "Create a YouTube Music playlist")
def ytm_create_playlist(name: str, description: str = "") -> dict:
    """Make a private YouTube Music playlist (the sync makes and pairs a Spotify copy once it has songs)."""
    with db.db() as con:
        _connected(con, "ytm")
        yt = _yt(con)
        made = {}
        try:
            def apply():
                made["id"] = yt.create_playlist(name.strip(), description)
                con.execute("INSERT OR REPLACE INTO playlists (service, service_id, name, owned, track_count, last_seen) VALUES ('ytm',?,?,1,0,?)",
                            (made["id"], name.strip(), time.time()))
                _log(con, [("playlist_create", "ytm", made["id"], None, name.strip())])
            _locked(apply)
        finally:
            yt.close()
        return _ok(con, id=made["id"], url=f"https://music.youtube.com/playlist?list={made['id']}")


@tool(READ, "YouTube Music link")
def ytm_open_link(video_id: str | None = None, playlist_id: str | None = None) -> dict:
    """A music.youtube.com link to open a song or playlist."""
    if not video_id and not playlist_id:
        raise Refused("Give a video_id or a playlist_id.")
    with db.db() as con:
        links = {}
        if video_id:
            links["song"] = url("ytm", video_id)
        if playlist_id:
            links["playlist"] = f"https://music.youtube.com/playlist?list={playlist_id}"
        return _ok(con, **links)


# --- stats --------------------------------------------------------------------------------------
@tool(READ, "Recently played")
def recent_plays(limit: int = 20, service: Literal["both", "spotify", "ytm"] = "both") -> dict:
    """Recently played songs: Spotify with exact times, YouTube Music by day (through the Mac). Checked
    live when the last look is over 5 minutes old; as_of says when."""
    with db.db() as con:
        looked = sync.refresh_plays(con)
        svcs = ("spotify", "ytm") if service == "both" else (service,)
        rows = con.execute(f"""SELECT p.played_at, p.precision, t.* FROM plays p JOIN tracks t ON t.service=p.service AND t.service_id=p.track_id
                               WHERE p.service IN ({','.join('?' * len(svcs))}) ORDER BY p.played_at DESC LIMIT ?""",
                           (*svcs, max(1, min(limit, 200)))).fetchall()
        return _ok(con, plays=[show(r["service"], dict(r) | {"id": r["service_id"], "artists": json.loads(r["artists"])},
                                    played=_when(r["played_at"]) if r["precision"] == "exact"
                                    else datetime.fromtimestamp(r["played_at"], config.TZ).strftime("%a %-d %b"))
                               for r in rows], as_of=_plays_as_of(con, looked))


def _plays_as_of(con, looked) -> str:
    out = _live(looked)
    if not ytm.can_read_history(con):
        out += " (YouTube Music history needs your Mac signed in, so it is not in this look)"
    return out


WINDOWS = {"week": 7, "month": 30, "short_term": 28, "medium_term": 182, "long_term": None, "all": None}


@tool(READ, "Top songs or artists")
def top(kind: Literal["tracks", "artists"] = "artists",
        range: Literal["short_term", "medium_term", "long_term", "week", "month", "all"] = "medium_term",
        service: Literal["spotify", "ytm", "both"] = "spotify", limit: int = 20) -> dict:
    """Top songs or artists. service=spotify with short_term (~4 weeks), medium_term (~6 months) or long_term
    uses Spotify's own ranking; anything else counts the plays logged here."""
    limit = max(1, min(limit, 50))
    with db.db() as con:
        if service == "spotify" and range in ("short_term", "medium_term", "long_term"):
            sp = _sp(con)
            cache = db.get(con, f"top_{range}")
            if not cache or time.time() - cache["at"] > 6 * 3600:
                cache = {"at": time.time(), "tracks": [spotify.norm(t) for t in sp.top("tracks", range, 20)],
                         "artists": [{"name": a["name"], "genres": a.get("genres", [])[:2],
                                      "image": (a.get("images") or [{}])[0].get("url")} for a in sp.top("artists", range, 20)]}
                db.put(con, f"top_{range}", cache)
            items = cache[kind][:limit]
            out = [show("spotify", t) for t in items] if kind == "tracks" else [{"name": a["name"], "genres": a.get("genres")}
                                                                                  for a in items]
            return _ok(con, source="Spotify's ranking", items=out)
        looked = sync.refresh_plays(con)
        days = WINDOWS.get(range)
        since = time.time() - days * 86400 if days else 0
        svcs = ("spotify", "ytm") if service == "both" else (service,)
        rows = con.execute(f"""SELECT p.service, p.track_id, t.title, t.artists, t.album, t.duration_ms, t.extra, COUNT(*) n FROM plays p
                               JOIN tracks t ON t.service=p.service AND t.service_id=p.track_id
                               WHERE p.played_at > ? AND p.service IN ({','.join('?' * len(svcs))})
                               GROUP BY p.service, p.track_id""", (since, *svcs)).fetchall()
        songs = _merge_plays(con, rows)
        if kind == "tracks":
            out = [show(g["service"], g["track"], plays=g["n"], by_service=g["by"]) for g in songs[:limit]]
        else:
            counts: dict[str, list] = {}
            for g in songs:
                for a in g["track"]["artists"][:1]:
                    k = matching.clean(a) or a.lower()
                    c = counts.setdefault(k, [a, 0, {}])
                    c[1] += g["n"]
                    for sv, n in g["by"].items():
                        c[2][sv] = c[2].get(sv, 0) + n
            out = [{"name": a, "plays": n, "by_service": by} for a, n, by in sorted(counts.values(), key=lambda x: -x[1])[:limit]]
        return _ok(con, source="plays logged here (YouTube Music counts a song once a day; a song heard on both "
                               "services counts as one)", since=_when(since) if since else "the start", items=out,
                   as_of=_plays_as_of(con, looked))


def _merge_plays(con, rows) -> list[dict]:
    """Play counts per song, one entry for a song matched across the two services (the Spotify side
    shown when there is one). Newest-heard order is not kept: most plays first."""
    groups: dict[str, dict] = {}
    for r in rows:
        t = dict(r) | {"id": r["track_id"], "artists": json.loads(r["artists"])}
        sid = r["track_id"] if r["service"] == "spotify" else _spotify_twin(con, r["track_id"])
        key = f"sp:{sid}" if sid else f"yt:{r['track_id']}"
        g = groups.get(key)
        if g is None:
            g = groups[key] = {"service": r["service"], "track": t, "n": 0, "by": {}}
        if r["service"] == "spotify" and g["service"] != "spotify":
            g["service"], g["track"] = "spotify", t
        g["n"] += r["n"]
        g["by"][r["service"]] = g["by"].get(r["service"], 0) + r["n"]
    if any(g["service"] == "ytm" and k.startswith("sp:") for k, g in groups.items()):
        for k, g in groups.items():
            if g["service"] == "ytm" and k.startswith("sp:"):
                sp = db.track(con, "spotify", k[3:])
                if sp:
                    g["service"], g["track"] = "spotify", sp
    return sorted(groups.values(), key=lambda g: -g["n"])


def _spotify_twin(con, vid) -> str | None:
    r = con.execute("SELECT spotify_id FROM track_matches WHERE ytm_id=? AND status='ok' AND spotify_id IS NOT NULL "
                    "ORDER BY from_service='ytm' DESC LIMIT 1", (vid,)).fetchone()
    return r["spotify_id"] if r else None


@tool(READ, "Like history")
def like_history(days: int = 30, service: Literal["both", "spotify", "ytm"] = "both", limit: int = 50) -> dict:
    """Songs liked and unliked in the last days (by you, or added by the sync), newest first, with what a
    live look at the newest liked songs found since the last sync (new_since_sync). counts covers every
    song in the period; the lists show the newest limit (at most 500)."""
    since = time.time() - max(1, min(days, 3650)) * 86400
    with db.db() as con:
        svcs = ("spotify", "ytm") if service == "both" else (service,)
        q = ",".join("?" * len(svcs))
        def rows(sql):
            return [show(r["service"], dict(r) | {"id": r["service_id"], "artists": json.loads(r["artists"])},
                         at=_when(r["at"]), by_sync=bool(r["by_sync"]))
                    for r in con.execute(sql, (since, *svcs)).fetchall()]
        liked = rows(f"""SELECT t.*, COALESCE(l.liked_at, l.first_seen) at, l.by_sync FROM likes l JOIN tracks t ON t.service=l.service
                         AND t.service_id=l.track_id WHERE COALESCE(l.liked_at, l.first_seen) > ? AND l.service IN ({q})
                         ORDER BY at DESC""")
        removed = rows(f"""SELECT t.*, l.removed_at at, l.by_sync FROM likes l JOIN tracks t ON t.service=l.service
                           AND t.service_id=l.track_id WHERE l.removed_at > ? AND l.service IN ({q}) ORDER BY at DESC""")
        as_of = {}
        for sv in svcs:   # what the live look saw since the last sync
            got = _liked_now(con, sv)
            as_of[sv] = got["as_of"]
            new = [show(sv, t, at=_when(a) if a else "since the last sync", by_sync=False, new_since_sync=True)
                   for t, a, n in got["items"] if n and (a is None or a > since)]
            liked = new + liked
            removed = [show(sv, t, at="since the last sync", by_sync=False, new_since_sync=True)
                       for t, _ in got["gone"]] + removed
        def count(xs):
            out = {}
            for x in xs:
                k = f"{x['service']}_{'by_sync' if x['by_sync'] else 'by_you'}"
                out[k] = out.get(k, 0) + 1
            return out
        n = max(1, min(limit, 500))
        return _ok(con, counts={"liked": count(liked), "unliked": count(removed)}, liked=liked[:n], unliked=removed[:n],
                   as_of=as_of)


@tool(READ, "Library summary")
def library_summary() -> dict:
    """How big the library is on each side, pairing and review counts, plays logged."""
    from . import web
    with db.db() as con:
        likes = {r["service"]: r["n"] for r in con.execute(
            "SELECT service, COUNT(*) n FROM likes WHERE removed_at IS NULL GROUP BY service")}
        lists = {r["service"]: r["n"] for r in con.execute(
            "SELECT service, COUNT(*) n FROM playlists WHERE owned=1 GROUP BY service")}
        plays = {r["service"]: r["n"] for r in con.execute("SELECT service, COUNT(*) n FROM plays GROUP BY service")}
        first = con.execute("SELECT MIN(played_at) FROM plays").fetchone()[0]
        live, as_of = {}, {}
        for sv in ("spotify", "ytm"):
            got = _liked_now(con, sv)
            as_of[sv] = got["as_of"]
            if got["as_of"].startswith("checked live"):
                live[sv] = got["total"]
        likes = {**likes, **live}
        return _ok(con, liked_songs=likes, liked_as_of=as_of, own_playlists=lists,
                   paired_playlists=con.execute("SELECT COUNT(*) FROM playlist_links WHERE enabled=1").fetchone()[0],
                   matched_songs=con.execute("SELECT COUNT(*) FROM track_matches WHERE status='ok'").fetchone()[0],
                   waiting_in_review=web._review_count(con), plays_logged=plays, plays_since=_when(first),
                   spotify_account=(db.get(con, "spotify_user") or {}).get("name"))


# --- sync ---------------------------------------------------------------------------------------
@tool(READ, "Sync status")
def sync_status() -> dict:
    """Is a sync running, the last runs, what is waiting (and why), the Mac relay and quotas."""
    from . import web
    with db.db() as con:
        runs = [{"id": r["id"], "kind": "preview" if r["dry_run"] else "sync", "status": r["status"],
                 "started": _when(r["started"]), "finished": _when(r["finished"]),
                 "changes": {k: v for k, v in json.loads(r["summary"] or "{}").items()
                             if k in ("liked_on_ytm", "liked_on_spotify", "added_to_ytm_playlists", "added_to_spotify_playlists",
                                      "playlists_created_on_ytm", "playlists_created_on_spotify")},
                 "notes": json.loads(r["summary"] or "{}").get("notes", [])[:5], "error": (r["error"] or "")[:200] or None}
                for r in con.execute("SELECT * FROM sync_runs WHERE kind='sync' ORDER BY id DESC LIMIT 5")]
        rl = db.get(con, "ytm_relay") or {}
        return _ok(con, running=web.progress(con), last_runs=runs,
                   waiting=[f"{w['text']} ({w['sub']})" for w in web.waiting(con)],
                   next_daily_sync=_when(jobs.next_sync_at(datetime.now(config.TZ)).timestamp()),
                   mac_relay={"online": rl.get("online"), "signin": rl.get("signin"), "checked": _when(rl.get("at")),
                              **({"live_look": fresh.why["mac"]} if fresh.why.get("mac") else {})}
                   if relay.configured() else "not set up",
                   connected={"spotify": bool(db.get(con, "spotify_token")), "ytm": bool(db.get(con, "ytm_auth"))},
                   review=web._review_count(con))


def _start(dry: bool) -> dict:
    from . import web
    with db.db() as con:
        if not all(jobs.connected(con)):
            raise Refused("Connect Spotify and YouTube Music on Setup first.")
        if web.running():
            raise Busy()
        if not dry and not jobs.first_sync_done(con):
            raise Refused("The first real sync is started from the Home page, after a preview.")

    def go():
        try:
            jobs.run_locked(sync.run_sync, dry)
        except Exception:  # noqa: BLE001 - stored in the run row
            pass
    threading.Thread(target=go, daemon=True).start()
    time.sleep(1)
    with db.db() as con:
        return _ok(con, started=True, kind="preview" if dry else "sync", progress=web.progress(con),
                   note="Runs in the background; sync_status shows progress and the result.")


@tool(READ, "Preview a sync")
def preview_sync() -> dict:
    """Start a preview: lists what a sync would change, changes nothing on Spotify or YouTube Music."""
    return _start(True)


@tool(ADD_ONCE, "Run a sync now")
def run_sync() -> dict:
    """Start a real sync now (add-only: likes and playlist songs are copied across, nothing removed)."""
    return _start(False)


@tool(READ, "Songs waiting in Review")
def list_review(limit: int = 10) -> dict:
    """Unsure matches waiting for a decision: each song with up to 3 candidates on the other service."""
    from . import web
    with db.db() as con:
        rows, total = web.review_rows(con)
        out = []
        for r in rows[:max(1, min(limit, 50))]:
            fs = r["m"]["from_service"]
            osvc = "ytm" if fs == "spotify" else "spotify"
            out.append({"from_service": fs, "source_id": r["m"]["source_id"], "song": show(fs, r["src"]),
                        "candidates": [show(osvc, c, score=c.get("score")) for c in r["cands"]],
                        "same_song_also": r["also"]})
        return _ok(con, total=total, items=out)


@tool(ADD, "Decide a Review item")
def resolve_review(from_service: Service, source_id: str, choice: str | None = None) -> dict:
    """Settle a Review item: choice = the candidate id that is the same song, or empty for “no match”.
    The next sync then likes / adds it on the other side."""
    from . import web
    with db.db() as con:
        rows, _ = web.review_rows(con)
        row = next((r for r in rows if r["m"]["from_service"] == from_service and r["m"]["source_id"] == source_id), None)
        if not row:
            raise Refused("That song is not waiting in Review (list_review shows what is).")
        offered = {c["id"] for c in row["cands"]} | {c.get("id") for s in [source_id, *row["also"]]
                                                     for c in json.loads((matching.cached(con, from_service, s) or {}).get("candidates") or "[]")}
        if choice and choice not in offered:
            raise Refused("Pick one of the candidates shown by list_review.")

        def apply():
            for s in [source_id, *row["also"][:5]]:
                matching.resolve(con, from_service, s, choice or None)
            _log(con, [("review", "ytm" if from_service == "spotify" else "spotify", "review", choice,
                        f"{_label(row['src'])} → {'no match' if not choice else choice}")])
        _locked(apply)
        return _ok(con, decided=len(row["also"]) + 1, match=choice)


@tool(ADD, "Switch a playlist pair on or off")
def toggle_playlist_pair(key: str, on: bool) -> dict:
    """Switch syncing of one playlist on or off. key from list_playlist_pairs (sp:<id> or yt:<id>)."""
    side, _, pid = key.partition(":")
    if side not in ("sp", "yt") or not pid.strip():
        raise Refused("key looks like sp:<spotify id> or yt:<youtube id> (see list_playlist_pairs).")
    with db.db() as con:
        col = "spotify_id" if side == "sp" else "ytm_id"
        if not con.execute(f"UPDATE playlist_links SET enabled=? WHERE {col}=?", (int(on), pid)).rowcount:
            prefs = db.get(con, "playlist_prefs") or {}
            prefs[key] = on
            db.put(con, "playlist_prefs", prefs)
        con.commit()
        return _ok(con, key=key, on=on, note="Applies from the next sync.")
