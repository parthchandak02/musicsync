"""Cover art on pages and the signed-in screenshot compare pages."""
import json
import time

from test_battle_web import PW, add_run, connect_both, make, app, sign_in  # noqa: F401  (fixtures)


def test_cover_only_allows_https_and_data_images(app):
    c, m = app
    cover = m.web.cover
    assert cover('{"image": "https://i.scdn.co/a.jpg"}') == "https://i.scdn.co/a.jpg"
    assert cover({"image": "data:image/svg+xml,x"}) == "data:image/svg+xml,x"
    assert cover('{"image": "javascript:alert(1)"}') is None
    assert cover('{"image": "http://plain.example/a.jpg"}') is None
    assert cover("not json") is None and cover(None) is None and cover('["x"]') is None


def test_stats_and_home_show_art_with_fallback(app):
    c, m = app
    connect_both(m.db)
    with m.db.db() as con:
        m.db.upsert_track(con, "spotify", {"id": "a", "title": "Yellow", "artists": ["Coldplay"], "extra": {"image": "https://i.scdn.co/y.jpg"}})
        m.db.upsert_track(con, "spotify", {"id": "b", "title": "Zebra", "artists": ["Beach House"]})
        for tid in ("a", "b"):
            con.execute("INSERT INTO likes (service, track_id, first_seen) VALUES ('spotify',?,?)", (tid, time.time()))
            con.execute("INSERT INTO plays VALUES ('spotify',?,?,'exact',NULL)", (tid, time.time()))
    add_run(m.db, summary={"spotify_likes": 2, "ytm_likes": 0, "notes": []})
    home = c.get("/").text
    assert 'src="https://i.scdn.co/y.jpg"' in home and 'loading="lazy"' in home
    stats = c.get("/stats").text
    assert 'src="https://i.scdn.co/y.jpg"' in stats
    assert '<span class="art sm" aria-hidden="true"><span>Z</span></span>' in stats   # no picture: the letter


def test_playlist_covers_come_from_the_newest_snapshot(app):
    c, m = app
    connect_both(m.db)
    with m.db.db() as con:
        m.db.upsert_track(con, "spotify", {"id": "t1", "title": "One", "artists": ["A"], "extra": {"image": "https://i.scdn.co/1.jpg"}})
        m.db.upsert_track(con, "spotify", {"id": "t2", "title": "Two", "artists": ["A"], "extra": {"image": "https://i.scdn.co/2.jpg"}})
        con.execute("INSERT INTO playlists VALUES ('spotify','p1','Road trip',1,2,?)", (time.time(),))
        con.execute("INSERT INTO playlist_snapshots (service, playlist_id, taken, items) VALUES ('spotify','p1',1,?)", (json.dumps(["t1"]),))
        con.execute("INSERT INTO playlist_snapshots (service, playlist_id, taken, items) VALUES ('spotify','p1',2,?)", (json.dumps(["nope", "t2"]),))
    assert m.web.playlist_covers() == {"sp:p1": "https://i.scdn.co/2.jpg"}
    html = c.get("/playlists").text
    assert "https://i.scdn.co/2.jpg" in html and "https://i.scdn.co/1.jpg" not in html


def test_compare_pages_need_sign_in_and_serve_only_pngs(make, tmp_path, monkeypatch):
    c, m = make(auth="password", password=PW)
    folder = tmp_path / "compare"
    folder.mkdir()
    (folder / "home-desktop-dark.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
    (folder / "notes.txt").write_text("secret")
    monkeypatch.setattr(m.web, "COMPARE", folder)
    for path in ("/compare", "/compare/home-desktop-dark.png"):
        r = c.get(path, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/login")
    sign_in(c)
    html = c.get("/compare").text
    assert "/compare/home-desktop-dark.png" in html and "notes.txt" not in html
    r = c.get("/compare/home-desktop-dark.png")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    assert c.get("/compare/notes.txt").status_code == 404
    assert c.get("/compare/..%2Fnotes.png").status_code == 404
    assert c.get("/compare/missing.png").status_code == 404
