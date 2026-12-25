"""The guided setup: order, resuming, keys checked at once, errors in plain words, waiting for Google."""
import json
import os
import re
import time

import httpx
import pytest
from test_battle_web import BASE, add_run, app, connect_both, make, text  # noqa: F401  (fixtures)

JSON = {"accept": "application/json"}
SP = {"client_id": "a" * 32, "client_secret": "b" * 32}
GOOGLE = {"client_id": "1-x.apps.googleusercontent.com", "client_secret": "GOCSPX-x"}


def answer(monkeypatch, reply):
    """reply(url, data) -> (status, body); returns the calls made."""
    calls = []

    def post(url, data=None, **k):
        calls.append((url, dict(data or {})))
        code, body = reply(url, data or {})
        return httpx.Response(code, json=body, request=httpx.Request("POST", url))
    monkeypatch.setattr(httpx, "post", post)
    return calls


def google(token):
    return lambda url, d: (200, {"device_code": "DEV", "user_code": "ABC-DEF", "verification_url": "https://www.google.com/device",
                                 "expires_in": 1800, "interval": 5}) if "device/code" in url else token


def at(c) -> str:
    return c.get("/setup", follow_redirects=False).headers["location"]


def heading(html) -> str:
    return text(re.search(r"<h1>(.*?)</h1>", html, re.S).group(1))


def test_every_screen_opens_with_one_task_and_no_inline_styles(app):
    c, m = app
    from musicsync import guide
    connect_both(m.db)
    for s in guide.NAMES:
        r = c.get(f"/setup/{s}")
        assert r.status_code == 200, s
        assert r.text.count("<h1") == 1 and " style=" not in r.text and "<script>" not in r.text, s
        assert len(re.findall(r'class="btn main"', r.text)) <= 1, s   # one main action
    assert c.get("/setup/nope").status_code == 404


def test_setup_resumes_where_it_stopped(app):
    c, m = app
    assert at(c) == "/setup/welcome"
    c.post("/setup/go", data={"to": "spotify-app"})
    assert at(c) == "/setup/spotify-app"
    with m.db.db() as con:
        m.db.put(con, "spotify_app", SP)
    assert at(c) == "/setup/spotify-keys"
    with m.db.db() as con:
        m.db.put(con, "spotify_user", {"id": "me", "name": "Alex"})
    assert at(c) == "/setup/google-api"      # Spotify done: the next service
    c.post("/setup/go", data={"to": "google-publish"})
    assert at(c) == "/setup/google-publish"
    with m.db.db() as con:
        m.db.put(con, "ytm_app", GOOGLE)
    assert at(c) == "/setup/google-code"
    connect_both(m.db)
    assert at(c) == "/setup/first-sync"
    add_run(m.db, dry=1, summary={"spotify_likes": 1, "ytm_likes": 0, "liked_on_ytm": 1})
    assert at(c) == "/setup/first-sync"      # a preview is not a sync yet
    assert "Start syncing" in c.get("/setup").text
    add_run(m.db, summary={"spotify_likes": 1, "ytm_likes": 1})
    assert at(c) == "/settings"


def test_screens_that_need_a_connection_wait_for_it(app):
    c, m = app
    for s in ("google-code", "first-sync", "done"):
        assert c.get(f"/setup/{s}", follow_redirects=False).headers["location"] == "/setup"
    assert c.post("/setup/go", data={"to": "elsewhere"}).status_code == 400


def test_back_skips_a_connected_service(app):
    c, m = app
    assert 'href="/setup/spotify-app"' in c.get("/setup/spotify-keys").text
    with m.db.db() as con:
        m.db.put(con, "spotify_user", {"id": "me", "name": "Alex"})
    assert 'class="back"' not in c.get("/setup/google-api").text
    assert 'class="back" href="/setup/google-api"' in c.get("/setup/google-consent").text


def test_the_exact_redirect_address_is_shown_to_copy(make):
    c, m = make(base_url="https://music.example.com")
    html = c.get("/setup/spotify-app").text
    assert 'data-copy="https://music.example.com/auth/spotify/callback"' in html


@pytest.mark.parametrize("said, told", [("Invalid client secret", "doesn’t belong to this Client ID"), ("Invalid client", "weren’t recognised")])
def test_wrong_spotify_keys_are_said_at_once_and_not_saved(app, monkeypatch, said, told):
    c, m = app
    answer(monkeypatch, lambda u, d: (400, {"error": "invalid_client", "error_description": said}))
    r = c.post("/setup/spotify-app", data=SP, headers=JSON)
    assert r.status_code == 422 and told in r.json()["error"] and r.json()["detail"] == said
    r = c.post("/setup/spotify-app", data=SP)                     # without scripts: the form again, the ID still in it
    assert r.status_code == 422 and told in r.text and f'value="{SP["client_id"]}"' in r.text and SP["client_secret"] not in r.text
    with m.db.db() as con:
        assert m.db.get(con, "spotify_app") is None


def test_good_spotify_keys_go_straight_to_the_sign_in(app, monkeypatch):
    c, m = app
    answer(monkeypatch, lambda u, d: (200, {"access_token": "x"}))
    assert c.post("/setup/spotify-app", data=SP, headers=JSON).json() == {"to": "/auth/spotify"}
    assert c.get("/auth/spotify", follow_redirects=False).headers["location"].startswith("https://accounts.spotify.com/")


def test_spotify_keys_in_each_others_box_are_put_right(app, monkeypatch):
    import base64
    c, m = app

    def post(url, data=None, headers=None, **k):
        good = base64.b64decode(headers["Authorization"][6:]).decode() == f"{SP['client_id']}:{SP['client_secret']}"
        return httpx.Response(200 if good else 400, json={} if good else {"error": "invalid_client"}, request=httpx.Request("POST", url))
    monkeypatch.setattr(httpx, "post", post)
    swapped = {"client_id": SP["client_secret"], "client_secret": SP["client_id"]}
    assert c.post("/setup/spotify-app", data=swapped, headers=JSON).json() == {"to": "/auth/spotify"}
    with m.db.db() as con:
        assert m.db.get(con, "spotify_app") == SP


def test_going_back_after_connecting_says_so(app):
    c, m = app
    connect_both(m.db)
    for s, h in (("spotify-keys", "Spotify is connected"), ("google-code", "YouTube Music is connected")):
        assert heading(c.get(f"/setup/{s}").text) == h


def test_publishing_has_a_way_on_without_a_website(app):
    c, m = app
    html = text(c.get("/setup/google-publish").text)
    assert "greyed out" in html and "Test users" in html and "every 7 days" in html


@pytest.mark.parametrize("error, button, to", [
    ('SpotifyError: token request failed: 400 {"error":"invalid_grant","error_description":"Refresh token expired"}', "Sign in to Spotify", "/auth/spotify"),
    ("YTMError: Google sign-in expired or was revoked (invalid_grant); sign in again", "Sign in to YouTube Music", "/settings#google"),
    ("YTMError: YouTube API 403 accessNotConfigured: it is disabled", "Turn on YouTube", "/setup/google-api")])
def test_a_failed_sync_leads_to_what_fixes_it(app, error, button, to):
    c, m = app
    connect_both(m.db)
    rid = add_run(m.db, status="error", error=error)
    for page in ("/", f"/runs/{rid}"):
        html = c.get(page).text
        assert re.search(rf'<a class="btn main" href="{re.escape(to)}">.*?{button}</a>', html, re.S) and "Try again" in html, page
        assert html.count('class="btn main"') == 1


def test_spotify_sign_in_about_to_end_is_said_on_home(app):
    c, m = app
    connect_both(m.db)
    add_run(m.db, summary={"spotify_likes": 1, "ytm_likes": 1})
    for days, told in ((10, False), (170, True)):
        with m.db.db() as con:
            m.db.put(con, "spotify_signed_in", time.time() - days * 86400)
        assert ("Sign in to Spotify again soon" in c.get("/").text) is told


def test_spotify_out_of_reach_does_not_block_setup(app):
    c, m = app
    assert c.post("/setup/spotify-app", data=SP, headers=JSON).json() == {"to": "/auth/spotify"}


def test_saying_no_on_spotifys_page_comes_back_with_a_way_on(app):
    c, m = app
    with m.db.db() as con:
        m.db.put(con, "spotify_app", SP)
        m.db.put(con, "spotify_state", {"state": "s", "at": time.time()})
    r = c.get("/auth/spotify/callback?state=s&error=access_denied")
    assert "Access wasn’t allowed" in r.text and heading(r.text) == "Sign in to Spotify" and 'href="/auth/spotify"' in r.text


@pytest.mark.parametrize("cid, secret, told", [
    ("GOCSPX-x", "1.apps.googleusercontent.com", "swapped"),
    ("123", "GOCSPX-x", "ends in .apps.googleusercontent.com"),
    ("1.apps.googleusercontent.com", "", "Paste both"),
    ("same", "same", "same text twice")])
def test_mixed_up_google_keys_are_caught_before_asking_google(app, monkeypatch, cid, secret, told):
    c, m = app
    calls = answer(monkeypatch, google((400, {})))
    r = c.post("/setup/ytm-app", data={"client_id": cid, "client_secret": secret}, headers=JSON)
    assert r.status_code == 422 and told in r.json()["error"] and calls == []


def test_wrong_client_type_and_wrong_secret(app, monkeypatch):
    c, m = app
    answer(monkeypatch, lambda u, d: (401, {"error": "invalid_client", "error_description": "Invalid client type."}))
    assert "TVs and Limited Input devices" in c.post("/setup/ytm-app", data=GOOGLE, headers=JSON).json()["error"]
    answer(monkeypatch, google((401, {"error": "invalid_client", "error_description": "The provided client secret is invalid."})))
    assert "create a new client" in c.post("/setup/ytm-app", data=GOOGLE, headers=JSON).json()["error"]
    with m.db.db() as con:
        assert m.db.get(con, "ytm_app") is None and m.db.get(con, "ytm_pending") is None


def test_refused_new_google_keys_keep_the_old_ones(app, monkeypatch):
    c, m = app
    connect_both(m.db)
    with m.db.db() as con:
        old = m.db.get(con, "ytm_app")
    answer(monkeypatch, lambda u, d: (401, {"error": "invalid_client", "error_description": "The OAuth client was not found."}))
    assert c.post("/setup/ytm-app", data=GOOGLE, headers=JSON).status_code == 422
    with m.db.db() as con:
        assert m.db.get(con, "ytm_app") == old and m.db.get(con, "ytm_auth")


def test_google_poll_waits_then_moves_on(app, monkeypatch):
    c, m = app
    with m.db.db() as con:
        m.db.put(con, "spotify_user", {"id": "me", "name": "Alex"})
    pending = (428, {"error": "authorization_pending"})
    answer(monkeypatch, google(pending))
    assert c.post("/setup/ytm-app", data=GOOGLE, headers=JSON).json() == {"to": "/setup/google-code"}
    html = c.get("/setup/google-code").text
    assert "ABC-DEF" in html and 'data-poll="5"' in html and "DEV" not in text(html)
    assert c.post("/setup/google-poll").json() == {"state": "waiting"}
    answer(monkeypatch, google((403, {"error": "slow_down"})))
    assert c.post("/setup/google-poll").json() == {"state": "slow"}
    monkeypatch.setattr(m.web.ytm, "check", lambda con: m.db.put(con, "ytm_check", {"ok": True, "error": None, "at": 0}))
    answer(monkeypatch, google((200, {"access_token": "t", "refresh_token": "r", "expires_in": 3600})))
    assert c.post("/setup/google-poll").json() == {"state": "over"}
    assert at(c) == "/setup/first-sync"


@pytest.mark.parametrize("why, told", [("access_denied", "Access wasn’t allowed"), ("expired_token", "The last code ran out")])
def test_a_refused_or_old_code_offers_a_new_one(app, monkeypatch, why, told):
    c, m = app
    with m.db.db() as con:
        m.db.put(con, "spotify_user", {"id": "me", "name": "Alex"})
        m.db.put(con, "ytm_app", GOOGLE)
        m.db.put(con, "ytm_pending", {"user_code": "ABC-DEF", "device_code": "D", "verification_url": "https://g", "started": time.time(), "expires_in": 1800})
    answer(monkeypatch, google((400, {"error": why})))
    assert c.post("/setup/google-poll").json() == {"state": "over"}
    html = c.get("/setup").text
    assert told in html and heading(html) == "Get a new code" and "ABC-DEF" not in html and "data-poll" not in html


def test_api_still_off_sends_back_to_turning_it_on(app):
    c, m = app
    connect_both(m.db)
    with m.db.db() as con:
        m.db.put(con, "ytm_check", {"ok": False, "at": 0, "error": "YouTube Data API v3 has not been used in project 1 before or it is disabled."})
    html = c.get("/setup").text
    assert heading(html) == "Turn on YouTube" and "still off in your Google project" in html and "Test again" in html


def test_first_sync_says_what_it_adds_and_how_long(app):
    c, m = app
    connect_both(m.db)
    add_run(m.db, dry=1, summary={"spotify_likes": 9, "ytm_likes": 2, "liked_on_ytm": 420, "added_to_ytm_playlists": 96, "liked_on_spotify": 1,
                                  "likes_review": 3, "ytm_days": 4, "notes": []})
    t = text(c.get("/setup").text)
    assert "516" in t and "420 likes, 96 playlist songs" in t and "1 like, 0 playlist songs" in t
    assert "about 4 days" in t and "3 songs will wait for you to check" in t


def test_sync_only_returns_to_known_pages(app, monkeypatch):
    c, m = app
    connect_both(m.db)
    monkeypatch.setattr(m.web.jobs, "run_locked", lambda *a: None)
    monkeypatch.setattr(m.web.time, "sleep", lambda s: None)
    go = lambda to: c.post("/sync", data={"dry": "1", "next": to}, follow_redirects=False).headers["location"]
    assert go("/setup/first-sync") == "/setup/first-sync" and go("https://evil.example") == "/" and go("//evil.example") == "/"


def test_old_addresses_still_work(app):
    c, m = app
    connect_both(m.db)
    for old, new in (("/playlists", "/library"), ("/review", "/library/check")):
        r = c.get(old, follow_redirects=False)
        assert r.status_code == 302 and r.headers["location"] == new and c.get(old).status_code == 200


def test_localhost_goes_to_the_address_spotify_knows(app):
    c, m = app
    r = c.get("http://localhost:8821/stats?range=long_term", follow_redirects=False)
    assert r.status_code == 307 and r.headers["location"] == "http://127.0.0.1:8821/stats?range=long_term"


def test_unknown_page_has_a_way_home_and_json_stays_json(app):
    c, m = app
    r = c.get("/nope", headers={"accept": "text/html"})
    assert r.status_code == 404 and 'href="/"' in r.text and "Nothing here" in r.text
    assert c.get("/nope", headers=JSON).json() == {"detail": "Not Found"}


# --- starting with one command ----------------------------------------------------------------
def test_started_with_nothing_set_makes_a_password_once(tmp_path, monkeypatch, capsys):
    from musicsync import cli, db
    monkeypatch.setattr(db, "DATA_DIR", tmp_path / "new")
    for k in ("MUSICSYNC_BASE_URL", "MUSICSYNC_PASSWORD", "MUSICSYNC_AUTH"):
        monkeypatch.setenv(k, "")
    assert cli._ready(9000) is True
    word, out = os.environ["MUSICSYNC_PASSWORD"], capsys.readouterr().out
    assert re.fullmatch(r"[a-z2-9]{5}(-[a-z2-9]{5}){2}", word) and word in out and "http://127.0.0.1:9000" in out
    path = tmp_path / "new" / "password.txt"
    assert path.stat().st_mode & 0o777 == 0o600 and os.environ["MUSICSYNC_BASE_URL"] == "http://127.0.0.1:9000"
    monkeypatch.setenv("MUSICSYNC_PASSWORD", "")
    cli._ready(9000)
    assert os.environ["MUSICSYNC_PASSWORD"] == word   # the same one next time


@pytest.mark.parametrize("auth, password", [("proxy", ""), ("password", "my own long password")])
def test_a_configured_server_gets_no_made_up_password(tmp_path, monkeypatch, capsys, auth, password):
    from musicsync import cli, db
    monkeypatch.setattr(db, "DATA_DIR", tmp_path)
    monkeypatch.setenv("MUSICSYNC_BASE_URL", "https://music.example.com")
    monkeypatch.setenv("MUSICSYNC_AUTH", auth)
    monkeypatch.setenv("MUSICSYNC_PASSWORD", password)
    assert cli._ready(8821) is False
    assert not (tmp_path / "password.txt").exists() and os.environ["MUSICSYNC_PASSWORD"] == password
    assert "my own" not in capsys.readouterr().out


# --- Stats: one range for the parts that have dates -------------------------------------------
def test_stats_window_follows_the_range(app):
    c, m = app
    now = time.time()
    with m.db.db() as con:
        for i, days in enumerate((2, 10, 40, 100, 400)):
            m.db.upsert_track(con, "spotify", {"id": f"s{i}", "title": f"S{i}", "artists": ["A"], "extra": {"release_date": "2020-01-01"}})
            con.execute("INSERT INTO likes (service, track_id, first_seen, liked_at) VALUES ('spotify',?,?,?)", (f"s{i}", now, now - days * 86400))
    assert "2 new songs in the last 4 weeks" in c.get("/stats?range=short_term").text
    assert "4 new songs in the last 6 months" in c.get("/stats?range=medium_term").text
    whole = c.get("/stats?range=long_term").text
    assert "biggest month" in whole and "5 Spotify likes you made yourself" in whole
    for r in ("short_term", "medium_term", "long_term"):   # the library itself never changes with the range
        assert "5 songs you like" in text(c.get(f"/stats?range={r}").text)


# --- Home and the run pages say what is true and where to go ----------------------------------
def test_home_explains_unequal_likes_and_an_old_preview_points_to_the_latest_sync(app):
    c, m = app
    connect_both(m.db)
    old = add_run(m.db, dry=1, summary={"spotify_likes": 9, "ytm_likes": 5, "liked_on_ytm": 4})
    html = c.get(f"/runs/{old}").text
    assert "Start syncing" in html and "A sync has run since" not in html
    new = add_run(m.db, summary={"spotify_likes": 9, "ytm_likes": 7, "likes_none": 2})
    assert "2 likes have no match on the other side" in c.get("/").text
    html = c.get(f"/runs/{old}").text
    assert "A sync has run since" in html and f'href="/runs/{new}"' in html and "Sync now" not in html
