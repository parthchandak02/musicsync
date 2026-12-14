"""Spotify's search quota (about 575 a day): fewer searches, a catch-up run when it reopens, an estimate on Home."""
import json
import time

from test_battle_web import add_run, app, connect_both, make, text  # noqa: F401  (fixtures)


class FakeSp:
    def __init__(self, con, spotify_mod):
        self.real = spotify_mod.Spotify(con)
        self.searches = 0

    def local_candidates(self, src):
        return self.real.local_candidates(src)

    def search_tracks(self, q, limit=10):
        self.searches += 1
        return []


def test_known_spotify_song_matches_without_a_search(app):
    c, m = app
    with m.db.db() as con:
        m.db.upsert_track(con, "spotify", {"id": "sp1", "title": "Kesariya", "artists": ["Arijit Singh"], "duration_ms": 268000})
        sp = FakeSp(con, m.spotify)
        other, status = m.matching.find(con, "ytm", {"id": "yt1", "title": "Kesariya (From Brahmastra)",
                                                     "artists": ["Arijit Singh"], "duration_ms": 269000}, sp, None)
        row = m.matching.cached(con, "ytm", "yt1")
    assert (other, status) == ("sp1", "ok") and sp.searches == 0 and row["method"] == "library"


def test_unknown_song_still_searches_once_when_found(app):
    c, m = app
    with m.db.db() as con:
        sp = FakeSp(con, m.spotify)
        m.matching.find(con, "ytm", {"id": "yt2", "title": "Nothing Like It", "artists": ["Nobody"], "duration_ms": 1}, sp, None)
    assert sp.searches == 2   # field query found nothing, so one plain query


def test_paused_run_still_matches_known_songs(app):
    c, m = app
    with m.db.db() as con:
        m.db.upsert_track(con, "spotify", {"id": "sp1", "title": "Tum Se", "artists": ["Raghav"], "duration_ms": 200000})
        run = m.sync.Run(con, dry_run=True)
        run.spotify_paused = True
        sp = FakeSp(con, m.spotify)
        assert m.sync._match(run, "ytm", {"id": "yt3", "title": "Tum Se", "artists": ["Raghav"], "duration_ms": 200500}, sp, None) == ("sp1", "ok")
        assert m.sync._match(run, "ytm", {"id": "yt4", "title": "Other", "artists": ["X"], "duration_ms": 1}, sp, None) == (None, "later")
    assert sp.searches == 0


def test_catchup_when_spotify_reopens(app):
    c, m = app
    connect_both(m.db)
    now = time.time()
    add_run(m.db, started=now - 5 * 3600, summary={"spotify_likes": 1, "spotify_to_search": 936, "notes": []})
    with m.db.db() as con:
        m.db.put(con, "spotify_search_wait", now + 600)
    assert m.jobs.catchup_due(now) is None                   # still paused
    with m.db.db() as con:
        m.db.put(con, "spotify_search_wait", now - 60)
    m.jobs.next_sync_at = lambda t: __import__("datetime").datetime.fromtimestamp(now + 10 * 3600, t.tzinfo)
    assert "936" in m.jobs.catchup_due(now)
    m.jobs.next_sync_at = lambda t: __import__("datetime").datetime.fromtimestamp(now + 3600, t.tzinfo)
    assert m.jobs.catchup_due(now) is None                   # the daily run is close


def test_no_catchup_right_after_a_run_or_when_nothing_waits(app):
    c, m = app
    connect_both(m.db)
    now = time.time()
    add_run(m.db, started=now - 3600, summary={"spotify_likes": 1, "spotify_to_search": 5, "notes": []})
    assert m.jobs.catchup_due(now) is None
    add_run(m.db, started=now - 5 * 3600, summary={"spotify_likes": 1, "spotify_to_search": 0, "notes": []})
    assert m.jobs.catchup_due(now + 3 * 3600) is None


def test_home_estimates_spotify_days(app):
    c, m = app
    connect_both(m.db)
    with m.db.db() as con:
        m.db.put(con, "spotify_search_wait", time.time() + 3600)
    add_run(m.db, summary={"spotify_likes": 1, "ytm_likes": 1, "spotify_to_search": 936, "notes": []})
    page = text(c.get("/").text)
    assert "Spotify: 936 songs left to find" in page and "About 575 a day" in page and "done by" in page


def test_home_estimate_uses_daily_runs_without_catchup(app):
    c, m = app
    connect_both(m.db)
    wait = time.time() + 3600
    with m.db.db() as con:
        m.db.put(con, "spotify_search_wait", wait)
    add_run(m.db, summary={"spotify_likes": 1, "ytm_likes": 1, "spotify_to_search": 10, "notes": []})
    daily = m.web.when(m.jobs.next_sync_at(__import__("datetime").datetime.fromtimestamp(wait, m.web.TZ)).timestamp())
    assert f"next batch {daily}" in text(c.get("/").text)
    m.jobs.scheduled_catchup()
    assert f"next batch {m.web.when(wait)}" in text(c.get("/").text)


def _sp_with(m, monkeypatch, routes):
    """A real Spotify client whose HTTP answers come from routes: path -> (status, json)."""
    import httpx
    calls = []

    def handler(req):
        calls.append(req.url.path)
        status, body = routes(req.url.path)
        return httpx.Response(status, json=body, headers={"retry-after": "80000"} if status == 429 else {})
    with m.db.db() as con:
        sp = m.spotify.Spotify(con)
    sp.http = httpx.Client(base_url=m.spotify.API, transport=httpx.MockTransport(handler))
    monkeypatch.setattr(sp, "_access_token", lambda: "t")
    return sp, calls


TRACK = {"id": "s1", "name": "Yellow", "artists": [{"name": "Coldplay"}], "duration_ms": 266000, "type": "track"}


def test_unchanged_playlist_is_not_read_again(app, monkeypatch):
    c, m = app
    lists = {"items": [{"id": "p1", "name": "Gym", "owner": {"id": "me"}, "snapshot_id": "A"}], "next": None}
    sp, calls = _sp_with(m, monkeypatch, lambda p: (200, lists) if p.endswith("/me/playlists") else (200, {"items": [{"item": TRACK}], "next": None}))
    with m.db.db() as con:
        sp.con = con
        sp.playlists(); assert [t["id"] for t in sp.playlist_tracks("p1")] == ["s1"]
        sp.playlists(); assert [t["id"] for t in sp.playlist_tracks("p1")] == ["s1"]
    assert calls.count("/v1/playlists/p1/items") == 1


def test_playlist_quota_used_up_falls_back_to_the_saved_copy(app, monkeypatch):
    c, m = app
    lists = {"items": [{"id": "p1", "name": "Gym", "owner": {"id": "me"}, "snapshot_id": "A"}], "next": None}
    sp, _ = _sp_with(m, monkeypatch, lambda p: (200, lists) if p.endswith("/me/playlists") else (200, {"items": [{"item": TRACK}], "next": None}))
    with m.db.db() as con:
        sp.con = con
        sp.playlists(); sp.playlist_tracks("p1")
    out = {"error": {"status": 429, "reason": "QUOTA_EXCEEDED"}}
    sp2, _ = _sp_with(m, monkeypatch, lambda p: (429, out))
    with m.db.db() as con:
        sp2.con = con
        assert [p["id"] for p in sp2.playlists()] == ["p1"] and sp2.stale
        assert [t["id"] for t in sp2.playlist_tracks("p1")] == ["s1"]
