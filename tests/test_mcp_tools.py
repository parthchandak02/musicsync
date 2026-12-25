"""The connector's tools against a throwaway database, with Spotify and YouTube Music faked."""
import fcntl
import importlib
import json
import time

import pytest

from test_sync import FakeSp, FakeYt, T


class Sp:
    """What the tools call on spotify.Spotify."""
    calls: list = []
    searches = 0
    catalog = {"s1": T("s1", "Yellow", "Coldplay"), "s2": T("s2", "Clocks", "Coldplay")}

    def __init__(self, con):
        self.con = con

    def save_tracks(self, ids): Sp.calls.append(("save", list(ids)))
    def unsave_tracks(self, ids): Sp.calls.append(("unsave", list(ids)))
    def add_to_playlist(self, pid, ids): Sp.calls.append(("add", pid, list(ids)))
    def remove_from_playlist(self, pid, ids): Sp.calls.append(("remove", pid, list(ids)))
    def create_playlist(self, name, desc=""): Sp.calls.append(("create", name)); return {"id": "spNEW"}
    def track(self, tid): return Sp.catalog[tid]
    def search_tracks(self, q, limit=10):
        Sp.searches += 1
        return [t for t in Sp.catalog.values() if t["title"].lower() in q.lower()]
    def request(self, method, path, **kw): Sp.calls.append((method, path, kw)); return None
    def get(self, path, **kw): return {"is_playing": True, "item": {"id": "s1", "name": "Yellow", "artists": [{"name": "Coldplay"}]},
                                       "device": {"name": "Phone"}}


class Yt:
    calls: list = []
    fail_unlike = False
    free_writes = True

    def __init__(self, con, allow_search=True):
        self.con = con
    def close(self): pass
    def like(self, v): Yt.calls.append(("like", v))
    def unlike(self, v):
        from musicsync.ytm import YTMError
        if Yt.fail_unlike:
            raise YTMError("YouTube refused")
        Yt.calls.append(("unlike", v)); return "mac"
    def add_many(self, pid, vids): Yt.calls.append(("add", pid, list(vids))); return True
    def add_one(self, pid, v): Yt.calls.append(("add1", pid, v))
    def remove_from_playlist(self, pid, vids): Yt.calls.append(("remove", pid, list(vids))); return len(vids)
    def create_playlist(self, name, desc=""): Yt.calls.append(("create", name)); return "PLnew"
    def search_songs(self, q, limit=10): return [T("v9", "Yellow", "Coldplay")]
    def _details(self, ids): return [T(i, "Yellow", "Coldplay") for i in ids]
    def local_candidates(self, src): return []


@pytest.fixture
def m(tmp_path, monkeypatch):
    monkeypatch.setenv("MUSICSYNC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MUSICSYNC_SCHEDULER", "0")
    monkeypatch.delenv("MUSICSYNC_RELAY_URL", raising=False)
    from musicsync import config, db, fresh, jobs, matching, mcp_server, oauth, relay, spotify, sync, web, ytm
    for mod in (db, config, matching, spotify, ytm, relay, sync, jobs, fresh, oauth, mcp_server, web):
        importlib.reload(mod)
    monkeypatch.setattr(mcp_server, "Spotify", Sp)
    # no live looks unless a test fakes one
    monkeypatch.setattr(fresh, "liked", lambda con, service: None)
    monkeypatch.setattr(fresh, "playlists", lambda con, service: None)
    monkeypatch.setattr(sync, "poll_plays", lambda: None)
    monkeypatch.setattr(mcp_server, "_yt", lambda con, search=True: Yt(con))
    Sp.calls, Sp.searches, Yt.calls, Yt.fail_unlike = [], 0, [], False
    with db.db() as con:
        db.put(con, "spotify_token", {"access_token": "x", "refresh_token": "y", "expires_at": time.time() + 999,
                                      "scope": "user-library-read"})
        db.put(con, "spotify_user", {"id": "me", "name": "Me"})
        db.put(con, "ytm_auth", {"kind": "oauth", "token": {}})
        db.upsert_track(con, "spotify", T("s1", "Yellow", "Coldplay"))
        db.upsert_track(con, "ytm", T("v1", "Yellow", "Coldplay", 201000))
        matching.save(con, "spotify", "s1", {"id": "v1"}, 0.95, "ok", [])
        for svc, tid in (("spotify", "s1"), ("ytm", "v1")):
            con.execute("INSERT INTO likes (service, track_id, first_seen) VALUES (?,?,?)", (svc, tid, time.time()))
        con.execute("INSERT INTO playlist_links (spotify_id, ytm_id, name, created) VALUES ('spP','PLp','Road Trip',?)", (time.time(),))
        for svc, pid in (("spotify", "spP"), ("ytm", "PLp")):
            con.execute("INSERT INTO playlists (service, service_id, name, owned, track_count, last_seen) VALUES (?,?,?,1,1,?)",
                        (svc, pid, "Road Trip", time.time()))
    return mcp_server


def test_search_uses_the_library_first(m):
    r = m.search_music("yellow coldplay")
    assert r["ok"] and {x["id"] for x in r["library"]} == {"s1", "v1"}
    assert Sp.searches == 0 and "spotify" not in r      # found here: no live search spent
    assert "youtube_units_left_today" in r["quota"]
    r = m.search_music("clocks")
    assert Sp.searches == 1 and r["spotify"][0]["id"] == "s2"


def test_like_everywhere_likes_both_and_logs(m):
    from musicsync import db
    with db.db() as con:
        con.execute("DELETE FROM likes")
    r = m.like_everywhere("spotify", "s1")
    assert r["ok"] and {d["service"] for d in r["done"]} == {"spotify", "ytm"}
    assert ("save", ["s1"]) in Sp.calls and ("like", "v1") in Yt.calls
    with db.db() as con:
        assert con.execute("SELECT COUNT(*) FROM likes WHERE removed_at IS NULL").fetchone()[0] == 2
        run = con.execute("SELECT * FROM sync_runs WHERE kind='mcp'").fetchone()
        assert run and con.execute("SELECT COUNT(*) FROM sync_actions WHERE run_id=?", (run["id"],)).fetchone()[0] == 2


def test_unlike_sticks_through_the_next_sync(m):
    """YouTube refuses the unlike: Spotify's is gone, and the daily sync must not like it on Spotify again."""
    from musicsync import db, sync
    Yt.fail_unlike = True
    r = m.unlike_everywhere("spotify", "s1")
    assert r["ok"] and r["done"][0]["service"] == "spotify" and r["failed"][0]["service"] == "ytm"
    sp = FakeSp([], {}, [T("s1", "Yellow", "Coldplay")])
    yt = FakeYt([T("v1", "Yellow", "Coldplay", 201000)], {}, [])
    with db.db() as con:
        run = sync.Run(con, False)
        sync.sync_likes(run, sp, yt)
    assert sp.saved == []


def test_unlike_both_marks_removed_and_cleans_saved_library(m):
    from musicsync import db
    with db.db() as con:
        db.put(con, "ytm_library", {"at": 1, "lists": [], "items": {"LM": ["v1", "v2"]}})
    r = m.unlike_everywhere("ytm", "v1")
    assert r["ok"] and ("unsave", ["s1"]) in Sp.calls and ("unlike", "v1") in Yt.calls
    with db.db() as con:
        assert con.execute("SELECT COUNT(*) FROM likes WHERE removed_at IS NULL").fetchone()[0] == 0
        assert db.get(con, "ytm_library")["items"]["LM"] == ["v2"]


def test_remove_from_paired_playlist_is_never_added_back(m):
    from musicsync import db, sync
    r = m.remove_from_paired_playlist("road trip", "spotify", "s1")
    assert r["ok"] and ("remove", "spP", ["s1"]) in Sp.calls and ("remove", "PLp", ["v1"]) in Yt.calls
    with db.db() as con:
        assert "v1" in sync._ever_in(con, "ytm", "PLp") and "s1" in sync._ever_in(con, "spotify", "spP")
    r = m.add_to_paired_playlist("Road Trip", "spotify", "s1")    # put back by hand: allowed again
    assert r["ok"]
    with db.db() as con:
        assert "v1" not in sync._ever_in(con, "ytm", "PLp")


def test_unknown_playlist_is_refused(m):
    r = m.add_to_paired_playlist("Nope", "spotify", "s1")
    assert not r["ok"] and "list_playlist_pairs" in r["error"]


def test_writes_wait_for_a_running_sync(m):
    from musicsync import jobs
    jobs.LOCK.parent.mkdir(parents=True, exist_ok=True)
    with open(jobs.LOCK, "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        r = m.spotify_like(["s2"])
    assert not r["ok"] and "sync is running" in r["error"] and Sp.calls == []


def test_playback_needs_the_new_scopes(m):
    from musicsync import db, spotify
    r = m.spotify_pause()
    assert not r["ok"] and "Sign in to Spotify again" in r["error"]
    with db.db() as con:
        tok = db.get(con, "spotify_token")
        tok["scope"] = " ".join(spotify.PLAYBACK_SCOPES | {"user-library-read"})
        db.put(con, "spotify_token", tok)
    assert m.spotify_pause()["ok"] and ("PUT", "/me/player/pause", {}) in Sp.calls
    assert m.spotify_now_playing()["song"]["title"] == "Yellow"
    m.spotify_queue("s2")
    assert ("POST", "/me/player/queue", {"params": {"uri": "spotify:track:s2"}}) in Sp.calls


def test_create_paired_playlist(m):
    from musicsync import db
    assert not m.create_paired_playlist("road trip")["ok"]          # that name exists
    r = m.create_paired_playlist("Gym")
    assert r["ok"] and r["spotify_id"] == "spNEW" and r["ytm_id"] == "PLnew"
    with db.db() as con:
        assert con.execute("SELECT name FROM playlist_links WHERE spotify_id='spNEW' AND ytm_id='PLnew'").fetchone()


def test_review_resolution(m):
    from musicsync import db, matching
    with db.db() as con:
        db.upsert_track(con, "ytm", T("v5", "Fix You", "Coldplay"))
        cand = T("s5", "Fix You", "Coldplay", 203000)
        db.upsert_track(con, "spotify", cand)
        matching.save(con, "ytm", "v5", cand, 0.7, "review", [(cand, 0.7)])
    lst = m.list_review()
    assert lst["total"] == 1 and lst["items"][0]["candidates"][0]["id"] == "s5"
    assert not m.resolve_review("ytm", "v5", "sXX")["ok"]
    assert m.resolve_review("ytm", "v5", "s5")["ok"]
    with db.db() as con:
        assert matching.cached(con, "ytm", "v5")["status"] == "ok"


def test_status_tools_on_a_fresh_install(m):
    s = m.sync_status()
    assert s["ok"] and s["running"] is None and s["connected"] == {"spotify": True, "ytm": True}
    lib = m.library_summary()
    assert lib["liked_songs"] == {"spotify": 1, "ytm": 1} and lib["paired_playlists"] == 1
    assert m.recent_plays()["plays"] == []
    assert m.like_history(days=7)["ok"]
    assert m.top(kind="artists", range="week", service="both")["items"] == []
    pairs = m.list_playlist_pairs()["playlists"]
    assert pairs[0]["name"] == "Road Trip"
    assert m.toggle_playlist_pair(pairs[0]["key"], False)["ok"]
    assert m.ytm_open_link(video_id="v1")["song"] == "https://music.youtube.com/watch?v=v1"


def test_run_sync_refused_before_the_first_real_sync(m):
    r = m.run_sync()
    assert not r["ok"] and "first real sync" in r["error"]


# --- fresh answers (Dec 25) ----------------------------------------------------------------------
def _page(items, total=None):
    from musicsync import fresh
    p = fresh._Page(items)
    p.total = total
    return p


def test_liked_merges_the_live_page_and_says_when(m, monkeypatch):
    from musicsync import db, fresh
    now = time.time()
    with db.db() as con:   # s1 liked yesterday, s0 a week ago (both known from the last sync)
        db.upsert_track(con, "spotify", T("s0", "Old", "Someone"))
        con.execute("UPDATE likes SET liked_at=? WHERE track_id='s1'", (now - 86400,))
        con.execute("INSERT INTO likes (service, track_id, first_seen, liked_at) VALUES ('spotify','s0',?,?)", (now, now - 7 * 86400))
    # live: s2 liked an hour ago (new), s1 unliked since the sync, s0 still there
    live = _page([(T("s2", "Clocks", "Coldplay"), now - 3600), (T("s0", "Old", "Someone"), now - 7 * 86400)], total=2)
    monkeypatch.setattr(fresh, "liked", lambda con, service: (now, live) if service == "spotify" else None)
    r = m.spotify_liked()
    assert [x["id"] for x in r["songs"]] == ["s2", "s0"] and r["total"] == 2
    assert r["songs"][0]["new_since_sync"] and "new_since_sync" not in r["songs"][1]
    assert r["as_of"].startswith("checked live")
    h = m.like_history(days=3, service="spotify")
    assert h["liked"][0]["id"] == "s2" and h["liked"][0]["new_since_sync"]
    assert [x["id"] for x in h["unliked"]] == ["s1"]
    lib = m.library_summary()
    assert lib["liked_songs"]["spotify"] == 2 and lib["liked_as_of"]["spotify"].startswith("checked live")
    y = m.ytm_liked()   # no live look for YouTube Music: the last sync's copy, and why
    assert [x["id"] for x in y["songs"]] == ["v1"] and "not checked live" in y["as_of"]


def test_playlists_live_with_the_sync_copy_as_fallback(m, monkeypatch):
    from musicsync import fresh
    r = m.spotify_list_playlists()
    assert [p["name"] for p in r["playlists"]] == ["Road Trip"] and r["as_of"].startswith("the last sync")
    monkeypatch.setattr(fresh, "playlists", lambda con, service: (time.time(), [
        {"id": "spP", "name": "Road Trip", "songs": 3, "owned": True},
        {"id": "spN", "name": "Brand New", "songs": 1, "owned": True},
        {"id": "spF", "name": "Someone's", "songs": 9, "owned": False}]))
    r = m.spotify_list_playlists()
    assert [(p["name"], p.get("new_since_sync", False)) for p in r["playlists"]] == [
        ("Brand New", True), ("Road Trip", False), ("Someone's", True)]
    assert r["playlists"][1]["songs"] == 3 and r["as_of"].startswith("checked live")


def test_top_counts_both_services_as_one_song(m):
    from musicsync import db
    day = time.time() - 3600
    with db.db() as con:
        for i in range(3):
            con.execute("INSERT INTO plays (service, track_id, played_at, precision) VALUES ('spotify','s1',?,'exact')", (day - i,))
        for i in range(2):   # YouTube Music: once a day
            con.execute("INSERT INTO plays (service, track_id, played_at, precision) VALUES ('ytm','v1',?,'day')", (day - 86400 * i,))
        db.upsert_track(con, "ytm", T("v7", "Only Here", "Band"))
        con.execute("INSERT INTO plays (service, track_id, played_at, precision) VALUES ('ytm','v7',?,'day')", (day,))
    r = m.top(kind="tracks", range="week", service="both")
    assert [(x["id"], x["plays"], x["by_service"]) for x in r["items"]] == [
        ("s1", 5, {"spotify": 3, "ytm": 2}), ("v7", 1, {"ytm": 1})]
    a = m.top(kind="artists", range="week", service="both")
    assert a["items"][0] == {"name": "Coldplay", "plays": 5, "by_service": {"spotify": 3, "ytm": 2}}
    assert "as_of" in r and "once a day" in r["source"]
    yt_only = m.top(kind="tracks", range="week", service="ytm")
    assert yt_only["items"][0]["id"] == "s1" and yt_only["items"][0]["by_service"] == {"ytm": 2}


def test_plays_are_looked_up_at_most_every_5_minutes(m, monkeypatch):
    from musicsync import db, sync
    looks = []
    def poll():
        looks.append(1)
        with db.db() as con:
            con.execute("INSERT INTO sync_runs (kind, dry_run, started, status) VALUES ('plays',0,?,'ok')", (time.time(),))
    monkeypatch.setattr(sync, "poll_plays", poll)
    m.recent_plays(); m.recent_plays(); m.top(range="week", service="both")
    assert looks == [1]
    with db.db() as con:
        con.execute("UPDATE sync_runs SET started=started-600 WHERE kind='plays'")
    assert m.recent_plays()["as_of"].startswith("checked live") and looks == [1, 1]


def test_a_song_first_seen_lately_is_not_called_unliked(m, monkeypatch):
    """Dec 25: 278 Spotify likes the sync added (no liked date kept, only first seen) showed as unliked."""
    from musicsync import db, fresh
    now = time.time()
    with db.db() as con:   # s1: first seen now, no liked date
        db.upsert_track(con, "spotify", T("s0", "Old", "Someone"))
        con.execute("INSERT INTO likes (service, track_id, first_seen, liked_at) VALUES ('spotify','s0',?,?)", (now, now - 86400))
    live = _page([(T("s0", "Old", "Someone"), now - 86400)] * 50, total=3000)
    monkeypatch.setattr(fresh, "liked", lambda con, service: (now, live) if service == "spotify" else None)
    assert m.like_history(days=3, service="spotify")["unliked"] == []
    assert "s1" in [x["id"] for x in m.spotify_liked(limit=200)["songs"]]


def test_ytm_official_page_merges_by_date(m, monkeypatch):
    from musicsync import db, fresh
    now = time.time()
    with db.db() as con:   # v1 liked an hour ago through the Mac's route only
        con.execute("UPDATE likes SET liked_at=? WHERE service='ytm' AND track_id='v1'", (now - 3600,))
        db.upsert_track(con, "ytm", T("v2", "Older", "B"))
        con.execute("INSERT INTO likes (service, track_id, first_seen, liked_at) VALUES ('ytm','v2',?,?)", (now, now - 86400))
    live = _page([(T("v2", "Older", "B"), now - 86400)], total=1)
    monkeypatch.setattr(fresh, "liked", lambda con, service: (now, live) if service == "ytm" else None)
    r = m.ytm_liked()
    assert [x["id"] for x in r["songs"]] == ["v1", "v2"] and r["total"] == 2


def test_like_history_counts_everything_and_lists_the_newest(m):
    from musicsync import db
    now = time.time()
    with db.db() as con:
        for i in range(60):
            db.upsert_track(con, "ytm", T(f"y{i}", f"Song {i}", "B"))
            con.execute("INSERT INTO likes (service, track_id, first_seen, by_sync) VALUES ('ytm',?,?,1)", (f"y{i}", now - i))
    h = m.like_history(days=2, service="ytm", limit=10)
    assert h["counts"]["liked"] == {"ytm_by_sync": 60, "ytm_by_you": 1} and len(h["liked"]) == 10
