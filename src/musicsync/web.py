"""Web UI. Signed in by the app's own password page (MUSICSYNC_AUTH=password) or by a reverse proxy
in front (MUSICSYNC_AUTH=proxy). POSTs check the Origin header; OAuth callbacks check a one-time state."""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, select_autoescape

from . import config, db, jobs, matching, spotify, sync, ytm

HERE = Path(__file__).parent
TZ = config.TZ

@asynccontextmanager
async def lifespan(_app):
    with db.db() as con:
        ytm.migrate_settings(con)  # create / migrate the database
    if config.SCHEDULER:
        jobs.start_scheduler()
    yield


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
env = Environment(loader=FileSystemLoader(HERE / "templates"), autoescape=select_autoescape())


def when(ts):
    if not ts:
        return "–"
    d = datetime.fromtimestamp(ts, TZ)
    today = datetime.now(TZ).date()
    day = "Today" if d.date() == today else "Yesterday" if (today - d.date()).days == 1 else d.strftime("%-d %b")
    return f"{day}, {d.strftime('%-I:%M %p')} {d.tzname()}"


env.filters["when"] = when
env.filters["n"] = lambda n, word: f"{n} {word}" + ("" if n == 1 else "s")
env.filters["fromjson"] = lambda s: json.loads(s) if s else {}
env.globals.update(BASE_URL=config.BASE_URL, AUTH=config.AUTH, sync_at=config.sync_time_label)


def page(name, **ctx):
    return HTMLResponse(env.get_template(name).render(**ctx))


def back_with(msg: str, to="/setup"):
    return RedirectResponse(f"{to}?msg={quote(msg[:200])}", status_code=303)


# --- sign-in --------------------------------------------------------------------------------------
COOKIE = "musicsync_session"
MAX_AGE = 30 * 24 * 3600
PUBLIC = ("/static/", "/login", "/api/health")
_tries: dict[str, list[float]] = {}


def _token() -> str:
    key = config.secret_key() + config.PASSWORD.encode()
    return hmac.new(key, b"signed-in", hashlib.sha256).hexdigest()


def signed_in(request: Request) -> bool:
    if config.AUTH == "proxy":
        return True
    return bool(config.PASSWORD) and hmac.compare_digest(request.cookies.get(COOKIE, ""), _token())


def _ip(request: Request) -> str:
    return request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "?")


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
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(COOKIE)
    return resp


@app.middleware("http")
async def guard(request: Request, call_next):
    if request.method == "POST":
        origin = request.headers.get("origin")
        if origin and origin != "null" and origin.rstrip("/") != config.BASE_URL and origin != f"{request.url.scheme}://{request.url.netloc}":
            return JSONResponse({"error": "bad origin"}, status_code=403)
    path = request.url.path
    if not path.startswith(PUBLIC) and not signed_in(request):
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


@app.post("/sync")
def start_sync(dry: str = Form("0")):
    if not running():
        def go():
            try:
                jobs.run_locked(sync.run_sync, dry == "1")
            except Exception:  # noqa: BLE001 - stored in the run row
                pass
        threading.Thread(target=go, daemon=True).start()
        time.sleep(0.5)
    return RedirectResponse("/", status_code=303)


# --- pages ------------------------------------------------------------------------------------
def _mask(v: str | None) -> str | None:
    if not v:
        return None
    return v[:6] + "…" + v[-4:] if len(v) > 14 else v[:3] + "…"


def status(con):
    sp_app = db.get(con, "spotify_app") or {}
    yt_app = db.get(con, "ytm_app") or {}
    yt_auth = db.get(con, "ytm_auth")
    return {
        "spotify_app": bool(sp_app.get("client_id")),
        "spotify_id_masked": _mask(sp_app.get("client_id")),
        "spotify": db.get(con, "spotify_user"),
        "ytm_app": bool(yt_app.get("client_id")),
        "ytm_id_masked": _mask(yt_app.get("client_id")),
        "ytm": yt_auth and yt_auth["kind"],
        "ytm_check": db.get(con, "ytm_check") if yt_auth else None,
        "ytm_ok": bool(yt_auth) and (db.get(con, "ytm_check") or {}).get("ok", False),
        "ytm_pending": db.get(con, "ytm_pending"),
        "ytm_quota": ytm.quota(con),
        "ytm_quota_stop": ytm.STOP_AT,
        "headers": bool(db.get(con, "ytm_headers")),
        "headers_check": db.get(con, "ytm_headers_check"),
    }


@app.get("/", response_class=HTMLResponse)
def home():
    with db.db() as con:
        st = status(con)
        runs = [dict(r) for r in con.execute("SELECT * FROM sync_runs WHERE kind='sync' ORDER BY id DESC LIMIT 8")]
        review = con.execute("SELECT COUNT(*) FROM track_matches WHERE status='review'").fetchone()[0]
        likes = {r["service"]: r["n"] for r in con.execute(
            "SELECT service, COUNT(*) n FROM likes WHERE removed_at IS NULL GROUP BY service")}
        links = con.execute("SELECT COUNT(*) FROM playlist_links WHERE enabled=1").fetchone()[0]
        real_runs = con.execute("SELECT COUNT(*) FROM sync_runs WHERE kind='sync' AND dry_run=0 AND status='ok'").fetchone()[0]
    return page("home.html", st=st, runs=runs, review=review, likes=likes, links=links,
                is_running=any(r["status"] == "running" for r in runs), first=real_runs == 0, nav="home")


@app.get("/runs/{run_id}", response_class=HTMLResponse)
def run_page(run_id: int):
    with db.db() as con:
        run = con.execute("SELECT * FROM sync_runs WHERE id=?", (run_id,)).fetchone()
        if not run:
            raise HTTPException(404)
        actions = [dict(r) for r in con.execute("SELECT * FROM sync_actions WHERE run_id=? ORDER BY id", (run_id,))]
    groups: dict[str, list] = {}
    labels = {("like", "ytm"): "Liked on YouTube Music", ("like", "spotify"): "Liked on Spotify",
              ("playlist_add", "ytm"): "Added to YouTube Music playlists", ("playlist_add", "spotify"): "Added to Spotify playlists",
              ("playlist_create", "ytm"): "New YouTube Music playlists", ("playlist_create", "spotify"): "New Spotify playlists",
              ("playlist_link", "both"): "Playlists paired by name"}
    for a in actions:
        groups.setdefault(labels.get((a["action"], a["service"]), a["action"]), []).append(a)
    return page("run.html", run=dict(run), groups=groups, nav="home")


@app.get("/review", response_class=HTMLResponse)
def review_page():
    with db.db() as con:
        rows = []
        for r in con.execute("SELECT * FROM track_matches WHERE status='review' ORDER BY updated DESC LIMIT 200"):
            src = db.track(con, r["from_service"], r["source_id"])
            if src:
                rows.append({"m": dict(r), "src": src, "cands": json.loads(r["candidates"] or "[]")[:3]})
    return page("review.html", rows=rows, nav="review")


@app.post("/review")
def review_decide(from_service: str = Form(...), source_id: str = Form(...), choice: str = Form("")):
    with db.db() as con:
        matching.resolve(con, from_service, source_id, choice or None)
    return RedirectResponse("/review", status_code=303)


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
                             "yt_count": p["track_count"], "status": "skipped" if synced else "create_sp", "pending_yt": 0})
    prefs = db.get(con, "playlist_prefs") or {}
    links = {r["spotify_id"]: r["enabled"] for r in con.execute("SELECT spotify_id, enabled FROM playlist_links")}
    for r in rows:
        if r.get("sp_id") in links:
            r["on"] = bool(links[r["sp_id"]])
        elif r["key"] in prefs:
            r["on"] = prefs[r["key"]]
        else:
            r["on"] = r["status"] not in ("skipped", "off")
    rows.sort(key=lambda r: (not r["on"], r["name"].lower()))
    return rows, plan


@app.get("/playlists", response_class=HTMLResponse)
def playlists_page(f: str = "all"):
    if f not in ("all", "on", "skipped"):
        f = "all"
    with db.db() as con:
        rows, plan = _playlist_rows(con)
        st = status(con)
        run = con.execute("SELECT * FROM sync_runs WHERE id=?", (plan["run_id"],)).fetchone() if plan else None
    counts = {"all": len(rows), "on": sum(r["on"] for r in rows), "skipped": sum(not r["on"] for r in rows)}
    shown = [r for r in rows if f == "all" or (f == "on") == r["on"]]
    return page("playlists.html", rows=shown, counts=counts, f=f, plan=plan, plan_run=dict(run) if run else None,
                st=st, is_running=running(), nav="playlists")


@app.post("/playlists/toggle")
def playlist_toggle(key: str = Form(...), on: str = Form(...), f: str = Form("all")):
    want = on == "1"
    with db.db() as con:
        side, _, pid = key.partition(":")
        col = "spotify_id" if side == "sp" else "ytm_id"
        cur = con.execute(f"UPDATE playlist_links SET enabled=? WHERE {col}=?", (int(want), pid))
        if not cur.rowcount:
            prefs = db.get(con, "playlist_prefs") or {}
            prefs[key] = want
            db.put(con, "playlist_prefs", prefs)
    return RedirectResponse(f"/playlists?f={quote(f)}", status_code=303)


@app.get("/stats", response_class=HTMLResponse)
def stats_page(range: str = "medium_term"):
    if range not in ("short_term", "medium_term", "long_term"):
        range = "medium_term"
    with db.db() as con:
        top = {}
        err = None
        if db.get(con, "spotify_token"):
            cache = db.get(con, f"top_{range}")
            if not cache or time.time() - cache["at"] > 6 * 3600:
                try:
                    sp = spotify.Spotify(con)
                    cache = {"at": time.time(),
                             "tracks": [spotify.norm(t) for t in sp.top("tracks", range, 20)],
                             "artists": [{"name": a["name"], "genres": a.get("genres", [])[:2],
                                          "image": (a.get("images") or [{}])[0].get("url")} for a in sp.top("artists", range, 20)]}
                    db.put(con, f"top_{range}", cache)
                except Exception as e:  # noqa: BLE001
                    err = str(e)[:200]
            top = cache or {}
        plays = {r["service"]: r["n"] for r in con.execute("SELECT service, COUNT(*) n FROM plays GROUP BY service")}
        recent = [dict(r) | {"artists": json.loads(r["artists"])} for r in con.execute("""
            SELECT p.played_at, p.service, t.title, t.artists FROM plays p
            JOIN tracks t ON t.service=p.service AND t.service_id=p.track_id
            ORDER BY p.played_at DESC LIMIT 15""")]
        week = con.execute("""SELECT t.artists, COUNT(*) n FROM plays p JOIN tracks t ON t.service=p.service AND t.service_id=p.track_id
                              WHERE p.played_at > ? GROUP BY t.artists""", (time.time() - 7 * 86400,)).fetchall()
        by_artist: dict[str, int] = {}
        for r in week:
            for a in json.loads(r["artists"])[:1]:
                by_artist[a] = by_artist.get(a, 0) + r["n"]
        week_artists = sorted(by_artist.items(), key=lambda x: -x[1])[:10]
        likes = {r["service"]: r["n"] for r in con.execute(
            "SELECT service, COUNT(*) n FROM likes WHERE removed_at IS NULL GROUP BY service")}
    return page("stats.html", top=top, err=err, rng=range, plays=plays, recent=recent,
                week_artists=week_artists, likes=likes, nav="stats")


# --- setup and sign-in ------------------------------------------------------------------------
@app.get("/setup", response_class=HTMLResponse)
def setup_page(msg: str = ""):
    with db.db() as con:
        st = status(con)
    return page("setup.html", st=st, redirect=config.SPOTIFY_REDIRECT, scopes=spotify.SCOPES.split(),
                base=config.BASE_URL, msg=msg, nav="setup")


@app.post("/setup/spotify-app")
def set_spotify_app(client_id: str = Form(...), client_secret: str = Form(...)):
    with db.db() as con:
        db.put(con, "spotify_app", {"client_id": client_id.strip(), "client_secret": client_secret.strip()})
    return RedirectResponse("/auth/spotify", status_code=303)


@app.get("/auth/spotify")
def spotify_login():
    with db.db() as con:
        if not spotify.creds(con)[0]:
            return RedirectResponse("/setup", status_code=303)
        state = secrets.token_urlsafe(24)
        db.put(con, "spotify_state", {"state": state, "at": time.time()})
        return RedirectResponse(spotify.authorize_url(con, config.SPOTIFY_REDIRECT, state), status_code=303)


@app.get("/auth/spotify/callback")
def spotify_callback(state: str = "", code: str = "", error: str = ""):
    with db.db() as con:
        saved = db.get(con, "spotify_state") or {}
        db.delete(con, "spotify_state")
        if error:
            return back_with(f"Spotify said: {error}")
        if not saved or not secrets.compare_digest(saved.get("state", ""), state) or time.time() - saved.get("at", 0) > 900:
            raise HTTPException(400, "Sign-in expired. Start again from Setup.")
        try:
            spotify.exchange_code(con, code, config.SPOTIFY_REDIRECT)
        except Exception as e:  # noqa: BLE001
            return back_with(str(e))
    return RedirectResponse("/setup", status_code=303)


@app.post("/setup/ytm-app")
def set_ytm_app(client_id: str = Form(...), client_secret: str = Form(...)):
    with db.db() as con:
        db.put(con, "ytm_app", {"client_id": client_id.strip(), "client_secret": client_secret.strip()})
        try:
            ytm.start_device_login(con)
        except Exception as e:  # noqa: BLE001
            return back_with(str(e))
    return RedirectResponse("/setup", status_code=303)


@app.post("/setup/ytm-start")
def ytm_start():
    with db.db() as con:
        try:
            ytm.start_device_login(con)
        except Exception as e:  # noqa: BLE001
            return back_with(str(e))
    return RedirectResponse("/setup", status_code=303)


@app.post("/setup/ytm-finish")
def ytm_finish():
    with db.db() as con:
        try:
            ok = ytm.finish_device_login(con)
        except Exception as e:  # noqa: BLE001
            return back_with(str(e))
        if not ok:
            return back_with("Not approved yet. Enter the code, then try again.")
        ytm.check(con)
    return RedirectResponse("/setup", status_code=303)


@app.post("/setup/ytm-check")
def ytm_check():
    with db.db() as con:
        if db.get(con, "ytm_auth"):
            ytm.check(con)
    return RedirectResponse("/setup", status_code=303)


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
    return RedirectResponse("/setup", status_code=303)


@app.post("/setup/disconnect")
def disconnect(service: str = Form(...)):
    with db.db() as con:
        if service == "spotify":
            for k in ("spotify_token", "spotify_user"):
                db.delete(con, k)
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
    return RedirectResponse("/setup", status_code=303)


@app.get("/api/health")
def health():
    with db.db() as con:
        last = con.execute("SELECT status, finished FROM sync_runs WHERE kind='sync' AND dry_run=0 ORDER BY id DESC LIMIT 1").fetchone()
    return {"ok": True, "last_sync": dict(last) if last else None}
