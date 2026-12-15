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
    from musicsync import config, db, jobs, matching, mcp_server, oauth, relay, spotify, sync, web, ytm
    for mod in (db, config, matching, spotify, ytm, relay, sync, jobs, oauth, mcp_server, web):
        importlib.reload(mod)
    monkeypatch.setattr(mcp_server, "Spotify", Sp)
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
