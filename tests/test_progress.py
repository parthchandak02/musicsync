"""Live progress on Home and a Waiting panel that names the real route (the Mac or the backup)."""
import time

from test_battle_web import add_run, app, connect_both, make, text  # noqa: F401  (fixtures)


def relay_on(m, monkeypatch, signed_in=True, online=True):
    from musicsync import relay
    monkeypatch.setattr(relay, "URL", "http://127.0.0.1:8833")
    monkeypatch.setattr(relay, "TOKEN", "t")
    with m.db.db() as con:
        m.db.put(con, "ytm_relay", {"online": online, "at": time.time(), "signin": "signed_in" if signed_in else "needs_signin"})


def test_progress_api_idle(app):
    c, m = app
    assert c.get("/api/progress").json() == {"running": False}


def test_progress_api_and_home_live_line(app):
    c, m = app
    connect_both(m.db)
    rid = add_run(m.db, status="running", started=time.time() - 60, finished=False)
    now = time.time()
    with m.db.db() as con:
        m.db.put(con, "sync_progress", {"run_id": rid, "phase": "Playlists", "detail": "Road trip", "done": 30, "total": 40,
                                        "since": now - 60, "done0": 0, "at": now})
    p = c.get("/api/progress").json()
    assert p["running"] and p["phase"] == "Playlists" and p["count"] == "30 of 40"
    assert p["eta"] == "under a minute left"   # 30 in 60 s, 10 left
    html = c.get("/").text
    assert "data-live" in html and "Road trip" in html and "30 of 40" in html and "Reload" not in html


def test_progress_from_an_older_run_is_ignored(app):
    c, m = app
    connect_both(m.db)
    rid = add_run(m.db, status="running", started=time.time() - 10, finished=False)
    with m.db.db() as con:
        m.db.put(con, "sync_progress", {"run_id": rid - 1, "phase": "Playlists", "done": 3, "total": 4})
    assert c.get("/api/progress").json()["phase"] == "Syncing now"


def test_run_writes_progress_and_clears_it(app):
    c, m = app
    seen = []
    with m.db.db() as con:
        run = m.sync.Run(con, dry_run=True)
        run.progress("Matching liked songs", 1, 10)
        seen.append(m.db.get(con, "sync_progress"))
        run.progress("Matching liked songs", 2, 10)          # within 2 s: not written
        seen.append(m.db.get(con, "sync_progress"))
        run.second = True
        run.progress("Playlists", 0, 3, "Mix")
        seen.append(m.db.get(con, "sync_progress"))
        run.finish("ok")
        assert m.db.get(con, "sync_progress") is None
    assert seen[0]["done"] == 1 and seen[1]["done"] == 1
    assert seen[2]["phase"] == "New songs: playlists" and seen[2]["detail"] == "Mix"


def test_waiting_names_the_mac_route_and_hides_allowance(app, monkeypatch):
    c, m = app
    connect_both(m.db)
    relay_on(m, monkeypatch)
    add_run(m.db, summary={"spotify_likes": 10, "ytm_likes": 5, "ytm_pending": 120, "ytm_to_search": 3000, "notes": []})
    page = text(c.get("/").text)
    assert "120 YouTube Music changes to make" in page
    assert "Through your Mac at the next run" in page and "no daily limit" in page
    assert "allowance today" not in page
    assert "How sync works" in page and "Your Mac" in page and "signed in" in page


def test_waiting_running_says_going_now(app, monkeypatch):
    c, m = app
    connect_both(m.db)
    relay_on(m, monkeypatch)
    add_run(m.db, summary={"spotify_likes": 10, "ytm_likes": 5, "ytm_to_search": 3000, "notes": []})
    add_run(m.db, status="running", started=time.time() - 5, finished=False)
    assert "Going through your Mac now (no daily limit)" in text(c.get("/").text)


def test_waiting_backup_route_when_mac_signed_out(app, monkeypatch):
    c, m = app
    connect_both(m.db)
    relay_on(m, monkeypatch, signed_in=False)
    add_run(m.db, summary={"spotify_likes": 10, "ytm_likes": 5, "ytm_pending": 120, "notes": []})
    page = text(c.get("/").text)
    assert "wait for YouTube’s daily allowance" in page
    assert "Backup route: YouTube allowance today" in page
    assert "sign-in needed" in page


def test_setup_explains_how_it_works(app, monkeypatch):
    c, m = app
    connect_both(m.db)
    relay_on(m, monkeypatch)
    page = text(c.get("/setup").text)
    assert 'How sync works' in page and "through your Mac" in page and "Backup route" in page


def test_time_left_follows_the_recent_pace(app, monkeypatch):
    """Fast cached songs first, then slow lookups: the time left uses the last 30-60 seconds."""
    c, m = app
    clock = [1000.0]
    monkeypatch.setattr(m.sync.time, "time", lambda: clock[0])
    with m.db.db() as con:
        run = m.sync.Run(con, dry_run=True)
        run.progress("Matching liked songs", 0, 2000)
        clock[0] += 10; run.progress("Matching liked songs", 1000, 2000)   # 100 a second
        clock[0] += 30; run.progress("Matching liked songs", 1030, 2000)   # then 1 a second
        clock[0] += 30; run.progress("Matching liked songs", 1060, 2000)
        p = m.db.get(con, "sync_progress")
    rate = (p["done"] - p["done0"]) / (p["at"] - p["since"])
    assert rate < 2


def test_waiting_uses_a_newer_preview_even_when_it_plans_nothing(app, monkeypatch):
    c, m = app
    connect_both(m.db)
    relay_on(m, monkeypatch)
    add_run(m.db, summary={"spotify_likes": 10, "ytm_likes": 5, "ytm_pending": 3278, "notes": []})
    add_run(m.db, dry=True, summary={"spotify_likes": 10, "ytm_likes": 5, "notes": []})
    assert "YouTube Music changes to make" not in text(c.get("/").text)


def test_setup_names_the_mac_route_when_it_is_healthy(app, monkeypatch):
    c, m = app
    connect_both(m.db)
    relay_on(m, monkeypatch)
    page = text(c.get("/setup").text)
    assert "Changes go through your Mac" in page and "about 500" not in page
