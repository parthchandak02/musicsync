"""Web UI. Signed in by the app's own password page (MUSICSYNC_AUTH=password) or by a reverse proxy
in front (MUSICSYNC_AUTH=proxy). POSTs check the Origin header; OAuth callbacks check a one-time state."""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import secrets
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from jinja2 import Environment, FileSystemLoader, select_autoescape

from . import config, db, guide, jobs, matching, oauth, relay, spotify, stats, sync, ytm

HERE = Path(__file__).parent
TZ = config.TZ

@asynccontextmanager
async def lifespan(_app):
    with db.db() as con:
        ytm.migrate_settings(con)  # create / migrate the database
        con.execute("UPDATE sync_runs SET status='error', finished=?, error='Stopped: the app restarted during this run' "
                    "WHERE status='running'", (time.time(),))
        con.commit()
    if config.SCHEDULER:
        jobs.start_scheduler()
    if config.MCP:
        from . import mcp_server
        async with mcp_server.running():
            yield
    else:
        yield


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
env = Environment(loader=FileSystemLoader(HERE / "templates"), autoescape=select_autoescape())
if config.MCP:   # the Claude connector: /mcp with OAuth (oauth.py), tools in mcp_server.py
    from starlette.routing import Route

    from . import mcp_server
    app.include_router(oauth.router)
    app.router.routes.append(Route("/mcp", endpoint=oauth.BearerGuard(mcp_server.Endpoint()), methods=["GET", "POST", "DELETE"]))


def when(ts):
    if not ts:
        return "–"
    d = datetime.fromtimestamp(ts, TZ)
    today = datetime.now(TZ).date()
    gap = (d.date() - today).days
    day = "Today" if gap == 0 else "Yesterday" if gap == -1 else "Tomorrow" if gap == 1 else d.strftime("%-d %b")
    return f"{day}, {d.strftime('%-I:%M %p')} {d.tzname()}"


env.filters["when"] = when


def ago(ts):
    if not ts:
        return "never"
    m = int((time.time() - ts) // 60)
    return "just now" if m < 1 else f"{m} min ago" if m < 60 else f"{m // 60} h ago" if m < 48 * 60 else when(ts)


env.filters["ago"] = ago
env.filters["plain"] = guide.plain
env.filters["fix"] = guide.fix
env.filters["clock"] = lambda ms: f"{ms // 60000}:{ms // 1000 % 60:02d}"
env.filters["duration"] = stats.length
env.filters["n"] = lambda n, word: (f"{n:,}" if isinstance(n, int) else f"{n}") + f" {word}" + ("" if n == 1 else "s")
env.filters["fromjson"] = lambda s: json.loads(s) if s else {}
env.globals.update(RELAY=relay.configured(), BASE_URL=config.BASE_URL, LOCAL=config.BASE_URL.startswith("http://127.0.0.1"), AUTH=config.AUTH, sync_at=config.sync_time_label)


def page(name, **ctx):
    return HTMLResponse(env.get_template(name).render(**ctx))


def back_with(msg: str, to="/settings"):
    return RedirectResponse(f"{to}?msg={quote(msg[:200])}", status_code=303)


# --- sign-in --------------------------------------------------------------------------------------
COOKIE = "musicsync_session"
MAX_AGE = 30 * 24 * 3600
PUBLIC = ("/static/", "/login", "/api/health", "/apple-touch-icon.png")
# The connector's own endpoints: /mcp checks its bearer token, the OAuth ones are called by Claude's
# servers (no cookie, another Origin). /oauth/authorize signs the person in itself.
CONNECTOR = ("/.well-known/", "/oauth/token", "/oauth/register", "/oauth/revoke")
_tries: dict[str, list[float]] = {}


def _token() -> str:
    key = config.secret_key() + config.PASSWORD.encode()
    with db.db() as con:
        epoch = db.get(con, "session_epoch") or 0   # raised on sign-out: older cookies stop working
    return hmac.new(key, f"signed-in:{epoch}".encode(), hashlib.sha256).hexdigest()


def signed_in(request: Request) -> bool:
    if config.AUTH == "proxy":
        return True
    return bool(config.PASSWORD) and hmac.compare_digest(request.cookies.get(COOKIE, ""), _token())


def _ip(request: Request) -> str:
    return request.client.host if request.client else "?"


@app.get("/login", response_class=HTMLResponse)
def login_page(next: str = "/", msg: str = ""):
    return page("login.html", next=next if next.startswith("/") and not next.startswith("//") else "/", msg=msg,
                no_password=not config.PASSWORD)


@app.post("/login")
def login(request: Request, password: str = Form(""), next: str = Form("/")):
    ip, now = _ip(request), time.time()
    recent = [t for t in _tries.get(ip, []) if now - t < 600]
    _tries[ip] = recent
    if len(recent) >= 10:
        return RedirectResponse("/login?msg=" + quote("Too many tries. Wait 10 minutes."), status_code=303)
    if not config.PASSWORD or not hmac.compare_digest(password.encode(), config.PASSWORD.encode()):
        recent.append(now)
        return RedirectResponse(f"/login?next={quote(next)}&msg=" + quote("Wrong password."), status_code=303)
    nxt = next if next.startswith("/") and not next.startswith("//") else "/"
    resp = RedirectResponse(nxt, status_code=303)
    resp.set_cookie(COOKIE, _token(), max_age=MAX_AGE, httponly=True, secure=config.SECURE_COOKIES, samesite="lax")
    return resp


@app.post("/logout")
def logout():
    with db.db() as con:
        db.put(con, "session_epoch", (db.get(con, "session_epoch") or 0) + 1)
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(COOKIE)
    return resp


@app.middleware("http")
async def guard(request: Request, call_next):
    path = request.url.path
    # http://localhost is this same app, but the sign-in cookie and Spotify's return address belong to 127.0.0.1
    if request.method == "GET" and request.url.hostname == "localhost" and config.BASE_URL == f"http://127.0.0.1:{request.url.port or 80}":
        return RedirectResponse(config.BASE_URL + path + (f"?{request.url.query}" if request.url.query else ""), status_code=307)
    if config.MCP and (path == "/mcp" or path.startswith(CONNECTOR)):
        resp = await call_next(request)
        resp.headers.setdefault("x-content-type-options", "nosniff")
        return resp
    if request.method == "POST":
        origin = request.headers.get("origin")
        if origin and origin.rstrip("/") != config.BASE_URL and origin != f"{request.url.scheme}://{request.url.netloc}":
            return JSONResponse({"error": "bad origin"}, status_code=403)
    own = config.MCP and path == "/oauth/authorize"
    if not own and not path.startswith(PUBLIC) and not signed_in(request):
        if request.method == "GET":
            return RedirectResponse(f"/login?next={quote(path)}", status_code=303)
        return JSONResponse({"error": "sign in first"}, status_code=401)
    resp = await call_next(request)
    resp.headers.setdefault("x-robots-tag", "noindex")
    resp.headers.setdefault("referrer-policy", "same-origin")
    resp.headers.setdefault("x-frame-options", "DENY")
    resp.headers.setdefault("x-content-type-options", "nosniff")
    resp.headers.setdefault("content-security-policy",
                            "default-src 'self'; img-src 'self' https: data:; style-src 'self'; "
                            f"script-src 'self' {config.EXTRA_SCRIPT_SRC}; connect-src 'self' {config.EXTRA_SCRIPT_SRC}; "
                            "frame-ancestors 'none'; form-action 'self' https://accounts.spotify.com")
    if path.startswith("/static/"):
        resp.headers["cache-control"] = "public, max-age=86400"
    return resp


# --- running the sync from the page -----------------------------------------------------------
def running() -> bool:
    with db.db() as con:
        r = con.execute("SELECT 1 FROM sync_runs WHERE kind='sync' AND status='running' AND started > ?",
                        (time.time() - 3 * 3600,)).fetchone()
        return bool(r)


AFTER_SYNC = ("/", "/library", "/setup/first-sync", "/setup/done")   # pages with a sync button


@app.post("/sync")
def start_sync(dry: str = Form("1"), next: str = Form("/")):
    with db.db() as con:
        if not all(jobs.connected(con)):
            return back_with("Connect Spotify and YouTube Music first.")
    if not running():
        def go():
            try:
                jobs.run_locked(sync.run_sync, dry != "0")   # only an explicit 0 writes
            except Exception:  # noqa: BLE001 - stored in the run row
                pass
        threading.Thread(target=go, daemon=True).start()
        time.sleep(0.5)
    return RedirectResponse(next if next in AFTER_SYNC else "/", status_code=303)


# --- pages ------------------------------------------------------------------------------------
def _mask(v: str | None) -> str | None:
    if not v:
        return None
    return v[:6] + "…" + v[-4:] if len(v) > 14 else v[:3] + "…"


SPOTIFY_LASTS = 180 * 86400   # a Spotify sign-in ends 6 months after it was given; using it does not extend it
CAN = {"user-library-read": "See your liked songs", "user-library-modify": "Like songs", "playlist-read-private": "See your private playlists",
       "playlist-read-collaborative": "See shared playlists", "playlist-modify-private": "Change your private playlists",
       "playlist-modify-public": "Change your public playlists", "user-read-private": "See your account name and plan", "user-top-read": "See your top artists and songs",
       "user-read-recently-played": "See what you played", "user-read-playback-state": "See what is playing",
       "user-modify-playback-state": "Play, pause and skip", "user-read-currently-playing": "See what is playing"}


def status(con):
    sp_app = db.get(con, "spotify_app") or {}
    yt_app = db.get(con, "ytm_app") or {}
    yt_auth = db.get(con, "ytm_auth")
    return {
        "spotify_app": bool(sp_app.get("client_id")),
        "spotify_id_masked": _mask(sp_app.get("client_id")),
        "spotify": db.get(con, "spotify_user"),
        "spotify_until": db.get(con, "spotify_signed_in") + SPOTIFY_LASTS if db.get(con, "spotify_signed_in") else None,
        "ytm_app": bool(yt_app.get("client_id")),
        "ytm_id_masked": _mask(yt_app.get("client_id")),
        "ytm": yt_auth and yt_auth["kind"],
        "ytm_check": db.get(con, "ytm_check") if yt_auth else None,
        "ytm_ok": bool(yt_auth) and (db.get(con, "ytm_check") or {}).get("ok", False),
        "ytm_pending": db.get(con, "ytm_pending"),
        "ytm_quota": ytm.quota(con),
        "ytm_quota_stop": ytm.STOP_AT,
        "headers": bool(db.get(con, "ytm_headers")),
        "spotify_search_wait": (db.get(con, "spotify_search_wait") or 0) if (db.get(con, "spotify_search_wait") or 0) > time.time() else None,
        "headers_check": db.get(con, "ytm_headers_check"),
        "relay": {"configured": relay.configured(), **(db.get(con, "ytm_relay") or {})} if relay.configured() else None,
    }


def relay_ok(con) -> bool:
    """YouTube Music goes through the Mac: relay online and signed in there."""
    r = db.get(con, "ytm_relay") or {}
    return relay.configured() and bool(r.get("online")) and r.get("signin") == "signed_in"


def progress(con) -> dict | None:
    """The running sync's live line: phase, counts and a time left, or None when nothing runs."""
    run = con.execute("SELECT id, dry_run, started FROM sync_runs WHERE kind='sync' AND status='running' AND started > ? "
                      "ORDER BY id DESC LIMIT 1", (time.time() - 3 * 3600,)).fetchone()
    if not run:
        return None
    p = db.get(con, "sync_progress") or {}
    if p.get("run_id") != run["id"]:
        p = {"phase": "Syncing now", "done": 0, "total": 0}
    out = {"running": True, "run_id": run["id"], "dry": bool(run["dry_run"]), "phase": p.get("phase") or "Syncing now",
           "detail": p.get("detail") or "", "done": p.get("done", 0), "total": p.get("total", 0),
           "route": "mac" if relay_ok(con) else "official", "eta": ""}
    span, did = (p.get("at", 0) - p.get("since", 0)), out["done"] - p.get("done0", 0)
    if out["total"] and did > 0 and span > 5:
        mins = (out["total"] - out["done"]) * span / did / 60
        out["eta"] = "under a minute left" if mins < 1 else f"about {round(mins)} min left" if mins < 90 \
            else f"about {mins / 60:.1f} hours left"
    out["count"] = f"{out['done']:,} of {out['total']:,}" if out["total"] else ""
    return out


def _prog():
    with db.db() as con:
        return progress(con)


@app.get("/api/progress")
def api_progress():
    with db.db() as con:
        return progress(con) or {"running": False}


@app.get("/", response_class=HTMLResponse)
def home(msg: str = ""):
    with db.db() as con:
        st = status(con)
        runs = [dict(r) for r in con.execute("SELECT * FROM sync_runs WHERE kind='sync' ORDER BY id DESC LIMIT 12")]
        if not runs and not st["spotify_app"] and not st["spotify"] and not st["ytm_app"] and not st["ytm"]:
            return RedirectResponse("/setup", status_code=303)   # nothing here yet: straight to setup
        likes = {r["service"]: r["n"] for r in con.execute(
            "SELECT service, COUNT(*) n FROM likes WHERE removed_at IS NULL GROUP BY service")}
        links = sum(r["on"] for r in _playlist_rows(con)[0])   # the same count as Library's
        last = con.execute("SELECT MAX(finished) FROM sync_runs WHERE kind='sync' AND dry_run=0 AND status='ok'").fetchone()[0]
        wait, prog, mac = waiting(con), progress(con), relay_ok(con)
        top = (db.get(con, "top_medium_term") or {}).get("artists", [])[:6]   # what Stats last read; never asked from here
        newest = newest_likes(con, 12)
    real = next((r for r in runs if not r["dry_run"] and r["status"] != "running"), None)
    unmatched = next((s["likes_none"] for r in runs if not r["dry_run"] and r["status"] == "ok"
                      and "likes_none" in (s := json.loads(r["summary"] or "{}"))), 0)
    connected = bool(st["spotify"]) and st["ytm_ok"]
    state = ("running" if prog else "connect" if not connected else "first" if not last and not (real and real["status"] == "error")
             else "failed" if real and real["status"] == "error" else "waiting" if wait else "ok")
    return page("home.html", st=st, runs=runs, likes=likes, links=links, unmatched=unmatched, wait=wait, is_running=bool(prog), prog=prog, mac=mac,
                soon=st["spotify_until"] if st["spotify_until"] and st["spotify_until"] - time.time() < 14 * 86400 else None, first=not last, last=last, state=state, failed=real, connected=connected, top=top, newest=newest, msg=msg, nav="home")


def newest_likes(con, n: int) -> list[dict]:
    """The songs liked last on either service, each song once."""
    out: dict[tuple, dict] = {}
    for r in con.execute("""SELECT t.title, t.artists, t.extra FROM likes l JOIN tracks t ON t.service=l.service AND t.service_id=l.track_id
                            WHERE l.removed_at IS NULL ORDER BY COALESCE(l.liked_at, l.first_seen) DESC, l.rowid DESC LIMIT ?""", (n * 4,)):
        artists = stats._credits(stats._json(r["artists"], []))
        key = (matching.clean(r["title"]), (artists or [""])[0].casefold())
        if key not in out:
            out[key] = {"title": r["title"], "artists": artists, "image": cover(r["extra"])}
    return list(out.values())[:n]


def waiting(con) -> list[dict]:
    """Work that is queued or paused right now, in plain words, for Home and the run pages."""
    now = datetime.now(TZ)
    q = ytm.quota(con)
    # each number from the newest run that could work it out (a run without YouTube allowance may not)
    recent = [(r["dry_run"], json.loads(r["summary"] or "{}")) for r in con.execute(
        "SELECT dry_run, summary FROM sync_runs WHERE kind='sync' AND status='ok' ORDER BY id DESC LIMIT 6")]
    full = [x for x in recent if "spotify_likes" in x[1]]
    s = full[0][1] if full else {}
    real = next((x[1] for x in recent if not x[0] and "spotify_likes" in x[1]), {})
    nxt = jobs.next_sync_at(now)
    next_run = when(nxt.timestamp())
    out = []
    queued = real.get("ytm_pending", 0)
    newer_preview = bool(full and full[0][0])
    ready = s.get("ytm_planned", 0) if newer_preview else 0
    left = max(0, ytm.STOP_AT - q["used"])
    mac = relay_ok(con)
    now_running = progress(con) is not None
    route = "Going through your Mac now (no daily limit)" if now_running else f"Through your Mac at the next run, {next_run} (no daily limit)"
    if mac:
        # the newest plan: a preview newer than the last real run replaces its count (even when it is 0)
        n = ready if newer_preview else queued
        if n:
            out.append({"kind": "yt", "text": f"{n:,} YouTube Music changes to make", "sub": route})
        if s.get("ytm_to_search"):
            out.append({"kind": "yt", "text": f"{s['ytm_to_search']:,} Spotify songs still to find on YouTube",
                        "sub": route + (" · about 1 a second" if not now_running else "")})
    else:
        if queued:
            out.append({"kind": "yt", "text": f"{queued:,} YouTube Music changes wait for YouTube’s daily allowance",
                        "sub": f"Next run {next_run}"})
        elif ready and left < 50:
            out.append({"kind": "yt", "text": f"{ready:,} YouTube Music changes are ready",
                        "sub": f"Today’s YouTube allowance is used up · next run {next_run}"})
        elif left < 50 and db.get(con, "ytm_auth"):
            out.append({"kind": "yt", "text": "YouTube Music waits for tomorrow’s allowance",
                        "sub": f"Today’s is used up · next run {next_run}"})
        if s.get("ytm_to_search"):
            out.append({"kind": "yt", "text": f"{s['ytm_to_search']:,} Spotify songs still to find on YouTube",
                        "sub": "About 60 a day, within YouTube’s allowance"})
    wait = db.get(con, "spotify_search_wait") or 0
    later = s.get("spotify_to_search", s.get("likes_later", 0) + s.get("playlist_later", 0))
    if later:
        per_day = spotify.SEARCHES_PER_DAY
        first = max(time.time(), wait)
        if time.time() - (db.get(con, "catchup_checked_at") or 0) < 3600:   # catch-up check is on: soon after
            start = first
        else:   # only the daily run
            start = jobs.next_sync_at(datetime.fromtimestamp(first, TZ)).timestamp()
        done = datetime.fromtimestamp(start + (math.ceil(later / per_day) - 1) * 86400, TZ)
        out.append({"kind": "sp", "text": f"Spotify: {later:,} songs left to find",
                    "sub": f"About {per_day} a day (Spotify’s limit) · next batch {when(start)} · "
                           f"done by {done.strftime('%a %-d %b')}"})
    elif wait > time.time():
        out.append({"kind": "sp", "text": "Spotify search is paused", "sub": f"Until {when(wait)}"})
    if out and not mac:   # the official API is in use: its daily allowance is what paces YouTube Music
        out.append({"kind": "", "text": f"Backup route: YouTube allowance today {q['used']:,} of {ytm.STOP_AT:,} used",
                    "sub": "Your Mac isn’t reachable or signed in, so the official route is used · resets at midnight Pacific"})
    return out


def _split(detail: str):
    """Playlist actions carry "playlist<TAB>song" (older runs: "playlist: song")."""
    if "\t" in detail:
        return detail.split("\t", 1)
    name, sep, song = detail.partition(": ")
    return (name, song) if sep else ("", detail)


@app.get("/runs/{run_id}", response_class=HTMLResponse)
def run_page(run_id: int):
    with db.db() as con:
        run = con.execute("SELECT * FROM sync_runs WHERE id=?", (run_id,)).fetchone()
        if not run:
            raise HTTPException(404)
        actions = [dict(r) for r in con.execute("SELECT * FROM sync_actions WHERE run_id=? ORDER BY id", (run_id,))]
        plan = db.get(con, "playlist_plan") or {}
        latest = con.execute("SELECT MAX(id) FROM sync_runs WHERE kind='sync'").fetchone()[0]
        wait = waiting(con) if run_id == latest else []
        later = con.execute("SELECT MAX(id) FROM sync_runs WHERE kind='sync' AND dry_run=0 AND status='ok'").fetchone()[0] or 0
        in_setup, connected = not guide.synced(con), all(jobs.connected(con))
    likes: dict[str, list] = {"spotify": [], "ytm": []}
    lists: dict[tuple, dict] = {}
    for a in actions:
        if a["action"] == "like":
            likes.setdefault(a["service"], []).append(a["detail"])
        elif a["action"] in ("playlist_add", "playlist_create", "playlist_link"):
            name = a["detail"] if a["action"] != "playlist_add" else _split(a["detail"])[0]
            g = lists.setdefault((name, a["service"] if a["service"] != "both" else "spotify"),
                                 {"name": name, "to": a["service"], "created": False, "paired": False, "songs": []})
            if a["action"] == "playlist_create":
                g["created"] = True
            elif a["action"] == "playlist_link":
                g["paired"] = True
            else:
                g["songs"].append(_split(a["detail"])[1])
    pending = {}
    if plan.get("run_id") == run_id:
        for r in plan["rows"]:
            if r.get("pending_yt"):
                pending[r["name"]] = r["pending_yt"]
    for (name, svc), g in lists.items():
        if svc == "ytm":
            g["pending"] = pending.pop(name, 0)
    for name, n in pending.items():
        lists[(name, "ytm")] = {"name": name, "to": "ytm", "created": False, "paired": False, "songs": [], "pending": n}
    groups = sorted(lists.values(), key=lambda g: (-len(g["songs"]) - g.get("pending", 0), g["name"].lower()))
    prog = _prog()
    return page("run.html", newest=run_id == latest and connected and not prog, in_setup=in_setup, outdated=later if later > run_id else None, run=dict(run), likes=likes, lists=groups, wait=wait, prog=prog,
                is_running=bool(prog) and prog["run_id"] == run_id, nav="home")


@app.get("/review")
def old_review():
    return RedirectResponse("/library/check", status_code=302)


@app.get("/library/check", response_class=HTMLResponse)
def check_page():
    with db.db() as con:
        rows, total = review_rows(con)
    for r in rows:
        r["cands"].sort(key=lambda c: -matching.score(r["src"], c))   # closest first
    return page("check.html", rows=rows, total=total, nav="library")


def review_rows(con) -> tuple[list[dict], int]:
    """Review cards (newest first, up to 200) and how many songs wait in all; also the connector's list."""
    rows = []
    for r in con.execute("SELECT * FROM track_matches WHERE status='review' ORDER BY updated DESC LIMIT 200"):
        src = db.track(con, r["from_service"], r["source_id"])
        if src:
            seen, cands = set(), []
            for c in json.loads(r["candidates"] or "[]"):   # same song listed twice by the search: show once
                k = (matching.clean(c.get("title", "")), tuple(sorted(matching.clean(a) for a in db.uniq(c.get("artists")))))
                if matching.score(src, c) < matching.REVIEW:   # another song or artist: never offered
                    continue
                if k not in seen:
                    seen.add(k)
                    cands.append({**c, "artists": db.uniq(c.get("artists"))})
            rows.append({"m": dict(r), "src": src, "cands": cands, "also": []})
    rows = _merge_same_song(rows)
    for row in rows:
        row["cands"] = row["cands"][:3]
    total = _review_count(con) - sum(len(r["also"]) for r in rows)   # a song liked twice is one card
    return rows, total


def _merge_same_song(rows: list[dict]) -> list[dict]:
    """One card for a song liked twice (a single and its album copy, a few seconds apart): the
    choice is applied to every copy."""
    out = []
    for row in rows:
        s = row["src"]
        key = (row["m"]["from_service"], matching.split(s["title"])[0], tuple(sorted(matching._artists(s["artists"]))))
        twin = next((o for o in out if o["key"] == key and abs((o["src"].get("duration_ms") or 0) - (s.get("duration_ms") or 0)) <= 5000), None)
        if twin:
            twin["also"].append(row["m"]["source_id"])
            have = {c["id"] for c in twin["cands"]}
            twin["cands"] += [c for c in row["cands"] if c["id"] not in have]
            twin["cands"].sort(key=lambda c: -matching.score(twin["src"], c))
        else:
            out.append({**row, "key": key})
    return out


def _review_count(con) -> int:
    return con.execute("""SELECT COUNT(*) FROM track_matches m JOIN tracks t ON t.service=m.from_service AND t.service_id=m.source_id
                          WHERE m.status='review'""").fetchone()[0]


@app.post("/review")
def review_decide(from_service: str = Form(...), source_id: str = Form(...), choice: str = Form(""),
                  also: list[str] = Form([])):
    with db.db() as con:
        rows = [r for r in (matching.cached(con, from_service, sid) for sid in [source_id, *also[:5]])
                if r and r["status"] == "review"]
        if not rows:
            return RedirectResponse("/library/check", status_code=303)
        offered = {c.get("id") for r in rows for c in json.loads(r["candidates"] or "[]")}
        if choice and choice not in offered:
            raise HTTPException(400, "Pick one of the songs shown.")
        for r in rows:   # the same song liked twice: one choice for both copies
            matching.resolve(con, from_service, r["source_id"], choice or None)
    return RedirectResponse("/library/check", status_code=303)


def _playlist_rows(con):
    """The pairing plan from the last sync or preview (no API calls). Before any, pair by name
    from what is known; settings switched since then are applied on top."""
    plan = db.get(con, "playlist_plan")
    if plan:
        rows = [dict(r) for r in plan["rows"]]
    else:
        rows = []
        known = {s: {r["service_id"]: dict(r) for r in con.execute("SELECT * FROM playlists WHERE service=? AND owned=1", (s,))}
                 for s in ("spotify", "ytm")}

        def count(service, pid):
            if (known[service].get(pid) or {}).get("track_count") is not None:
                return known[service][pid]["track_count"]
            r = con.execute("SELECT items FROM playlist_snapshots WHERE service=? AND playlist_id=? ORDER BY taken DESC LIMIT 1",
                            (service, pid)).fetchone()
            return len(json.loads(r["items"])) if r else None

        # after a real sync, a YouTube playlist still unpaired had no songs found on Spotify
        synced = con.execute("SELECT 1 FROM sync_runs WHERE kind='sync' AND dry_run=0 AND status='ok'").fetchone()
        used_sp, used_yt = set(), set()
        for l in con.execute("SELECT * FROM playlist_links"):
            used_sp.add(l["spotify_id"]); used_yt.add(l["ytm_id"])
            rows.append({"key": f"sp:{l['spotify_id']}", "name": l["name"], "sp_id": l["spotify_id"], "yt_id": l["ytm_id"],
                         "sp_count": count("spotify", l["spotify_id"]), "yt_count": count("ytm", l["ytm_id"]),
                         "status": "paired" if l["enabled"] else "off", "pending_yt": 0})
        yt_by = {" ".join(p["name"].lower().split()): pid for pid, p in known["ytm"].items() if pid not in used_yt}
        for sid, p in known["spotify"].items():
            if sid in used_sp:
                continue
            yid = None if synced else yt_by.get(" ".join(p["name"].lower().split()))
            used_yt.add(yid)
            rows.append({"key": f"sp:{sid}", "name": p["name"], "sp_id": sid, "yt_id": yid, "sp_count": p["track_count"],
                         "yt_count": count("ytm", yid) if yid else None, "status": "paired" if yid else "create_yt", "pending_yt": 0})
        for yid, p in known["ytm"].items():
            if yid not in used_yt:
                rows.append({"key": f"yt:{yid}", "name": p["name"], "sp_id": None, "yt_id": yid, "sp_count": None,
                             "yt_count": p["track_count"], "status": ("waiting" if p["track_count"] else "skipped") if synced else "create_sp",
                             "pending_yt": 0})
    prefs = db.get(con, "playlist_prefs") or {}
    links = {r["spotify_id"]: r["enabled"] for r in con.execute("SELECT spotify_id, enabled FROM playlist_links")}
    for r in rows:
        if r.get("sp_id") in links:
            r["on"] = bool(links[r["sp_id"]])
        elif r["key"] in prefs:
            r["on"] = prefs[r["key"]]
        else:
            r["on"] = r["status"] not in ("skipped", "off", "dup")
    rows.sort(key=lambda r: (not r["on"], r["name"].lower()))
    return rows, plan


@app.get("/playlists")
def old_playlists(f: str = "all"):
    return RedirectResponse("/library" + {"skipped": "#off"}.get(f, ""), status_code=302)


@app.get("/library", response_class=HTMLResponse)
def library_page():
    with db.db() as con:
        rows, plan = _playlist_rows(con)
        st = status(con)
    rows.sort(key=lambda r: not (r.get("to_sp") or r.get("to_yt") or r.get("pending_yt") or r["status"] in ("create_sp", "create_yt")))
    return page("library.html", on=[r for r in rows if r["on"]], off=[r for r in rows if not r["on"]], plan=plan, st=st,
                connected=bool(st["spotify"]) and st["ytm_ok"], prog=_prog(), nav="library")


@app.post("/playlists/toggle")
def playlist_toggle(key: str = Form(...), on: str = Form(...)):
    want = on == "1"
    side, _, pid = key.partition(":")
    if side not in ("sp", "yt") or not pid.strip():
        raise HTTPException(400, "Unknown playlist")
    with db.db() as con:
        col = "spotify_id" if side == "sp" else "ytm_id"
        cur = con.execute(f"UPDATE playlist_links SET enabled=? WHERE {col}=?", (int(want), pid))
        if not cur.rowcount:
            prefs = db.get(con, "playlist_prefs") or {}
            prefs[key] = want
            db.put(con, "playlist_prefs", prefs)
    return RedirectResponse("/library", status_code=303)


TOP_RETRY = 600                       # seconds before asking again after Spotify failed
_top_failed: dict[str, tuple] = {}    # period -> (when, why)


def spotify_top(con, period: str) -> dict:
    """Spotify's own top 20 for a period, asked at most every 6 hours. A failed refresh keeps the
    last good list and waits before the next try."""
    cache = db.get(con, f"top_{period}")
    at, why = _top_failed.get(period, (0, ""))
    if time.time() - at < TOP_RETRY:
        return {**(cache or {}), "err": why}
    if not cache or time.time() - cache["at"] > 6 * 3600:
        try:
            sp = spotify.Spotify(con)
            sp.patient = False
            cache = {"at": time.time(),
                     "tracks": [spotify.norm(t) for t in sp.top("tracks", period, 20)],
                     "artists": [{"name": a["name"], "genres": a.get("genres", [])[:2],
                                  "image": (a.get("images") or [{}])[0].get("url")} for a in sp.top("artists", period, 20)]}
            db.put(con, f"top_{period}", cache)
        except Exception as e:  # noqa: BLE001
            _top_failed[period] = (time.time(), str(e)[:200])
            return {**(cache or {}), "err": str(e)[:200]}
    return cache


@app.get("/stats", response_class=HTMLResponse)
def stats_page(range: str = "medium_term"):
    if range not in stats.PERIOD:
        range = "medium_term"
    with db.db() as con:
        data = stats.overview(con, range)
        connected_sp = bool(db.get(con, "spotify_token"))
        top = spotify_top(con, range) if connected_sp else {}
        longer = stats.LONGER.get(range)
        past = spotify_top(con, longer) if connected_sp and longer and not top.get("err") else {}
    lists = {"artists": stats.moves(top.get("artists", []), past.get("artists"), lambda a: a["name"].casefold()),
             "tracks": stats.moves(top.get("tracks", []), past.get("tracks"),
                                   lambda t: (t["title"].casefold(), (t["artists"] or [""])[0].casefold()))}
    return page("stats.html", s=data, say=stats.headlines(data, range), top=lists, err=top.get("err"), top_at=top.get("at"), rng=range, periods=stats.PERIOD,
                longer=stats.PERIOD.get(longer),
                connected=connected_sp, nav="stats")


# --- settings, setup and sign-in ----------------------------------------------------------------
@app.get("/settings", response_class=HTMLResponse)
def settings_page(msg: str = ""):
    with db.db() as con:
        st = status(con)
        mac = relay_ok(con)
        apps = oauth.connected_apps(con) if config.MCP else []
        sp_playback = spotify.has_scopes(con, spotify.PLAYBACK_SCOPES)
    err = (st["ytm_check"] or {}).get("error")
    return page("settings.html", st=st, can=list(dict.fromkeys(CAN.get(s, s) for s in spotify.SCOPES.split())), msg=msg, mac=mac, nav="settings", mcp=config.MCP,
                mcp_url=config.MCP_URL, apps=apps, sp_playback=sp_playback, yt_plain=guide.plain(err))


@app.get("/setup")
def setup_start(msg: str = ""):
    """Setup goes on where it stopped; once it is finished this address opens Settings."""
    with db.db() as con:
        to = guide.next_screen(con, status(con))
    return RedirectResponse((f"/setup/{to}" if to else "/settings") + (f"?msg={quote(msg)}" if msg else ""), status_code=303)


def setup_page(screen: str, msg: str = "", detail: str = "", typed: str = "", code: int = 200):
    with db.db() as con:
        st = status(con)
        run = con.execute("SELECT * FROM sync_runs WHERE kind='sync' AND dry_run=1 ORDER BY id DESC LIMIT 1").fetchone()
        prog = progress(con)
        newest = newest_likes(con, 6) if screen in ("first-sync", "done") else []
        done_before = guide.synced(con)
    pend = st["ytm_pending"] or {}
    left = pend.get("started", 0) + pend.get("expires_in", 1800) - time.time() if pend.get("started") else 1
    err = (st["ytm_check"] or {}).get("error") if st["ytm"] else ""
    off = screen == "google-api" and guide.api_off(err)   # one switch is missing: the steps behind stay done
    return HTMLResponse(env.get_template("setup.html").render(
        screen=screen, st=st, msg=msg, detail=detail, typed=typed, bars=guide.progress("google-code" if off else screen), back=guide.back(screen, st),
        redirect=config.SPOTIFY_REDIRECT, base=config.BASE_URL, local=config.BASE_URL.startswith("http://"), pend=pend,
        code_over=left <= 0 or pend.get("error") in ("expired_token", "access_denied", "invalid_grant"),
        yt_error=err, yt_plain=guide.plain(err), preview=dict(run) if run else None, prog=prog, is_running=bool(prog),
        newest=newest, synced=done_before, mcp=config.MCP), status_code=code)


@app.get("/setup/{screen}", response_class=HTMLResponse)
def setup_screen(screen: str, msg: str = ""):
    if screen not in guide.NAMES:
        raise HTTPException(404)
    with db.db() as con:
        ok = guide.allowed(screen, status(con))
    return setup_page(screen, msg) if ok else RedirectResponse("/setup", status_code=303)


@app.post("/setup/go")
def setup_go(to: str = Form(...)):
    """Next: remembers the screen, so setup resumes there, also on another device."""
    if to not in guide.NAMES:
        raise HTTPException(400, "Unknown step")
    with db.db() as con:
        db.put(con, "setup_step", to)
    return RedirectResponse(f"/setup/{to}", status_code=303)


def _refused(request: Request, screen: str, msg: str, detail: str = "", typed: str = ""):
    """Keys that do not work: said on the form, with what was typed still in it."""
    if "application/json" in request.headers.get("accept", ""):
        return JSONResponse({"error": msg, "detail": detail}, status_code=422)
    return setup_page(screen, msg, detail, typed, code=422)


def _go(request: Request, to: str):
    if "application/json" in request.headers.get("accept", ""):
        return JSONResponse({"to": to})
    return RedirectResponse(to, status_code=303)


@app.post("/setup/claude-disconnect")
def claude_disconnect(grant: str = Form("")):
    """Take away one connected app's access, or every app's (no grant)."""
    with db.db() as con:
        oauth.disconnect(con, grant or None)
    return RedirectResponse("/settings#claude", status_code=303)


@app.post("/setup/spotify-app")
def set_spotify_app(request: Request, client_id: str = Form(""), client_secret: str = Form("")):
    cid, secret = client_id.strip(), client_secret.strip()
    bad = guide.looks_wrong("spotify", cid, secret)
    if bad:
        return _refused(request, "spotify-keys", bad, typed=cid)
    err = spotify.keys_error(cid, secret)
    if err and not spotify.keys_error(secret, cid):   # pasted into each other's box
        cid, secret, err = secret, cid, None
    if err:
        return _refused(request, "spotify-keys", guide.plain(err) or "Spotify refused these keys.", err, cid)
    with db.db() as con:
        old = db.get(con, "spotify_app") or {}
        if old.get("client_id") and old["client_id"] != cid:   # another app: its sign-in can't be reused
            for k in ("spotify_token", "spotify_user"):
                db.delete(con, k)
        db.put(con, "spotify_app", {"client_id": cid, "client_secret": secret})
    return _go(request, "/auth/spotify")


@app.get("/auth/spotify")
def spotify_login():
    with db.db() as con:
        if not spotify.creds(con)[0]:
            return RedirectResponse("/setup", status_code=303)
        state = secrets.token_urlsafe(24)
        db.put(con, "spotify_state", {"state": state, "at": time.time()})
        return RedirectResponse(spotify.authorize_url(con, config.SPOTIFY_REDIRECT, state), status_code=303)


def _spotify_problem(why: str):
    with db.db() as con:
        connected = bool(db.get(con, "spotify_user"))
    msg = guide.plain(why) or f"Spotify said: {why}"
    return back_with(msg, "/settings" if connected else "/setup/spotify-keys")


@app.get("/auth/spotify/callback")
def spotify_callback(state: str = "", code: str = "", error: str = ""):
    with db.db() as con:
        saved = db.get(con, "spotify_state") or {}
        if not saved or not secrets.compare_digest(saved.get("state", ""), state):
            raise HTTPException(400, "This sign-in expired. Start again from Settings.")
        db.delete(con, "spotify_state")
        if error:
            return _spotify_problem(error)
        if time.time() - saved.get("at", 0) > 900:
            raise HTTPException(400, "This sign-in expired. Start again from Settings.")
        try:
            spotify.exchange_code(con, code, config.SPOTIFY_REDIRECT)
            db.put(con, "spotify_signed_in", time.time())
        except Exception as e:  # noqa: BLE001
            if not db.get(con, "spotify_user"):
                db.delete(con, "spotify_token")   # a sign-in whose account could not be read is not a connection
            return _spotify_problem(str(e))
    return RedirectResponse("/setup", status_code=303)


@app.post("/setup/ytm-app")
def set_ytm_app(request: Request, client_id: str = Form(""), client_secret: str = Form("")):
    cid, secret = client_id.strip(), client_secret.strip()
    bad = guide.looks_wrong("google", cid, secret)
    if bad:
        return _refused(request, "google-client", bad, typed=cid)
    with db.db() as con:
        old, pending = db.get(con, "ytm_app"), db.get(con, "ytm_pending")
        db.put(con, "ytm_app", {"client_id": cid, "client_secret": secret})
        try:
            ytm.start_device_login(con)
            ytm.finish_device_login(con)   # asked once now: Google only checks the secret here
            wrong = (db.get(con, "ytm_pending") or {}).get("error") in ("invalid_client", "unauthorized_client")
            err = (db.get(con, "ytm_pending") or {}).get("error_text") or "client secret is invalid" if wrong else ""
        except Exception as e:  # noqa: BLE001
            err = " ".join(str(e).split())[:200]
        if err:   # keep what worked before
            for k, v in (("ytm_app", old), ("ytm_pending", pending)):
                db.put(con, k, v) if v else db.delete(con, k)
            return _refused(request, "google-client", guide.plain(err) or "Google refused these keys.", err, cid)
    return _go(request, "/setup/google-code")


@app.post("/setup/ytm-start")
def ytm_start():
    with db.db() as con:
        try:
            ytm.start_device_login(con)
        except Exception as e:  # noqa: BLE001
            return back_with(guide.plain(str(e)) or str(e), "/setup/google-client")
    return RedirectResponse("/setup/google-code", status_code=303)


@app.post("/setup/google-poll")
def google_poll():
    """The code page asks every few seconds: has the person approved it on Google's page yet?"""
    with db.db() as con:
        if not db.get(con, "ytm_pending"):
            return {"state": "over"}   # approved or replaced in another tab
        try:
            ok = ytm.finish_device_login(con)
        except Exception:  # noqa: BLE001 - Google unreachable for a moment: keep asking
            return {"state": "waiting"}
        if ok:
            ytm.check(con)
            return {"state": "over"}
        why = (db.get(con, "ytm_pending") or {}).get("error")
    return {"state": "waiting" if why in (None, "authorization_pending") else "slow" if why == "slow_down" else "over"}


@app.post("/setup/ytm-finish")
def ytm_finish():
    """The same check by hand, for a browser without scripts."""
    with db.db() as con:
        try:
            ok = ytm.finish_device_login(con)
        except Exception as e:  # noqa: BLE001
            return back_with(guide.plain(str(e)) or str(e), "/setup/google-code")
        if not ok:
            return back_with("Not approved yet. Enter the code, then try again.", "/setup/google-code")
        ytm.check(con)
    return RedirectResponse("/setup", status_code=303)


@app.post("/setup/ytm-check")
def ytm_check():
    with db.db() as con:
        if db.get(con, "ytm_auth"):
            ytm.check(con)
    return RedirectResponse("/setup", status_code=303)


@app.post("/setup/relay-signin")
def relay_signin():
    """Open the YouTube Music sign-in window on the relay computer's screen."""
    if not relay.configured():
        raise HTTPException(404)
    with db.db() as con:
        res = relay.start_signin(con)
    if not res.get("ok"):
        return back_with(f"Could not open the sign-in window: {res.get('error', 'relay offline')}"[:200])
    return RedirectResponse("/settings#youtube", status_code=303)


@app.post("/setup/ytm-headers")
def ytm_headers(headers: str = Form(...)):
    """Optional extra (listening history). Kept only when YouTube Music accepts them."""
    with db.db() as con:
        previous = db.get(con, "ytm_headers")
        try:
            ytm.save_browser_headers(con, headers)
        except Exception as e:  # noqa: BLE001
            return back_with(f"Those headers could not be read: {str(e)[:150]}")
        res = ytm.check_headers(con)
        if not res["ok"]:
            if previous:
                db.put(con, "ytm_headers", previous)
                ytm.check_headers(con)
            else:
                db.delete(con, "ytm_headers")
                db.delete(con, "ytm_headers_check")
            return back_with(f"YouTube Music refused those headers: {res['error'][:150]}")
    return RedirectResponse("/settings#youtube", status_code=303)


@app.post("/setup/disconnect")
def disconnect(service: str = Form(...)):
    with db.db() as con:
        if service == "spotify":
            for k in ("spotify_token", "spotify_user"):
                db.delete(con, k)
            con.execute("DELETE FROM settings WHERE key LIKE 'top\\_%' ESCAPE '\\'")
        elif service == "ytm":
            for k in ("ytm_auth", "ytm_pending", "ytm_check"):
                db.delete(con, k)
        elif service == "headers":
            for k in ("ytm_headers", "ytm_headers_check"):
                db.delete(con, k)
        elif service == "spotify_app":
            for k in ("spotify_app", "spotify_token", "spotify_user"):
                db.delete(con, k)
        elif service == "ytm_app":
            for k in ("ytm_app", "ytm_auth", "ytm_pending", "ytm_check"):
                db.delete(con, k)
    return RedirectResponse("/settings", status_code=303)


@app.get("/apple-touch-icon.png")
def touch_icon():
    """iPhones want a PNG for the home screen, and look here even from a page without the link tag."""
    return FileResponse(HERE / "static" / "apple-touch-icon.png", headers={"cache-control": "public, max-age=86400"})


@app.get("/api/health")
def health():
    with db.db() as con:
        last = con.execute("SELECT status, finished FROM sync_runs WHERE kind='sync' AND dry_run=0 ORDER BY id DESC LIMIT 1").fetchone()
    return {"ok": True, "running": running(), "last_sync": dict(last) if last else None}


# --- UI extras: cover art for templates, the error page ----------------------
def cover(extra) -> str | None:
    """The picture in a track's `extra` (JSON text or dict), if it is one the page may load."""
    if isinstance(extra, str):
        try:
            extra = json.loads(extra)
        except ValueError:
            return None
    img = extra.get("image") if isinstance(extra, dict) else None
    return img if isinstance(img, str) and img.startswith(("https://", "data:image/")) else None


def track_image(service: str, service_id) -> str | None:
    if not service_id:
        return None
    with db.db() as con:
        r = con.execute("SELECT extra FROM tracks WHERE service=? AND service_id=?", (service, str(service_id))).fetchone()
    return cover(r["extra"]) if r else None


def playlist_covers(n: int = 4) -> dict[str, list[str]]:
    """'sp:<id>' / 'yt:<id>' -> up to n different pictures from the first songs in the newest snapshot."""
    out: dict[str, list[str]] = {}
    with db.db() as con:
        snaps = con.execute("""SELECT s.service, s.playlist_id, s.items FROM playlist_snapshots s
                               JOIN (SELECT service, playlist_id, MAX(taken) taken FROM playlist_snapshots GROUP BY service, playlist_id) m
                               ON m.service=s.service AND m.playlist_id=s.playlist_id AND m.taken=s.taken""").fetchall()
        for s in snaps:
            try:
                ids = [str(i) for i in json.loads(s["items"])[:16]]
            except (ValueError, TypeError):
                continue
            if not ids:
                continue
            found = {r["service_id"]: cover(r["extra"]) for r in con.execute(
                f"SELECT service_id, extra FROM tracks WHERE service=? AND service_id IN ({','.join('?' * len(ids))})",
                (s["service"], *ids))}
            imgs = list(dict.fromkeys(found[i] for i in ids if found.get(i)))
            if imgs:
                out[("sp:" if s["service"] == "spotify" else "yt:") + s["playlist_id"]] = imgs[:n]
    return out


env.filters["cover"] = cover


_checked: tuple = ((), 0)


def to_check() -> int:
    """Songs waiting for a choice, a song liked twice counted once: the same number on every page."""
    global _checked
    with db.db() as con:
        key = tuple(con.execute("SELECT COUNT(*), MAX(updated), SUM(rowid) FROM track_matches WHERE status='review'").fetchone())
        if key != _checked[0]:
            _checked = (key, review_rows(con)[1] if key[0] else 0)
    return _checked[1]


@app.exception_handler(HTTPException)
@app.exception_handler(StarletteHTTPException)
async def problem(request: Request, e):
    """The site's own page with a way back, for people; JSON for everything else."""
    if "text/html" not in request.headers.get("accept", ""):
        return JSONResponse({"detail": e.detail}, status_code=e.status_code)
    return HTMLResponse(env.get_template("problem.html").render(code=e.status_code, detail=e.detail), status_code=e.status_code)


env.globals.update(track_image=track_image, playlist_covers=playlist_covers, to_check=to_check)
