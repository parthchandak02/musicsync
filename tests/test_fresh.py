"""fresh.py: the connector's quick live look (newest liked songs, playlist lists), kept 5 minutes."""
import importlib
import time

import pytest


@pytest.fixture
def f(tmp_path, monkeypatch):
    monkeypatch.setenv("MUSICSYNC_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("MUSICSYNC_RELAY_URL", raising=False)
    from musicsync import config, db, fresh, relay, spotify, ytm
    for mod in (db, config, spotify, ytm, relay, fresh):
        importlib.reload(mod)
    with db.db() as con:
        db.put(con, "spotify_token", {"access_token": "x", "refresh_token": "y", "expires_at": time.time() + 999})
        db.put(con, "spotify_user", {"id": "me"})
    return fresh


def sp_track(tid, name):
    return {"id": tid, "name": name, "artists": [{"name": "A"}], "album": {"name": "Al"}, "duration_ms": 1000}


def test_spotify_liked_page_is_read_once_in_5_minutes(f, monkeypatch):
    from musicsync import db, spotify
    asked = []

    class Sp:
        def __init__(self, con): pass
        def get(self, path, **kw):
            asked.append((path, kw))
            return {"total": 3359, "items": [{"added_at": "2026-12-25T10:00:00Z", "track": sp_track("s1", "One")}]}
    monkeypatch.setattr(spotify, "Spotify", Sp)
    with db.db() as con:
        at, page = f.liked(con, "spotify")
        assert page.total == 3359 and page[0][0]["id"] == "s1" and page[0][1] > 0
        f.liked(con, "spotify")
        assert asked == [("/me/tracks", {"limit": 50})]
        assert db.track(con, "spotify", "s1")["title"] == "One"   # kept in the songs cache
        assert f.liked(con, "ytm") is None   # no Mac: no live look


def test_a_failing_look_answers_none(f, monkeypatch):
    from musicsync import db, spotify

    class Sp:
        def __init__(self, con): raise spotify.SpotifyError("down")
    monkeypatch.setattr(spotify, "Spotify", Sp)
    with db.db() as con:
        assert f.liked(con, "spotify") is None and f.playlists(con, "spotify") is None


def test_ytm_lists_through_the_mac(f, monkeypatch):
    from musicsync import db, relay, ytm

    class C:
        def get_library_playlists(self, limit=None):
            return [{"playlistId": "LM", "title": "Liked Music"}, {"playlistId": "VLPLa", "title": "Road", "count": "1,204 songs"},
                    {"playlistId": "PLb", "title": "New", "count": None}]
    monkeypatch.setattr(relay, "configured", lambda: True)
    monkeypatch.setattr(relay, "signed_in", lambda con: True)
    monkeypatch.setattr(ytm, "headers_client", lambda con: C())
    with db.db() as con:
        con.execute("INSERT INTO playlists (service, service_id, name, owned, track_count, last_seen) VALUES ('ytm','PLa','Road',1,5,0)")
        at, lists = f.playlists(con, "ytm")
    assert lists == [{"id": "PLa", "name": "Road", "songs": 1204, "owned": True},
                     {"id": "PLb", "name": "New", "songs": None, "owned": None}]


def test_ytm_liked_falls_back_to_the_official_api_when_the_mac_is_signed_out(f, monkeypatch):
    from musicsync import db, relay, ytm

    class C:
        def get_liked_songs(self, limit=None): raise relay.SignedOut("YouTube answered as signed out")

    class Api:
        def call(self, method, path, cost, params):
            assert path == "playlistItems" and params["maxResults"] == 50
            return {"pageInfo": {"totalResults": 3825}, "items": [
                {"contentDetails": {"videoId": "v1"}, "snippet": {"publishedAt": "2026-12-25T11:13:00Z"}}]}
        def close(self): pass
    monkeypatch.setattr(relay, "configured", lambda: True)
    monkeypatch.setattr(relay, "signed_in", lambda con: True)
    monkeypatch.setattr(ytm, "headers_client", lambda con: C())
    monkeypatch.setattr(ytm, "DataAPI", lambda con: Api())
    monkeypatch.setattr(ytm.YTM, "_details", lambda self, ids: [{"id": i, "title": "T", "artists": ["A"]} for i in ids])
    with db.db() as con:
        assert f.liked(con, "ytm") is None and "signed out" in f.why["ytm"]   # no Google sign-in: nothing to fall back on
        db.put(con, "ytm_auth", {"kind": "oauth", "token": {}})
        f.clear()
        at, page = f.liked(con, "ytm")
    assert page.total == 3825 and page[0][0]["id"] == "v1" and page[0][1] > 0 and "ytm" not in f.why and "signed out" in f.why["mac"]
