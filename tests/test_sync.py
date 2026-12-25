import importlib
import json

import pytest


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("MUSICSYNC_DATA_DIR", str(tmp_path))
    from musicsync import db, matching, sync
    importlib.reload(db); importlib.reload(matching); importlib.reload(sync)
    return db, matching, sync


def T(i, title, artist, ms=200000):
    return {"id": i, "title": title, "artists": [artist], "album": None, "duration_ms": ms}


class FakeSp:
    def __init__(self, liked, lists, catalog):
        self.liked, self.lists, self.catalog = liked, lists, catalog
        self.saved, self.added, self.created = [], {}, []
    def saved_tracks(self):
        for t in self.liked: yield t, None
    def playlists(self):
        return [{"id": k, "name": v["name"], "owner": {"id": "me"}} for k, v in self.lists.items()]
    def playlist_tracks(self, pid): return list(self.lists[pid]["items"])
    def search_tracks(self, q, limit=10): return [t for t in self.catalog if t["title"].lower() in q.lower()]
    def save_tracks(self, ids): self.saved += ids; self.liked += [t for t in self.catalog if t["id"] in ids]
    def add_to_playlist(self, pid, ids): self.added.setdefault(pid, []).extend(ids)
    def create_playlist(self, name, desc=""):
        self.created.append(name); return {"id": "sp-new" if len(self.created) == 1 else f"sp-new{len(self.created)}"}


class FakeYt:
    def __init__(self, liked, lists, catalog):
        self.liked_, self.lists, self.catalog = liked, lists, catalog
        self.likes, self.added, self.created = [], {}, []
    budget = None  # YouTube writes left today (None = unlimited)
    def liked(self): return list(self.liked_)
    def local_candidates(self, src): return []
    def playlists(self): return [{"playlistId": k, "title": v["name"]} for k, v in self.lists.items()]
    def playlist(self, pid): return {"owned": True}, list(self.lists[pid]["items"])
    def search_songs(self, q, limit=10): return [t for t in self.catalog if t["title"].lower() in q.lower()]
    def _spend(self):
        from musicsync.ytm import QuotaOut
        if self.budget is not None:
            if self.budget <= 0:
                raise QuotaOut("limit")
            self.budget -= 1
    def like(self, vid):
        self._spend(); self.likes.append(vid); self.liked_ += [t for t in self.catalog if t["id"] == vid]
    def add_one(self, pid, vid): self._spend(); self.added.setdefault(pid, []).append(vid)
    def create_playlist(self, name, desc=""):
        self._spend(); self.created.append(name); return "yt-new"


def setup_world():
    a_sp, a_yt = T("s1", "Yellow", "Coldplay"), T("v1", "Yellow", "Coldplay", 201000)
    b_sp, b_yt = T("s2", "Tum Hi Ho", "Arijit Singh"), T("v2", "Tum Hi Ho (From \"Aashiqui 2\")", "Arijit Singh")
    c_sp, c_yt = T("s3", "Levitating", "Dua Lipa"), T("v3", "Levitating", "Dua Lipa")
    sp = FakeSp([a_sp], {"p1": {"name": "Road trip", "items": [a_sp, c_sp]}}, [a_sp, b_sp, c_sp])
    yt = FakeYt([b_yt], {"y1": {"name": "Gym", "items": [b_yt]}}, [a_yt, b_yt, c_yt])
    return sp, yt


def test_score_handles_noise(env):
    _, matching, _ = env
    assert matching.score(T("a", "Tum Hi Ho", "Arijit Singh"), T("b", 'Tum Hi Ho (From "Aashiqui 2")', "Arijit Singh")) >= matching.AUTO
    assert matching.score(T("a", "Yellow", "Coldplay"), T("b", "Clocks", "Coldplay")) < matching.REVIEW


def test_dry_run_changes_nothing(env):
    db, _, sync = env
    sp, yt = setup_world()
    with db.db() as con:
        db.put(con, "spotify_user", {"id": "me"})
        run = sync.Run(con, dry_run=True)
        sync.sync_likes(run, sp, yt); sync.sync_playlists(run, sp, yt)
        assert not sp.saved and not yt.likes and not yt.added and not sp.created and not yt.created
        n = con.execute("SELECT COUNT(*) FROM sync_actions WHERE run_id=?", (run.id,)).fetchone()[0]
        assert n >= 4


def test_sync_adds_both_ways_and_respects_removals(env):
    db, _, sync = env
    sp, yt = setup_world()
    with db.db() as con:
        db.put(con, "spotify_user", {"id": "me"})
        run = sync.Run(con, dry_run=False)
        sync.sync_likes(run, sp, yt); sync.sync_playlists(run, sp, yt)
        assert yt.likes == ["v1"] and sp.saved == ["s2"]
        assert yt.created == ["Road trip"] and sp.created == ["Gym"]
        assert yt.added["yt-new"] == ["v1", "v3"] and sp.added["sp-new"] == ["s2"]

        # the user un-likes Yellow on YouTube Music: it must not come back
        yt.liked_ = [t for t in yt.liked_ if t["id"] != "v1"]
        # and the synced Road trip copy now has v3 removed on YTM
        yt.lists["yt-new"] = {"name": "Road trip", "items": [T("v1", "Yellow", "Coldplay", 201000)]}
        sp.lists["sp-new"] = {"name": "Gym", "items": [T("s2", "Tum Hi Ho", "Arijit Singh")]}
        yt.likes.clear(); yt.added.clear(); sp.added.clear(); sp.saved.clear()
        run2 = sync.Run(con, dry_run=False)
        sync.sync_likes(run2, sp, yt); sync.sync_playlists(run2, sp, yt)
        assert yt.likes == [] and sp.saved == []
        assert yt.added == {} and sp.added == {}


def test_password_sign_in(tmp_path, monkeypatch):
    import secrets
    pw = secrets.token_urlsafe(16)   # made up per run: no password literal in the repo
    monkeypatch.setenv("MUSICSYNC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MUSICSYNC_AUTH", "password")
    monkeypatch.setenv("MUSICSYNC_PASSWORD", pw)
    monkeypatch.setenv("MUSICSYNC_SCHEDULER", "0")
    from musicsync import config, db, jobs, web
    for m in (db, config, jobs, web):
        importlib.reload(m)
    from fastapi.testclient import TestClient
    c = TestClient(web.app, base_url="http://127.0.0.1:8821")
    r = c.get("/setup", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")
    assert c.post("/sync", data={"dry": "1"}, follow_redirects=False).status_code == 401
    r = c.post("/login", data={"password": "nope", "next": "/setup"}, follow_redirects=False)
    assert "Wrong" in r.headers["location"] or "Wrong%20password" in r.headers["location"]
    r = c.post("/login", data={"password": pw, "next": "/setup"}, follow_redirects=False)
    assert r.headers["location"] == "/setup"
    assert c.get("/setup").status_code == 200
    # a cross-site POST is refused even when signed in
    assert c.post("/playlists/toggle", data={"spotify_id": "x"}, headers={"origin": "https://evil.example"}).status_code == 403
    # secrets are never echoed back
    c.post("/setup/spotify-app", data={"client_id": "abcdefghijklmnopqrstuvwxyz", "client_secret": "TOPSECRET123"}, follow_redirects=False)
    html = c.get("/setup").text
    assert "TOPSECRET123" not in html and "abcdefghijklmnopqrstuvwxyz" not in html


def test_youtube_limit_carries_over_to_tomorrow(env):
    db, _, sync = env
    sp, yt = setup_world()
    yt.budget = 2   # like v1, create "Road trip"; its 2 songs must wait
    with db.db() as con:
        db.put(con, "spotify_user", {"id": "me"})
        run = sync.Run(con, dry_run=False)
        sync.sync_likes(run, sp, yt); sync.sync_playlists(run, sp, yt)
        assert yt.likes == ["v1"] and yt.created == ["Road trip"] and yt.added == {}
        assert run.counts["ytm_pending"] == 2 and run.counts["ytm_done"] == 2
        assert sp.saved == ["s2"]   # Spotify is not held back
        sync._quota_notes(run, 10)
        assert "2 of 4 YouTube Music changes done" in run.notes[-1]

        yt.budget = None   # next day
        yt.lists["yt-new"] = {"name": "Road trip", "items": []}
        run2 = sync.Run(con, dry_run=False)
        sync.sync_likes(run2, sp, yt); sync.sync_playlists(run2, sp, yt)
        assert yt.added["yt-new"] == ["v1", "v3"] and yt.created == ["Road trip"]


def test_video_to_song():
    from musicsync import ytm
    song = ytm.from_video({"id": "abc", "snippet": {"title": "Yellow", "channelTitle": "Coldplay - Topic",
        "description": "Provided to YouTube by Parlophone UK\n\nYellow · Coldplay\n\nParachutes\n\n℗ 2000"},
        "contentDetails": {"duration": "PT4M27S"}})
    assert song["artists"] == ["Coldplay"] and song["album"] == "Parachutes" and song["duration_ms"] == 267000
    mv = ytm.from_video({"id": "x", "snippet": {"title": "Arijit Singh - Tum Hi Ho (Official Video)", "channelTitle": "T-Series"},
                         "contentDetails": {"duration": "PT1H2S"}})
    assert mv["title"].startswith("Tum Hi Ho") and "Arijit Singh" in mv["artists"] and mv["duration_ms"] == 3602000


def test_ytm_connected_only_after_a_working_call(tmp_path, monkeypatch):
    monkeypatch.setenv("MUSICSYNC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MUSICSYNC_AUTH", "proxy")
    monkeypatch.setenv("MUSICSYNC_SCHEDULER", "0")
    from musicsync import config, db, jobs, web, ytm
    for m in (db, config, jobs, ytm, web):
        importlib.reload(m)
    from fastapi.testclient import TestClient
    c = TestClient(web.app, base_url="http://127.0.0.1:8821")
    with db.db() as con:
        db.put(con, "ytm_auth", {"kind": "oauth", "token": {}})
        db.put(con, "ytm_check", {"ok": False, "error": "YouTube API 403 forbidden", "at": 0})
    html = c.get("/settings").text
    assert "Needs attention" in html and "403" in html and "0 of 2 connected" in html

    monkeypatch.setattr(web.ytm, "check", lambda con: (db.put(con, "ytm_check", r := {"ok": True, "error": None, "at": 0}), r)[1])
    c.post("/setup/ytm-check")
    html = c.get("/settings").text
    assert "official YouTube API" in html and "YouTube units used" in html

    # optional headers: refused ones are not kept and never touch the sync sign-in
    monkeypatch.setattr(web.ytm, "save_browser_headers", lambda con, h: db.put(con, "ytm_headers", {"cookie": "x"}))
    monkeypatch.setattr(web.ytm, "check_headers", lambda con: (db.put(con, "ytm_headers_check", r := {"ok": False, "error": "nope", "at": 0}), r)[1])
    r = c.post("/setup/ytm-headers", data={"headers": "cookie: x"}, follow_redirects=False)
    assert "refused" in r.headers["location"]
    with db.db() as con:
        assert db.get(con, "ytm_headers") is None and db.get(con, "ytm_auth")["kind"] == "oauth"


def test_old_browser_login_moves_to_optional_headers(tmp_path, monkeypatch):
    monkeypatch.setenv("MUSICSYNC_DATA_DIR", str(tmp_path))
    from musicsync import db, ytm
    importlib.reload(db); importlib.reload(ytm)
    with db.db() as con:
        db.put(con, "ytm_auth", {"kind": "browser", "headers": {"cookie": "x"}})
        ytm.migrate_settings(con)
        assert db.get(con, "ytm_auth") is None and db.get(con, "ytm_headers") == {"cookie": "x"}


def test_spotify_search_pause_waits_without_failing(env):
    db, _, sync = env
    from musicsync.spotify import RateLimited
    sp, yt = setup_world()
    def paused(q, limit=10):
        raise RateLimited("wait", 86000)
    sp.search_tracks = paused
    with db.db() as con:
        db.put(con, "spotify_user", {"id": "me"})
        run = sync.Run(con, dry_run=False)
        sync.sync_likes(run, sp, yt); sync.sync_playlists(run, sp, yt)
        assert run.counts.get("likes_later") == 1 and "Spotify paused" in run.notes[0]
        assert yt.likes == ["v1"]   # the other direction still works
        assert con.execute("SELECT COUNT(*) FROM track_matches WHERE from_service='ytm'").fetchone()[0] == 0


def test_skipped_searches_do_not_block_youtube_writes(env):
    db, _, sync = env
    from musicsync.ytm import SearchSkipped
    sp, yt = setup_world()
    def skip(q, limit=10):
        raise SearchSkipped("pass 1")
    yt.search_songs = skip
    with db.db() as con:
        db.put(con, "spotify_user", {"id": "me"})
        # Yellow's match is already known (from an earlier run)
        con.execute("INSERT INTO track_matches (spotify_id, ytm_id, confidence, method, status, from_service, source_id, updated) "
                    "VALUES ('s1','v1',1,'search','ok','spotify','s1',0)")
        run = sync.Run(con, dry_run=False)
        sync.sync_likes(run, sp, yt)
        assert yt.likes == ["v1"] and not run.quota_out and "s1" not in run.to_search


def test_playlist_switches(tmp_path, monkeypatch):
    monkeypatch.setenv("MUSICSYNC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MUSICSYNC_AUTH", "proxy")
    monkeypatch.setenv("MUSICSYNC_SCHEDULER", "0")
    from musicsync import config, db, jobs, web, ytm
    for m in (db, config, jobs, ytm, web):
        importlib.reload(m)
    from fastapi.testclient import TestClient
    c = TestClient(web.app, base_url="http://127.0.0.1:8821")
    with db.db() as con:
        db.put(con, "playlist_plan", {"at": 0, "dry": True, "run_id": 1, "rows": [
            {"key": "sp:a", "name": "Road trip", "sp_id": "a", "yt_id": None, "sp_count": 3, "yt_count": None, "status": "create_yt", "to_yt": 3, "to_sp": 0, "pending_yt": 0},
            {"key": "yt:b", "name": "Books", "sp_id": None, "yt_id": "b", "sp_count": None, "yt_count": 1, "status": "skipped", "to_yt": 0, "to_sp": 0, "pending_yt": 0}]})
    html = c.get("/playlists").text
    assert "Road trip" in html and "Books" in html and html.count('<span class="muted">1</span>') == 2
    c.post("/playlists/toggle", data={"key": "yt:b", "on": "1"})
    c.post("/playlists/toggle", data={"key": "sp:a", "on": "0"})
    with db.db() as con:
        assert db.get(con, "playlist_prefs") == {"yt:b": True, "sp:a": False}
    assert "On next sync" in c.get("/playlists").text


def test_sync_respects_playlist_switches(env):
    db, _, sync = env
    sp, yt = setup_world()
    yt.lists["y2"] = {"name": "Books", "items": []}          # no music: skipped unless switched on
    with db.db() as con:
        db.put(con, "spotify_user", {"id": "me"})
        db.put(con, "playlist_prefs", {"sp:p1": False, "yt:y2": True})
        run = sync.Run(con, dry_run=False)
        sync.sync_likes(run, sp, yt); sync.sync_playlists(run, sp, yt)
        assert "Road trip" not in yt.created and sp.created == ["Gym", "Books"]
        rows = {r["name"]: r for r in db.get(con, "playlist_plan")["rows"]}
        assert rows["Road trip"]["status"] == "off" and rows["Books"]["status"] == "paired"


def _client(tmp_path, monkeypatch):
    monkeypatch.setenv("MUSICSYNC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MUSICSYNC_AUTH", "proxy")
    monkeypatch.setenv("MUSICSYNC_SCHEDULER", "0")
    from musicsync import config, db, jobs, web, ytm
    for m in (db, config, jobs, ytm, web):
        importlib.reload(m)
    from fastapi.testclient import TestClient
    return db, TestClient(web.app, base_url="http://127.0.0.1:8821")


def test_run_page_groups_by_playlist_and_never_hides_waiting_work(tmp_path, monkeypatch):
    import time
    db, c = _client(tmp_path, monkeypatch)
    with db.db() as con:
        con.execute("INSERT INTO sync_runs (kind, dry_run, started, finished, status, summary) VALUES ('sync',0,1,2,'ok',?)",
                    (json.dumps({"spotify_likes": 5, "ytm_likes": 4, "ytm_pending": 393, "ytm_planned": 393, "ytm_to_search": 3023, "notes": []}),))
        for i in range(3):
            con.execute("INSERT INTO sync_actions (run_id, action, service, target, track_id, detail, done) VALUES (1,'playlist_add','spotify','p','t',?,1)",
                        (f"Archive: 2019 & 2020\tSong {i} — A",))
        con.execute("INSERT INTO sync_runs (kind, dry_run, started, finished, status, summary) VALUES ('sync',1,3,4,'ok',?)",
                    (json.dumps({"notes": ["YouTube's allowance ran out"]}),))
        db.put(con, "spotify_search_wait", time.time() + 3600)
    html = c.get("/runs/1").text
    assert html.count("Archive: 2019 &amp; 2020") == 1 and "added 3" in html and "Song 2" in html
    html = c.get("/runs/2").text
    assert "No changes needed" not in html and "could not be read" in html and "Spotify search is paused" in html
    home = c.get("/").text
    assert "Waiting" in home and "3,023" in home


def test_artists_are_not_repeated():
    from musicsync import db, ytm
    song = ytm.from_video({"id": "a", "snippet": {"title": "Adhure", "channelTitle": "The Rish - Topic",
        "description": "Provided to YouTube by X\n\nAdhure · The Rish · Rishabh Kant · Rishabh Kant · Rishabh Kant · Mohit Bhargava\n\nAdhure"},
        "contentDetails": {"duration": "PT3M"}})
    assert song["artists"] == ["The Rish", "Rishabh Kant", "Mohit Bhargava"]
    assert db.uniq(["A", "a ", "B"]) == ["A", "B"]


def test_covers_and_karaoke_are_not_sent_to_review():
    from musicsync import matching
    src = {"title": "I Love You Always Forever", "artists": ["Donna Lewis"], "duration_ms": 239000}
    cover = {"title": "I Love You Always Forever", "artists": ["Jukebox the Ghost"], "duration_ms": 237000}
    kar = {"title": "Cool Kids (Karaoke Version) [Originally Performed by Echosmith]", "artists": ["ProLine Karaoke"], "duration_ms": 237000}
    assert matching.score(src, cover) < matching.REVIEW
    assert matching.score({"title": "Cool Kids", "artists": ["Echosmith"], "duration_ms": 237000}, kar) < matching.REVIEW
    # other scripts are not judged by artist spelling: "Arijit Singh" may be written अरिजीत सिंह
    hindi = {"title": "Kesariya", "artists": ["अरिजीत सिंह"], "duration_ms": 268000}
    assert matching.score({"title": "Kesariya", "artists": ["Arijit Singh"], "duration_ms": 268000}, hindi) >= matching.REVIEW


def test_track_details_do_not_grow_when_saved_again(env):
    """Songs read back from the database and stored again kept adding a layer of JSON quoting."""
    from musicsync import db
    extra = {"explicit": False, "image": "https://i.scdn.co/image/x", "artist_ids": ["a"]}
    with db.db() as con:
        db.upsert_track(con, "spotify", {**T("s1", "Lover", "Diljit"), "extra": extra})
        for _ in range(5):
            db.upsert_track(con, "spotify", db.track(con, "spotify", "s1"))
        assert json.loads(con.execute("SELECT extra FROM tracks WHERE service_id='s1'").fetchone()[0]) == extra


def test_migration_repairs_grown_track_details(env):
    from musicsync import db
    extra = {"explicit": False, "image": "https://i.scdn.co/image/x", "artist_ids": ["a", "b"]}
    with db.db() as con:
        for n in range(6):
            db.upsert_track(con, "spotify", {**T(f"s{n}", "Lover", "Diljit"), "extra": extra})
            v = json.dumps(extra)
            for _ in range(n):
                v = json.dumps(v)
            con.execute("UPDATE tracks SET extra=? WHERE service_id=?", (v, f"s{n}"))
        con.execute("PRAGMA user_version=3")
        con.commit()
        db.migrate(con)
        rows = [json.loads(r[0]) for r in con.execute("SELECT extra FROM tracks")]
        assert rows == [extra] * 6
