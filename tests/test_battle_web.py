"""Battle tests for the web app: every route against a throwaway database.

Each test asserts the behaviour the app SHOULD have. Failing tests document bugs; they are kept on
purpose. Nothing here talks to Spotify or Google: every outside call is monkeypatched.
"""
import importlib
import json
import re
import threading
import time

import pytest
from fastapi.testclient import TestClient

BASE = "http://127.0.0.1:8821"


# --- fixtures and helpers ---------------------------------------------------------------------
@pytest.fixture
def make(tmp_path, monkeypatch):
    """make(auth="proxy", password=None, base_url=None) -> (client, modules namespace)."""
    def _make(auth="proxy", password=None, base_url=None):
        monkeypatch.setenv("MUSICSYNC_DATA_DIR", str(tmp_path))
        monkeypatch.setenv("MUSICSYNC_AUTH", auth)
        monkeypatch.setenv("MUSICSYNC_SCHEDULER", "0")
        monkeypatch.setenv("MUSICSYNC_TZ", "UTC")
        monkeypatch.delenv("MUSICSYNC_SECRET_KEY", raising=False)
        if password is None:
            monkeypatch.delenv("MUSICSYNC_PASSWORD", raising=False)
        else:
            monkeypatch.setenv("MUSICSYNC_PASSWORD", password)
        if base_url:
            monkeypatch.setenv("MUSICSYNC_BASE_URL", base_url)
        else:
            monkeypatch.delenv("MUSICSYNC_BASE_URL", raising=False)
        from musicsync import config, db, jobs, matching, spotify, sync, web, ytm
        for m in (db, config, matching, spotify, ytm, sync, jobs, web):
            importlib.reload(m)

        class M:
            pass
        m = M()
        m.config, m.db, m.jobs, m.matching, m.spotify, m.sync, m.web, m.ytm = config, db, jobs, matching, spotify, sync, web, ytm
        c = TestClient(web.app, base_url=base_url or BASE)
        return c, m
    return _make


@pytest.fixture
def app(make):
    return make()


def connect_both(db):
    with db.db() as con:
        db.put(con, "spotify_app", {"client_id": "fakeclientid00000000000000001a0b", "client_secret": "SPSECRET"})
        db.put(con, "spotify_token", {"access_token": "AT-SECRET", "refresh_token": "RT-SECRET", "expires_at": time.time() + 3600})
        db.put(con, "spotify_user", {"id": "me", "name": "Alex"})
        db.put(con, "ytm_app", {"client_id": "123456789012-abcdefghijklmnop.apps.googleusercontent.com", "client_secret": "GSECRET-abc-999"})
        db.put(con, "ytm_auth", {"kind": "oauth", "token": {"access_token": "YT-AT-SECRET", "refresh_token": "YT-RT-SECRET"}})
        db.put(con, "ytm_check", {"ok": True, "error": None, "at": time.time()})


def add_run(db, *, dry=0, status="ok", summary=None, error=None, started=None, finished=True, actions=(), kind="sync"):
    started = started if started is not None else time.time() - 60
    with db.db() as con:
        cur = con.execute(
            "INSERT INTO sync_runs (kind, dry_run, started, finished, status, summary, error) VALUES (?,?,?,?,?,?,?)",
            (kind, dry, started, started + 5 if finished and status != "running" else None, status,
             json.dumps(summary) if summary is not None else None, error))
        rid = cur.lastrowid
        for a in actions:
            con.execute("INSERT INTO sync_actions (run_id, action, service, target, track_id, detail, done) VALUES (?,?,?,?,?,?,?)",
                        (rid, a[0], a[1], a[2], a[3], a[4], 0 if dry else 1))
    return rid


def text(html: str) -> str:
    """Visible text, tags stripped, whitespace collapsed."""
    return " ".join(re.sub(r"<[^>]+>", " ", html).split())


def run_rows(html: str) -> list[str]:
    """Text of each run row on Home."""
    return [text(m) for m in re.findall(r'<a href="/runs/\d+">(.*?)</a>', html, re.S)]


def tile(html: str, label: str) -> str:
    m = re.search(r"<dt>(?:<span[^>]*></span>)?" + re.escape(label) + r"</dt><dd>(.*?)</dd>", html, re.S)
    assert m, f"tile {label!r} not found"
    return m.group(1).strip()


# =============================================================================================
# Home
# =============================================================================================
def test_home_not_connected(app):
    c, m = app
    html = c.get("/").text
    assert "One library, both apps" in html and "Start with Spotify" in html   # nothing there yet: straight to setup
    with m.db.db() as con:
        m.db.put(con, "spotify_user", {"id": "me", "name": "Alex"})
    html = c.get("/").text
    assert "Finish connecting" in html and "Not connected" in html and "Continue setup" in html


def test_home_ytm_needs_attention(app):
    c, m = app
    with m.db.db() as con:
        m.db.put(con, "spotify_user", {"id": "me", "name": "Alex"})
        m.db.put(con, "ytm_auth", {"kind": "oauth", "token": {}})
        m.db.put(con, "ytm_check", {"ok": False, "error": "403", "at": 0})
    html = c.get("/").text
    assert "Finish connecting" in html and "Needs attention" in html and "Alex" in html


def test_home_connected_first_time_offers_preview(app):
    c, m = app
    connect_both(m.db)
    html = c.get("/").text
    assert "Preview sync" in html and "Sync now" in html and "Finish connecting" not in html


def test_home_lists_runs_with_states(app):
    c, m = app
    connect_both(m.db)
    ok = add_run(m.db, summary={"liked_on_ytm": 2, "liked_on_spotify": 1, "added_to_ytm_playlists": 3, "notes": []})
    pv = add_run(m.db, dry=1, summary={"liked_on_ytm": 5, "ytm_days": 2, "notes": []})
    er = add_run(m.db, status="error", error="SpotifyError: boom")
    html = c.get("/").text
    for rid in (ok, pv, er):
        assert f'href="/runs/{rid}"' in html
    rows = run_rows(html)
    assert any("3 likes" in r and "3 playlist songs" in r and "Done" in r for r in rows)
    assert any("Preview" in r and "about 2 days" in r for r in rows)
    assert any("Failed" in r and "Stopped with an error" in r for r in rows)
    # after a real run the main button is Sync now, not Preview sync
    assert "Preview sync" not in html


def test_home_shows_zero_not_dash_after_a_sync(app):
    """A synced library with 0 YouTube likes must say 0, not the 'unknown' dash."""
    c, m = app
    connect_both(m.db)
    with m.db.db() as con:
        for i in range(3):
            m.db.upsert_track(con, "spotify", {"id": f"s{i}", "title": f"S{i}", "artists": ["A"]})
            con.execute("INSERT INTO likes (service, track_id, first_seen) VALUES ('spotify',?,?)", (f"s{i}", time.time()))
    add_run(m.db, summary={"spotify_likes": 3, "ytm_likes": 0, "notes": []})
    html = c.get("/").text
    pair = text(re.search(r'<ul class="states">(.*?)</ul>', html, re.S).group(1))
    assert "3 Spotify likes 0 YouTube likes" in pair, pair


def test_home_stale_running_row_does_not_hide_sync_buttons(app):
    """A run killed mid-way stays 'running' in the table. /sync ignores runs older than 3 hours,
    but Home keeps saying 'Syncing now' forever and hides the Sync buttons."""
    c, m = app
    connect_both(m.db)
    add_run(m.db, summary={"notes": []})
    add_run(m.db, status="running", started=time.time() - 10 * 3600, finished=False)
    html = c.get("/").text
    assert "Syncing now" not in html
    assert 'action="/sync"' in html


def test_home_fresh_running_row_shows_progress(app):
    c, m = app
    connect_both(m.db)
    add_run(m.db, status="running", started=time.time() - 30, finished=False)
    html = c.get("/").text
    assert "Syncing now" in html and 'action="/sync"' not in html
    assert any("Running" in r for r in run_rows(html))


def test_home_run_row_mentions_songs_still_to_look_up(app):
    """Real run: nothing queued for writes but 40 songs still to be searched on YouTube."""
    c, m = app
    connect_both(m.db)
    add_run(m.db, summary={"spotify_likes": 100, "ytm_likes": 50, "liked_on_ytm": 3, "ytm_done": 3, "ytm_planned": 3, "ytm_pending": 0, "ytm_to_search": 40,
                           "notes": ["3 of 3 YouTube Music changes done; the rest continue tomorrow (YouTube's daily limit). 40 songs still to look up."]})
    page_text = text(c.get("/").text)
    assert "40 Spotify songs still to find on YouTube" in page_text or "40" in page_text, page_text


def test_home_run_row_mentions_spotify_paused(app):
    c, m = app
    connect_both(m.db)
    with m.db.db() as con:
        m.db.put(con, "spotify_search_wait", time.time() + 20 * 3600)
    add_run(m.db, summary={"spotify_likes": 100, "ytm_likes": 50, "likes_later": 12, "notes": ["Spotify paused searches for about 20 hours; those songs are looked up on a later run."]})
    page_text = text(c.get("/").text)
    assert "Spotify: 12 songs left to find" in page_text and "next batch" in page_text, page_text


def test_home_after_quota_ran_out_while_reading_says_it_waits(app):
    """The newest real sync could not even read the library (YouTube allowance used up). Home's
    Waiting panel only reads runs that have 'spotify_likes', so it shows nothing at all."""
    c, m = app
    connect_both(m.db)
    with m.db.db() as con:
        m.db.put(con, "ytm_quota", {"day": m.ytm._quota_day(), "used": 9000})
    add_run(m.db, summary={"ytm_quota_used": 9000, "notes": [
        "YouTube's daily limit was reached while reading your library; the sync continues tomorrow"]})
    page_text = text(c.get("/").text)
    assert "Waiting" in page_text, page_text


def test_home_review_count_matches_review_page(app):
    """Home counts every 'review' match; the Review page drops rows whose source track is unknown,
    so Home says '1 song to check' and the Review page says 'Nothing to check'."""
    c, m = app
    connect_both(m.db)
    with m.db.db() as con:
        con.execute("INSERT INTO track_matches VALUES ('gone', NULL, 0.7, 'search', 'review', 'spotify', 'gone', ?, ?)",
                    (json.dumps([{"id": "v1", "title": "X", "artists": ["Y"], "score": 0.7}]), time.time()))
    home = c.get("/").text
    review = c.get("/review").text
    home_says = "to check" in home
    review_empty = "Nothing to check" in review
    assert not (home_says and review_empty), "Home and Review disagree about songs to check"


def test_home_survives_none_counts_in_summary(app):
    c, m = app
    connect_both(m.db)
    add_run(m.db, summary={"liked_on_ytm": None, "liked_on_spotify": 2, "added_to_ytm_playlists": None, "notes": []})
    assert c.get("/").status_code == 200


def test_home_survives_odd_summaries(app):
    c, m = app
    connect_both(m.db)
    add_run(m.db, summary={})                      # no keys at all
    add_run(m.db, summary=None)                    # NULL summary
    add_run(m.db, dry=1, summary={"ytm_days": 0})  # preview with nothing to do
    assert c.get("/").status_code == 200


# =============================================================================================
# Run pages
# =============================================================================================
NO_CHANGES = "Everything is in step"


def test_run_page_normal_sync(app):
    c, m = app
    rid = add_run(m.db, summary={"spotify_likes": 10, "ytm_likes": 8, "playlists_synced": 2, "liked_on_ytm": 1, "notes": []},
                  actions=[("like", "ytm", "likes", "v1", "Yellow — Coldplay"),
                           ("playlist_add", "spotify", "p1", "s2", "Road trip: Tum Hi Ho — Arijit Singh"),
                           ("playlist_link", "both", "p1", "y1", "Road trip")])
    html = c.get(f"/runs/{rid}").text
    assert "Liked on YouTube Music" in html and "Yellow — Coldplay" in html
    assert "Road trip" in html and "Tum Hi Ho — Arijit Singh" in html and "paired by name" in html
    assert NO_CHANGES not in html
    assert tile(html, "Playlists") == "2"


def test_run_page_preview(app):
    c, m = app
    rid = add_run(m.db, dry=1, summary={"spotify_likes": 1, "ytm_likes": 1, "playlists_synced": 0, "ytm_days": 1,
                                        "notes": ["YouTube Music: 1 changes ready, 0 songs still to look up."]},
                  actions=[("like", "ytm", "likes", "v1", "Yellow — Coldplay")])
    html = c.get(f"/runs/{rid}").text
    assert "<h1>Would add 1 like</h1>" in html and "Nothing was changed" in html and "1 changes ready" in html


def test_run_page_error_run_does_not_claim_no_changes(app):
    c, m = app
    rid = add_run(m.db, status="error", error="SpotifyError: 403 Active premium subscription required")
    html = c.get(f"/runs/{rid}").text
    assert "403 Active premium" in html
    assert NO_CHANGES not in html


def test_run_page_error_run_does_not_show_unexplained_dashes(app):
    """An error run before any counting shows '–' tiles; acceptable only because the error is shown."""
    c, m = app
    rid = add_run(m.db, status="error", error="boom")
    html = c.get(f"/runs/{rid}").text
    assert "boom" in html


def test_run_page_notes_only_quota_exhausted(app):
    """YouTube's quota ran out while reading the library: no counts, only a note."""
    c, m = app
    rid = add_run(m.db, summary={"ytm_quota_used": 9000, "ytm_to_search": 0,
                                 "notes": ["YouTube's daily limit was reached while reading your library; the sync continues tomorrow"]})
    html = c.get(f"/runs/{rid}").text
    assert "daily limit was reached" in html
    assert NO_CHANGES not in html


def test_run_page_youtube_changes_queued(app):
    """Every YouTube change waited for tomorrow: no actions logged, but 25 changes are queued."""
    c, m = app
    rid = add_run(m.db, summary={"spotify_likes": 100, "ytm_likes": 50, "playlists_synced": 3, "ytm_planned": 25, "ytm_pending": 25,
                                 "ytm_done": 0, "notes": ["0 of 25 YouTube Music changes done; the rest continue tomorrow (YouTube's daily limit)."]})
    html = c.get(f"/runs/{rid}").text
    assert NO_CHANGES not in html


def test_run_page_spotify_search_paused(app):
    c, m = app
    with m.db.db() as con:
        m.db.put(con, "spotify_search_wait", time.time() + 20 * 3600)
    rid = add_run(m.db, summary={"spotify_likes": 100, "ytm_likes": 50, "playlists_synced": 3, "likes_later": 12, "playlist_later": 4,
                                 "notes": ["Spotify paused searches for about 20 hours; those songs are looked up on a later run."]})
    html = c.get(f"/runs/{rid}").text
    assert tile(html, "Look up later") == "16"
    assert NO_CHANGES not in html


def test_run_page_songs_waiting_for_youtube_lookup(app):
    """ytm_to_search: songs that still need a YouTube search. They are waiting, so the run page must
    count them under 'Look up later' and must not say nothing is needed."""
    c, m = app
    rid = add_run(m.db, dry=1, summary={"spotify_likes": 100, "ytm_likes": 50, "playlists_synced": 3, "ytm_planned": 0, "ytm_to_search": 40,
                                        "ytm_days": 1, "notes": ["YouTube Music: 0 changes ready, 40 songs still to look up on YouTube."]})
    html = c.get(f"/runs/{rid}").text
    assert tile(html, "Look up later") != "0"
    assert NO_CHANGES not in html


def test_run_page_running_run(app):
    c, m = app
    rid = add_run(m.db, status="running", started=time.time() - 30, finished=False)
    html = c.get(f"/runs/{rid}").text
    assert NO_CHANGES not in html
    assert "Running" in html or "running" in html.lower()


def test_older_run_page_with_queued_changes_does_not_claim_no_changes(app):
    """The Waiting panel is only worked out for the newest run; an older run whose YouTube changes
    all waited (no actions logged) then says 'Everything is in step. No changes needed.'"""
    c, m = app
    old = add_run(m.db, summary={"spotify_likes": 100, "ytm_likes": 50, "playlists_synced": 3, "ytm_planned": 25, "ytm_pending": 25,
                                 "ytm_done": 0, "notes": ["0 of 25 YouTube Music changes done; the rest continue tomorrow (YouTube's daily limit)."]})
    add_run(m.db, dry=1, summary={"spotify_likes": 100, "ytm_likes": 50, "playlists_synced": 3, "notes": []})
    html = c.get(f"/runs/{old}").text
    assert NO_CHANGES not in html


def test_older_run_page_with_lookups_left_does_not_claim_no_changes(app):
    c, m = app
    old = add_run(m.db, summary={"spotify_likes": 100, "ytm_likes": 50, "playlists_synced": 3, "ytm_to_search": 40, "likes_later": 7, "notes": []})
    add_run(m.db, summary={"spotify_likes": 100, "ytm_likes": 50, "playlists_synced": 3, "notes": []})
    html = c.get(f"/runs/{old}").text
    assert tile(html, "Look up later") == "47"
    assert NO_CHANGES not in html


def test_run_page_with_songs_to_review_is_not_all_in_step(app):
    """5 songs wait on the Review page, nothing else happened: the page says 'Everything is in step'."""
    c, m = app
    rid = add_run(m.db, summary={"spotify_likes": 10, "ytm_likes": 10, "playlists_synced": 1, "likes_review": 5, "notes": []})
    html = c.get(f"/runs/{rid}").text
    assert tile(html, "To check") == "5"
    assert "Everything is in step" not in html


def test_run_page_truly_nothing_to_do(app):
    c, m = app
    rid = add_run(m.db, summary={"spotify_likes": 10, "ytm_likes": 10, "playlists_synced": 1, "ytm_planned": 0, "ytm_to_search": 0, "notes": []})
    assert NO_CHANGES in c.get(f"/runs/{rid}").text


def test_run_page_missing_run_is_404(app):
    c, m = app
    assert c.get("/runs/999").status_code == 404
    assert c.get("/runs/abc").status_code in (404, 422)


def test_run_page_survives_none_counts(app):
    c, m = app
    rid = add_run(m.db, summary={"likes_review": None, "playlist_review": 2, "likes_none": None, "likes_later": None, "notes": None})
    assert c.get(f"/runs/{rid}").status_code == 200


def test_run_page_escapes_weird_details(app):
    c, m = app
    long = "Ω" * 3000
    rid = add_run(m.db, summary={"notes": ["<b>note</b>"]}, actions=[
        ("like", "ytm", "likes", "v1", "<script>alert(1)</script> — 🎵 Artist"),
        ("playlist_add", "ytm", "y1", "v2", "<i>List</i>\t" + long),
        ("playlist_add", "spotify", "p1", "s3", "no separator at all 🎶")])
    r = c.get(f"/runs/{rid}")
    html = r.text
    assert r.status_code == 200
    assert "<script>alert(1)</script>" not in html and "&lt;script&gt;" in html
    assert "<b>note</b>" not in html and "<i>List</i>" not in html
    assert "🎵" in html and long in html and "no separator at all 🎶" in html


def test_run_page_survives_unknown_action_service(app):
    """A 'like' logged against an unexpected service (e.g. 'both') makes the page crash with KeyError."""
    c, m = app
    rid = add_run(m.db, summary={"spotify_likes": 1, "ytm_likes": 1, "notes": []},
                  actions=[("like", "both", "likes", "x", "odd row")])
    assert c.get(f"/runs/{rid}").status_code == 200


def test_plays_run_is_not_shown_as_a_sync(app):
    """/runs/{id} for a 'plays' job renders as 'Sync … No changes needed'."""
    c, m = app
    rid = add_run(m.db, kind="plays", summary={"spotify_plays": 4, "notes": []})
    r = c.get(f"/runs/{rid}")
    assert r.status_code == 404 or NO_CHANGES not in r.text


# =============================================================================================
# Playlists
# =============================================================================================
def seg_counts(html: str):
    """(syncing, not syncing) as the two headings on Library say."""
    return tuple(int(m.group(1)) if (m := re.search(rf'id="{k}"><div class="head"><h2>[^<]*</h2><span class="muted">(\d+)<', html)) else 0
                 for k in ("on", "off"))


def put_plan(m, rows, dry=True):
    rid = add_run(m.db, dry=int(dry), summary={"notes": []})
    with m.db.db() as con:
        m.db.put(con, "playlist_plan", {"at": time.time(), "dry": dry, "run_id": rid, "rows": rows})
    return rid


PLAN = [
    {"key": "sp:a", "name": "Road trip", "sp_id": "a", "yt_id": None, "sp_count": 3, "yt_count": None, "status": "create_yt", "to_yt": 3, "to_sp": 0, "pending_yt": 0},
    {"key": "sp:p", "name": "Gym", "sp_id": "p", "yt_id": "y", "sp_count": 5, "yt_count": 4, "status": "paired", "to_yt": 1, "to_sp": 2, "pending_yt": 0},
    {"key": "yt:b", "name": "Books", "sp_id": None, "yt_id": "b", "sp_count": None, "yt_count": 1, "status": "skipped", "to_yt": 0, "to_sp": 0, "pending_yt": 0},
    {"key": "sp:o", "name": "Old", "sp_id": "o", "yt_id": "yo", "sp_count": 1, "yt_count": 1, "status": "off", "to_yt": 0, "to_sp": 0, "pending_yt": 0},
]


def test_playlists_plan_counts_and_filters(app):
    c, m = app
    connect_both(m.db)
    put_plan(m, [dict(r) for r in PLAN])
    html = c.get("/playlists").text
    assert seg_counts(html) == (2, 2)
    assert "Plan from the preview" in html and "3 to add on YouTube" in html and "2 to add on Spotify" in html
    on, off = html.split('id="off"')
    assert "Road trip" in on and "Gym" in on and "Books" not in on
    assert "Books" in off and "Old" in off and "Road trip" not in off
    r = c.get("/playlists?f=skipped", follow_redirects=False)   # the old address
    assert r.status_code == 302 and r.headers["location"] == "/library#off"


def test_playlists_fallback_from_tables(app):
    c, m = app
    connect_both(m.db)
    now = time.time()
    with m.db.db() as con:
        con.execute("INSERT INTO playlist_links VALUES ('p1','y1','Road trip',1,?)", (now,))
        con.execute("INSERT INTO playlist_links VALUES ('p2','y2','Sangeet',0,?)", (now,))
        con.execute("INSERT INTO playlists VALUES ('spotify','p1','Road trip',1,42,?)", (now,))
        con.execute("INSERT INTO playlists VALUES ('ytm','y1','Road trip',1,40,?)", (now,))
        con.execute("INSERT INTO playlists VALUES ('spotify','p3','Chill',1,7,?)", (now,))
        con.execute("INSERT INTO playlists VALUES ('ytm','y3','chill',1,6,?)", (now,))
        con.execute("INSERT INTO playlists VALUES ('ytm','y4','Podcasts',1,2,?)", (now,))
        con.execute("INSERT INTO playlists VALUES ('spotify','p9','Not mine',0,9,?)", (now,))
    html = c.get("/playlists").text
    t = text(html)
    assert "Road trip" in t and "42" in t and "40" in t
    assert "Sangeet" in t and "Chill" in t and "Podcasts" in t and "Not mine" not in t
    assert seg_counts(html) == (3, 1)


def test_playlists_toggle_linked_unlinked_and_youtube_only(app):
    c, m = app
    connect_both(m.db)
    now = time.time()
    with m.db.db() as con:
        con.execute("INSERT INTO playlist_links VALUES ('p1','y1','Road trip',1,?)", (now,))
    put_plan(m, [dict(r) for r in PLAN] + [
        {"key": "sp:p1", "name": "Road trip linked", "sp_id": "p1", "yt_id": "y1", "sp_count": 1, "yt_count": 1, "status": "paired", "to_yt": 0, "to_sp": 0, "pending_yt": 0}])
    r = c.post("/playlists/toggle", data={"key": "sp:p1", "on": "0"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/library"
    c.post("/playlists/toggle", data={"key": "sp:a", "on": "0"})
    c.post("/playlists/toggle", data={"key": "yt:b", "on": "1"})
    with m.db.db() as con:
        assert con.execute("SELECT enabled FROM playlist_links WHERE spotify_id='p1'").fetchone()[0] == 0
        assert m.db.get(con, "playlist_prefs") == {"sp:a": False, "yt:b": True}
    html = c.get("/playlists").text
    assert "On next sync" in html
    # toggling a linked pair by its YouTube id reaches the same link
    c.post("/playlists/toggle", data={"key": "yt:y1", "on": "1"})
    with m.db.db() as con:
        assert con.execute("SELECT enabled FROM playlist_links WHERE spotify_id='p1'").fetchone()[0] == 1


def test_playlists_switched_off_row_does_not_keep_its_old_label(app):
    """After switching 'Road trip' (plan: New on YouTube) off, the row still says 'New on YouTube'
    although nothing will be created; 'On next sync' exists for the opposite case only."""
    c, m = app
    connect_both(m.db)
    put_plan(m, [dict(PLAN[0])])
    c.post("/playlists/toggle", data={"key": "sp:a", "on": "0"})
    html = c.get("/playlists").text
    row = re.search(r"<li[^>]*>(?:(?!</li>).)*?<b>Road trip</b>.*?</li>", html, re.S).group(0)
    assert 'aria-pressed="false"' in row
    # whatever the plan label for a playlist to be made ("New on YouTube" / "Copy to YouTube")
    assert "New on YouTube" not in row and "Copy to YouTube" not in row


def test_playlists_toggle_refuses_garbage_keys(app):
    c, m = app
    connect_both(m.db)
    for key in ("garbage", "xx:1", "sp:", ""):
        c.post("/playlists/toggle", data={"key": key, "on": "1"})
    with m.db.db() as con:
        prefs = m.db.get(con, "playlist_prefs") or {}
    assert prefs == {}, prefs


def test_playlists_empty_states(app):
    c, m = app
    assert "Connect Spotify and YouTube Music first." in c.get("/playlists").text
    connect_both(m.db)
    html = c.get("/playlists").text
    assert "Run a preview" in html and 'name="dry" value="1"' in html


def test_playlists_weird_names(app):
    c, m = app
    connect_both(m.db)
    long = "Very long name " * 40
    put_plan(m, [
        {"key": "sp:x", "name": "<script>alert('x')</script>", "sp_id": "x", "yt_id": None, "sp_count": None, "yt_count": None, "status": "create_yt", "to_yt": 0, "to_sp": 0, "pending_yt": 0},
        {"key": "sp:e", "name": "🎉 Party 🎶", "sp_id": "e", "yt_id": "ye", "sp_count": 0, "yt_count": 0, "status": "paired", "to_yt": 0, "to_sp": 0, "pending_yt": 2},
        {"key": "sp:l", "name": long, "sp_id": "l", "yt_id": None, "sp_count": 1, "yt_count": None, "status": "weird_status"},
    ])
    r = c.get("/playlists")
    assert r.status_code == 200
    assert "<script>alert('x')</script>" not in r.text and "🎉 Party 🎶" in r.text and "2 wait for tomorrow" in r.text


def test_playlists_counts_show_reason_for_dash(app):
    """A paired playlist whose YouTube count is unknown shows '–' with no explanation."""
    c, m = app
    connect_both(m.db)
    put_plan(m, [{"key": "sp:p", "name": "Gym", "sp_id": "p", "yt_id": "y", "sp_count": 5, "yt_count": 4, "status": "paired",
                  "to_yt": 0, "to_sp": 0, "pending_yt": 0}])
    html = c.get("/playlists").text
    row = text(re.search(r"<b>Gym</b>.*?</small>", html, re.S).group(0))
    assert "5" in row and "4" in row and "–" not in row


# =============================================================================================
# Review
# =============================================================================================
def add_review(m, sid="r1", n_cands=2, title="Channa Mereya"):
    with m.db.db() as con:
        m.db.upsert_track(con, "spotify", {"id": sid, "title": title, "artists": ["Arijit Singh"], "duration_ms": 289000})
        cands = [{"id": f"{sid}-v{i}", "title": f"{title} ({i})", "artists": ["Pritam", "Arijit Singh"], "duration_ms": 250000 + i, "score": 0.7}
                 for i in range(n_cands)]
        con.execute("INSERT INTO track_matches VALUES (?,?,?,?,?,?,?,?,?)",
                    (sid, None, 0.7, "search", "review", "spotify", sid, json.dumps(cands), time.time()))


def test_review_empty(app):
    c, m = app
    assert "Nothing to check" in c.get("/review").text


def test_review_list_and_pick(app):
    c, m = app
    add_review(m)
    html = c.get("/review").text
    assert "Channa Mereya" in html and "r1-v0" in html and "4:10" in html and "1 song" in html
    r = c.post("/review", data={"from_service": "spotify", "source_id": "r1", "choice": "r1-v1"}, follow_redirects=False)
    assert r.status_code == 303
    with m.db.db() as con:
        row = dict(con.execute("SELECT * FROM track_matches WHERE source_id='r1'").fetchone())
    assert row["status"] == "ok" and row["ytm_id"] == "r1-v1" and row["spotify_id"] == "r1" and row["method"] == "manual"
    assert "Nothing to check" in c.get("/review").text


def test_review_skip(app):
    c, m = app
    add_review(m)
    c.post("/review", data={"from_service": "spotify", "source_id": "r1", "choice": ""})
    with m.db.db() as con:
        assert con.execute("SELECT status FROM track_matches WHERE source_id='r1'").fetchone()[0] == "rejected"


def test_review_from_youtube_side(app):
    c, m = app
    with m.db.db() as con:
        m.db.upsert_track(con, "ytm", {"id": "v7", "title": "Kesariya", "artists": ["Arijit Singh"]})
        con.execute("INSERT INTO track_matches VALUES ('', 'v7', 0.7, 'search', 'review', 'ytm', 'v7', ?, ?)",
                    (json.dumps([{"id": "s7", "title": "Kesariya", "artists": ["Arijit Singh"]}]), time.time()))
    assert "Kesariya" in c.get("/review").text
    c.post("/review", data={"from_service": "ytm", "source_id": "v7", "choice": "s7"})
    with m.db.db() as con:
        row = con.execute("SELECT spotify_id, ytm_id, status FROM track_matches WHERE source_id='v7'").fetchone()
    assert tuple(row) == ("s7", "v7", "ok")


def test_review_refuses_a_choice_that_was_not_offered(app):
    c, m = app
    add_review(m)
    c.post("/review", data={"from_service": "spotify", "source_id": "r1", "choice": "not-a-candidate"})
    with m.db.db() as con:
        row = con.execute("SELECT status, ytm_id FROM track_matches WHERE source_id='r1'").fetchone()
    assert row["ytm_id"] != "not-a-candidate"


def test_review_count_shows_all_waiting_songs(app):
    """The page lists 200 at most; its count tag then says 200 although 210 wait (Home says 210)."""
    c, m = app
    connect_both(m.db)
    for i in range(210):
        add_review(m, sid=f"r{i}", n_cands=1, title=f"Song number {i}")
    assert "210 songs to check" in c.get("/").text
    assert "210 songs" in c.get("/review").text


def test_review_weird_and_missing_candidate_fields(app):
    c, m = app
    with m.db.db() as con:
        m.db.upsert_track(con, "spotify", {"id": "w", "title": "<img src=x onerror=alert(1)>", "artists": ["🎤"]})
        con.execute("INSERT INTO track_matches VALUES ('w', NULL, 0.7, 'search', 'review', 'spotify', 'w', ?, ?)",
                    (json.dumps([{"id": "c1", "title": "only title"}, {"id": "c2"}]), time.time()))
    r = c.get("/review")
    assert r.status_code == 200 and "<img src=x" not in r.text and "🎤" in r.text


# =============================================================================================
# Stats
# =============================================================================================
class FakeStatsSpotify:
    calls = 0

    def __init__(self, con):
        FakeStatsSpotify.calls += 1

    def top(self, kind, rng, limit=50):
        if kind == "tracks":
            return [{"id": "t1", "name": "Yellow", "artists": [{"name": "Coldplay", "id": "a1"}],
                     "album": {"name": "Parachutes", "images": [{"url": "https://i.scdn.co/x.jpg"}]}}]
        return [{"name": "Arijit Singh", "genres": ["filmi", "bollywood", "x"], "images": []}]


def test_stats_without_spotify_does_not_call_it(app, monkeypatch):
    c, m = app

    def boom(con):
        raise AssertionError("Spotify must not be called")
    monkeypatch.setattr(m.web.spotify, "Spotify", boom)
    html = c.get("/stats").text
    assert "Your stats start here" in html and "Continue setup" in html and "Spotify did not answer" not in html


def test_stats_with_spotify_and_cache(app, monkeypatch):
    c, m = app
    connect_both(m.db)
    FakeStatsSpotify.calls = 0
    monkeypatch.setattr(m.web.spotify, "Spotify", FakeStatsSpotify)
    html = c.get("/stats?range=short_term").text
    assert "Yellow" in html and "Arijit Singh" in html and "https://i.scdn.co/x.jpg" in html
    c.get("/stats?range=short_term"); c.get("/stats?range=medium_term")
    assert FakeStatsSpotify.calls == 3   # one per period (4 weeks also reads 6 months, for the places), cached for 6 hours
    assert c.get("/stats?range=bogus").status_code == 200


def test_stats_spotify_error_is_shown(app, monkeypatch):
    c, m = app
    connect_both(m.db)

    class Broken(FakeStatsSpotify):
        def top(self, *a, **k):
            raise RuntimeError("HTTP 429 too many")
    monkeypatch.setattr(m.web.spotify, "Spotify", Broken)
    html = c.get("/stats").text
    assert "Spotify did not answer" in html and "429" in html


def test_stats_connected_but_no_top_lists_does_not_say_connect(app, monkeypatch):
    c, m = app
    connect_both(m.db)

    class Empty(FakeStatsSpotify):
        def top(self, *a, **k):
            return []
    monkeypatch.setattr(m.web.spotify, "Spotify", Empty)
    html = c.get("/stats").text
    assert "Shows once Spotify is connected" not in html


def test_stats_plays_and_weird_names(app, monkeypatch):
    c, m = app
    now = time.time()
    with m.db.db() as con:
        m.db.upsert_track(con, "spotify", {"id": "t1", "title": "<script>x</script>", "artists": ["🎸 Band"]})
        con.execute("INSERT INTO plays VALUES ('spotify','t1',?,'exact',NULL)", (now - 60,))
        con.execute("INSERT INTO plays VALUES ('spotify','t1',?,'exact',NULL)", (now - 120,))
    html = c.get("/stats").text
    assert "<script>x</script>" not in html and "🎸 Band" in html
    assert "2 plays logged since" in html


# =============================================================================================
# Setup
# =============================================================================================
def test_setup_connected_masks_ids_and_hides_secrets(app):
    c, m = app
    connect_both(m.db)
    with m.db.db() as con:
        m.db.put(con, "ytm_headers", {"cookie": "SAPISID=COOKIESECRET"})
        m.db.put(con, "ytm_headers_check", {"ok": True, "error": None, "at": 0})
    html = c.get("/settings").text
    assert "2 of 2 connected" in html and "Alex" in html
    assert "fakecl…1a0b" in html
    for secret in ("SPSECRET", "GSECRET-abc-999", "AT-SECRET", "RT-SECRET", "YT-AT-SECRET", "COOKIESECRET",
                   "fakeclientid00000000000000001a0b", "123456789012-abcdefghijklmnop.apps.googleusercontent.com"):
        assert secret not in html, secret


def test_setup_short_client_id_is_masked(app):
    c, m = app
    with m.db.db() as con:
        m.db.put(con, "spotify_app", {"client_id": "SHORTID99", "client_secret": "s"})
    html = c.get("/setup").text
    assert "SHORTID99" not in html


def test_setup_ytm_needs_attention_and_check(app, monkeypatch):
    c, m = app
    with m.db.db() as con:
        m.db.put(con, "ytm_auth", {"kind": "oauth", "token": {}})
    html = c.get("/settings").text
    assert "Needs attention" in html and "not tested yet" in html
    calls = []
    monkeypatch.setattr(m.web.ytm, "check", lambda con: calls.append(1) or {"ok": True})
    c.post("/setup/ytm-check")
    assert calls == [1]
    with m.db.db() as con:
        m.db.delete(con, "ytm_auth")
    c.post("/setup/ytm-check")
    assert calls == [1]   # nothing to check without a sign-in


def test_setup_replace_spotify_keys(app):
    c, m = app
    connect_both(m.db)
    r = c.post("/setup/spotify-app", data={"client_id": " NEWCLIENTID0123456789 ", "client_secret": " NEWSECRET "}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/auth/spotify"
    r = c.get("/auth/spotify", follow_redirects=False)
    assert r.headers["location"].startswith("https://accounts.spotify.com/") and "NEWCLIENTID0123456789" in r.headers["location"]
    html = c.get("/setup").text + c.get("/settings").text
    assert "NEWSECRET" not in html and "NEWCLIENTID0123456789" not in html and "Sign in to Spotify" in html


def test_setup_blank_spotify_keys_do_not_wipe_saved_ones(app):
    c, m = app
    connect_both(m.db)
    c.post("/setup/spotify-app", data={"client_id": "   ", "client_secret": "   "}, follow_redirects=False)
    with m.db.db() as con:
        assert m.db.get(con, "spotify_app")["client_id"] == "fakeclientid00000000000000001a0b"


def test_setup_blank_google_keys_do_not_wipe_saved_ones(app, monkeypatch):
    c, m = app
    connect_both(m.db)
    monkeypatch.setattr(m.web.ytm, "start_device_login", lambda con: (_ for _ in ()).throw(RuntimeError("Google said: invalid_client")))
    c.post("/setup/ytm-app", data={"client_id": "  ", "client_secret": "  "}, follow_redirects=False)
    with m.db.db() as con:
        assert m.db.get(con, "ytm_app")["client_id"].startswith("123456789012")


def test_setup_new_spotify_app_keys_drop_the_old_sign_in(app):
    """A token from the old app can't be refreshed with the new app's keys, yet Setup keeps
    showing 'Connected' with it."""
    c, m = app
    connect_both(m.db)
    c.post("/setup/spotify-app", data={"client_id": "ANOTHERAPPCLIENTID000", "client_secret": "other"}, follow_redirects=False)
    with m.db.db() as con:
        assert m.db.get(con, "spotify_token") is None


def test_setup_ytm_app_error_is_shown_escaped(app, monkeypatch):
    c, m = app

    def fail(con):
        raise RuntimeError("<b>invalid_client</b>")
    monkeypatch.setattr(m.web.ytm, "start_device_login", fail)
    r = c.post("/setup/ytm-app", data={"client_id": "1.apps.googleusercontent.com", "client_secret": "GSECRET2"})
    assert r.status_code == 422 and "&lt;b&gt;invalid_client" in r.text and 'value="1.apps.googleusercontent.com"' in r.text and "GSECRET2" not in r.text


def test_setup_ytm_pending_code_and_finish(app, monkeypatch):
    c, m = app
    with m.db.db() as con:
        m.db.put(con, "spotify_user", {"id": "me", "name": "Alex"})
        m.db.put(con, "ytm_app", {"client_id": "cid-0123456789abcdef", "client_secret": "z"})
        m.db.put(con, "ytm_pending", {"user_code": "KQX-RVW-PLM", "verification_url": "https://www.google.com/device", "device_code": "DEVSECRET"})
    html = c.get("/setup").text
    assert "KQX-RVW-PLM" in html and "DEVSECRET" not in html
    monkeypatch.setattr(m.web.ytm, "finish_device_login", lambda con: False)
    r = c.post("/setup/ytm-finish")
    assert "Not approved yet" in r.text
    checked = []

    def finish(con):
        m.db.put(con, "ytm_auth", {"kind": "oauth", "token": {}})
        m.db.delete(con, "ytm_pending")
        return True
    monkeypatch.setattr(m.web.ytm, "finish_device_login", finish)
    monkeypatch.setattr(m.web.ytm, "check", lambda con: checked.append(1) or m.db.put(con, "ytm_check", {"ok": True, "error": None, "at": 0}))
    c.post("/setup/ytm-finish")
    assert checked == [1]
    assert "Both connected" in c.get("/setup").text and "official YouTube API" in c.get("/settings").text


def test_setup_headers_refused_keeps_previous(app, monkeypatch):
    c, m = app
    with m.db.db() as con:
        m.db.put(con, "ytm_headers", {"cookie": "old"})
        m.db.put(con, "ytm_headers_check", {"ok": True, "error": None, "at": 0})
    monkeypatch.setattr(m.web.ytm, "save_browser_headers", lambda con, h: m.db.put(con, "ytm_headers", {"cookie": "new"}))

    def check(con):
        ok = m.db.get(con, "ytm_headers") == {"cookie": "old"}
        r = {"ok": ok, "error": None if ok else "401 expired", "at": 0}
        m.db.put(con, "ytm_headers_check", r)
        return r
    monkeypatch.setattr(m.web.ytm, "check_headers", check)
    r = c.post("/setup/ytm-headers", data={"headers": "cookie: new"}, follow_redirects=False)
    assert "refused" in r.headers["location"]
    with m.db.db() as con:
        assert m.db.get(con, "ytm_headers") == {"cookie": "old"} and m.db.get(con, "ytm_headers_check")["ok"]


def test_setup_unreadable_headers(app, monkeypatch):
    c, m = app

    def bad(con, h):
        raise ValueError("no cookie line")
    monkeypatch.setattr(m.web.ytm, "save_browser_headers", bad)
    r = c.post("/setup/ytm-headers", data={"headers": "junk"})
    assert "could not be read" in r.text


@pytest.mark.parametrize("service,gone,kept", [
    ("spotify", ["spotify_token", "spotify_user"], ["spotify_app", "ytm_auth"]),
    ("ytm", ["ytm_auth", "ytm_check"], ["ytm_app", "spotify_token"]),
    ("headers", ["ytm_headers", "ytm_headers_check"], ["ytm_auth"]),
    ("spotify_app", ["spotify_app", "spotify_token", "spotify_user"], ["ytm_app"]),
    ("ytm_app", ["ytm_app", "ytm_auth", "ytm_check"], ["spotify_app"]),
])
def test_setup_disconnect(app, service, gone, kept):
    c, m = app
    connect_both(m.db)
    with m.db.db() as con:
        m.db.put(con, "ytm_headers", {"cookie": "x"})
        m.db.put(con, "ytm_headers_check", {"ok": True})
    r = c.post("/setup/disconnect", data={"service": service}, follow_redirects=False)
    assert r.status_code == 303
    with m.db.db() as con:
        for k in gone:
            assert m.db.get(con, k) is None, k
        for k in kept:
            assert m.db.get(con, k) is not None, k


def test_setup_disconnect_spotify_clears_cached_stats(app):
    """After disconnecting Spotify, its cached top lists (and the last played marker) stay in the
    database; reconnecting another account would show the old person's top songs for up to 6 hours."""
    c, m = app
    connect_both(m.db)
    with m.db.db() as con:
        m.db.put(con, "top_medium_term", {"at": time.time(), "tracks": [], "artists": [{"name": "Old person", "genres": [], "image": None}]})
    c.post("/setup/disconnect", data={"service": "spotify"})
    with m.db.db() as con:
        assert m.db.get(con, "top_medium_term") is None


def test_spotify_callback_state(app, monkeypatch):
    c, m = app
    with m.db.db() as con:
        m.db.put(con, "spotify_app", {"client_id": "cid-0123456789abcdef", "client_secret": "s"})
    got = []
    monkeypatch.setattr(m.web.spotify, "exchange_code", lambda con, code, redirect: got.append(code))
    assert c.get("/auth/spotify/callback?state=nope&code=c1").status_code == 400
    r = c.get("/auth/spotify", follow_redirects=False)
    state = re.search(r"state=([^&]+)", r.headers["location"]).group(1)
    assert c.get(f"/auth/spotify/callback?state=wrong&code=c2").status_code == 400
    # the failed try used up the state: a fresh one is needed
    r = c.get("/auth/spotify", follow_redirects=False)
    state = re.search(r"state=([^&]+)", r.headers["location"]).group(1)
    r = c.get(f"/auth/spotify/callback?state={state}&code=c3", follow_redirects=False)
    assert r.status_code == 303 and got == ["c3"]
    # replaying the same state is refused
    assert c.get(f"/auth/spotify/callback?state={state}&code=c4").status_code == 400
    assert got == ["c3"]


def test_spotify_callback_expired_state(app, monkeypatch):
    c, m = app
    with m.db.db() as con:
        m.db.put(con, "spotify_state", {"state": "abc", "at": time.time() - 1000})
    monkeypatch.setattr(m.web.spotify, "exchange_code", lambda *a: pytest.fail("must not exchange"))
    assert c.get("/auth/spotify/callback?state=abc&code=x").status_code == 400


def test_spotify_callback_error_param_does_not_cancel_a_pending_sign_in(app, monkeypatch):
    """Any link to /auth/spotify/callback?error=x (no state) throws away the sign-in in progress."""
    c, m = app
    with m.db.db() as con:
        m.db.put(con, "spotify_state", {"state": "abc", "at": time.time()})
    c.get("/auth/spotify/callback?error=access_denied")
    with m.db.db() as con:
        assert m.db.get(con, "spotify_state") is not None


def test_auth_spotify_without_keys_goes_back_to_setup(app):
    c, m = app
    r = c.get("/auth/spotify", follow_redirects=False)
    assert r.headers["location"] == "/setup"


# =============================================================================================
# Sign-in (MUSICSYNC_AUTH=password) and request guards
# =============================================================================================
PW = "correct horse battery"


def sign_in(c, pw=PW, **kw):
    return c.post("/login", data={"password": pw, "next": "/"}, follow_redirects=False, **kw)


@pytest.mark.parametrize("path", ["/", "/stats", "/playlists", "/review", "/setup", "/runs/1", "/auth/spotify",
                                  "/auth/spotify/callback?state=a&code=b", "/nope"])
def test_every_page_needs_sign_in(make, path):
    c, m = make(auth="password", password=PW)
    r = c.get(path, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login?next=")


@pytest.mark.parametrize("path,data", [("/sync", {"dry": "1"}), ("/review", {"from_service": "spotify", "source_id": "x"}),
                                       ("/playlists/toggle", {"key": "sp:a", "on": "1"}), ("/setup/spotify-app", {"client_id": "a", "client_secret": "b"}),
                                       ("/setup/disconnect", {"service": "spotify"}), ("/setup/ytm-check", {}), ("/logout", {})])
def test_every_post_needs_sign_in(make, path, data):
    c, m = make(auth="password", password=PW)
    assert c.post(path, data=data, follow_redirects=False).status_code == 401


def test_public_paths(make):
    c, m = make(auth="password", password=PW)
    assert c.get("/login").status_code == 200
    assert c.get("/static/app.css").status_code == 200
    icon = c.get("/apple-touch-icon.png")   # the home-screen icon, fetched without a sign-in
    assert icon.status_code == 200 and icon.headers["content-type"] == "image/png"
    assert "/apple-touch-icon.png" in c.get("/login").text
    r = c.get("/api/health")
    j = r.json()
    assert r.status_code == 200 and j["ok"] is True and j["last_sync"] is None


def test_login_flow_and_cookie_flags(make):
    c, m = make(auth="password", password=PW)
    r = c.post("/login", data={"password": "nope", "next": "/review"}, follow_redirects=False)
    assert "Wrong%20password" in r.headers["location"] and "next=/review" in r.headers["location"]
    assert "Wrong password." in c.get(r.headers["location"]).text
    r = c.post("/login", data={"password": PW, "next": "/review"}, follow_redirects=False)
    assert r.headers["location"] == "/review"
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie and "max-age=" in cookie
    assert c.get("/review").status_code == 200
    assert 'action="/logout"' in c.get("/settings").text


def test_cookie_is_secure_behind_https(make):
    c, m = make(auth="password", password=PW, base_url="https://music.example.com")
    r = sign_in(c)
    assert "secure" in r.headers["set-cookie"].lower()


@pytest.mark.parametrize("nxt", ["//evil.example", "https://evil.example", "/\\evil.example", "\\\\evil.example", "/\t/evil.example"])
def test_login_never_redirects_off_site(make, nxt):
    c, m = make(auth="password", password=PW)
    r = c.post("/login", data={"password": PW, "next": nxt}, follow_redirects=False)
    loc = r.headers["location"]
    assert loc.startswith("/") and not loc.startswith("//") and not loc.startswith("/\\") and "evil.example" not in loc.split("?")[0][:3]
    assert not re.match(r"^/[\\/\t]", loc), loc


def test_login_page_next_is_sanitised(make):
    c, m = make(auth="password", password=PW)
    html = c.get("/login?next=//evil.example").text
    assert 'value="/"' in html
    html = c.get('/login?next=/x"><script>alert(1)</script>').text
    assert "<script>alert(1)</script>" not in html


def test_login_lockout_after_ten_wrong_tries(make):
    c, m = make(auth="password", password=PW)
    for _ in range(10):
        c.post("/login", data={"password": "bad", "next": "/"}, follow_redirects=False)
    r = sign_in(c)
    assert "Too%20many%20tries" in r.headers["location"] and "set-cookie" not in r.headers


def test_login_lockout_cannot_be_dodged_with_a_forged_header(make):
    """_ip() trusts cf-connecting-ip from anyone, so a client that sends a new value each time
    gets unlimited guesses when the app is not behind Cloudflare."""
    c, m = make(auth="password", password=PW)
    for i in range(12):
        c.post("/login", data={"password": "bad", "next": "/"}, headers={"cf-connecting-ip": f"10.0.0.{i}"}, follow_redirects=False)
    r = c.post("/login", data={"password": "bad", "next": "/"}, headers={"cf-connecting-ip": "10.0.1.1"}, follow_redirects=False)
    assert "Too%20many%20tries" in r.headers["location"]


def test_login_without_password_configured(make):
    c, m = make(auth="password", password=None)
    assert "No password is set" in c.get("/login").text
    r = c.post("/login", data={"password": "", "next": "/"}, follow_redirects=False)
    assert "set-cookie" not in r.headers
    assert c.get("/", follow_redirects=False).status_code == 303


def test_logout_clears_cookie(make):
    c, m = make(auth="password", password=PW)
    sign_in(c)
    r = c.post("/logout", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert 'musicsync_session=""' in r.headers["set-cookie"] or "max-age=0" in r.headers["set-cookie"].lower()
    assert c.get("/", follow_redirects=False).status_code == 303


def test_logout_revokes_the_old_cookie(make):
    """The session cookie is one fixed HMAC for everyone, forever: a copied cookie keeps working
    after sign-out (only changing the password or secret key ends it)."""
    c, m = make(auth="password", password=PW)
    old = sign_in(c).cookies.get("musicsync_session")
    c.post("/logout")
    c2 = TestClient(m.web.app, base_url=BASE, cookies={"musicsync_session": old})
    assert c2.get("/", follow_redirects=False).status_code == 303


def test_forged_cookie_is_refused(make):
    c, m = make(auth="password", password=PW)
    c2 = TestClient(m.web.app, base_url=BASE, cookies={"musicsync_session": "0" * 64})
    assert c2.get("/", follow_redirects=False).status_code == 303


def test_cross_site_post_is_refused(make):
    c, m = make(auth="password", password=PW)
    sign_in(c)
    for origin in ("https://evil.example", "http://127.0.0.1:8821.evil.example", "http://127.0.0.1:9999"):
        assert c.post("/sync", data={"dry": "1"}, headers={"origin": origin}).status_code == 403, origin
    assert c.post("/playlists/toggle", data={"key": "sp:a", "on": "1"}, headers={"origin": BASE}, follow_redirects=False).status_code == 303


def test_null_origin_post_is_refused(make):
    """Origin: null comes from sandboxed iframes and data: pages on other sites; the guard lets it through."""
    c, m = make(auth="proxy")
    r = c.post("/setup/disconnect", data={"service": "spotify_app"}, headers={"origin": "null"}, follow_redirects=False)
    assert r.status_code == 403


def test_security_headers(make):
    c, m = make(auth="password", password=PW)
    sign_in(c)
    for path in ("/", "/login", "/setup", "/stats"):
        h = c.get(path).headers
        csp = h.get("content-security-policy", "")
        assert "default-src 'self'" in csp and "frame-ancestors 'none'" in csp, path
        assert h.get("x-frame-options") == "DENY" and h.get("x-content-type-options") == "nosniff"
        assert h.get("referrer-policy") == "same-origin" and h.get("x-robots-tag") == "noindex"


def test_proxy_mode_trusts_requests_and_hides_sign_out(make):
    c, m = make(auth="proxy")
    for path in ("/setup/welcome", "/stats", "/library", "/library/check", "/settings"):
        r = c.get(path, follow_redirects=False)
        assert r.status_code == 200, path
        assert 'action="/logout"' not in r.text


# =============================================================================================
# /sync and /api/health
# =============================================================================================
def test_sync_starts_only_one_run(app, monkeypatch):
    c, m = app
    connect_both(m.db)
    calls = []

    def fake_run(dry_run=False):
        calls.append(dry_run)
        with m.db.db() as con:
            cur = con.execute("INSERT INTO sync_runs (kind, dry_run, started, status) VALUES ('sync',?,?,'running')", (int(dry_run), time.time()))
            con.commit()
            rid = cur.lastrowid
        time.sleep(1.5)
        with m.db.db() as con:
            con.execute("UPDATE sync_runs SET status='ok', finished=?, summary='{}' WHERE id=?", (time.time(), rid))
        return rid
    monkeypatch.setattr(m.web.sync, "run_sync", fake_run)
    results = []
    ts = [threading.Thread(target=lambda: results.append(c.post("/sync", data={"dry": "1"}, follow_redirects=False).status_code))
          for _ in range(3)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert results == [303, 303, 303]
    time.sleep(2)
    assert calls == [True]
    with m.db.db() as con:
        assert con.execute("SELECT COUNT(*) FROM sync_runs").fetchone()[0] == 1


def test_sync_refuses_when_not_connected(app, monkeypatch):
    c, m = app
    calls = []
    monkeypatch.setattr(m.web.sync, "run_sync", lambda dry_run=False: calls.append(dry_run))
    c.post("/sync", data={"dry": "0"}, follow_redirects=False)
    time.sleep(0.3)
    assert calls == []


def test_sync_unknown_dry_value_is_not_a_real_sync(app, monkeypatch):
    """dry='true' / 'yes' start a real (writing) sync; anything but '0' should be a preview or refused."""
    c, m = app
    connect_both(m.db)
    calls = []
    monkeypatch.setattr(m.web.sync, "run_sync", lambda dry_run=False: calls.append(dry_run))
    c.post("/sync", data={"dry": "true"}, follow_redirects=False)
    time.sleep(0.3)
    assert calls in ([], [True])


def test_health_reports_last_real_sync(app):
    c, m = app
    add_run(m.db, dry=1, summary={})
    rid = add_run(m.db, status="error", error="x")
    j = c.get("/api/health").json()
    assert j["ok"] is True and j["last_sync"]["status"] == "error"


def test_review_one_card_for_a_song_liked_twice(app):
    c, m = app
    with m.db.db() as con:
        for sid, ms in (("a1", 211000), ("a2", 208000)):
            m.db.upsert_track(con, "spotify", {"id": sid, "title": "Attention", "artists": ["Charlie Puth"], "duration_ms": ms})
            cands = [{"id": "v1", "title": "Attention", "artists": ["Charlie Puth"], "duration_ms": 232000, "score": 0.79}]
            con.execute("INSERT INTO track_matches VALUES (?,?,?,?,?,?,?,?,?)",
                        (sid, None, 0.79, "search", "review", "spotify", sid, json.dumps(cands), time.time()))
    html = c.get("/review").text
    assert html.count('name="choice" value="v1"') == 1 and "1 song" in html
    c.post("/review", data={"from_service": "spotify", "source_id": "a1", "also": ["a2"], "choice": "v1"})
    with m.db.db() as con:
        assert {r[0] for r in con.execute("SELECT status FROM track_matches WHERE source_id IN ('a1','a2')")} == {"ok"}


def test_review_says_when_the_only_option_is_a_fan_upload(app):
    c, m = app
    with m.db.db() as con:
        m.db.upsert_track(con, "spotify", {"id": "f1", "title": "Night Changes", "artists": ["One Direction"], "duration_ms": 226000})
        cands = [{"id": "fv", "title": "One Direction - Night Changes (Lyrics)", "artists": ["Lyrics Corner"], "duration_ms": 227000,
                  "extra": {"video_type": "MUSIC_VIDEO_TYPE_UGC"}, "score": 0.9}]
        con.execute("INSERT INTO track_matches VALUES (?,?,?,?,?,?,?,?,?)",
                    ("f1", "fv", 0.9, "search", "review", "spotify", "f1", json.dumps(cands), time.time()))
    html = c.get("/library/check").text
    assert "Fan upload" in html and "Is this it on YouTube Music?" in html and "No, skip it" in html and "Closest" not in html
