"""Battle tests for the sync engine. Every test asserts the behaviour the README promises;
failing ones document bugs. All services are faked: nothing here talks to Spotify or Google,
and the database lives in pytest's tmp_path."""
import importlib
import json
import time
import unicodedata
from datetime import datetime, timezone

import httpx
import pytest


# --------------------------------------------------------------------------------------------
# fixtures and fakes
@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("MUSICSYNC_DATA_DIR", str(tmp_path))
    from musicsync import db, matching, sync
    importlib.reload(db); importlib.reload(matching); importlib.reload(sync)
    return db, matching, sync


def T(i, title, artist="Coldplay", ms=200000):
    artists = artist if isinstance(artist, list) else ([artist] if artist else [])
    return {"id": i, "title": title, "artists": artists, "album": None, "duration_ms": ms}


def _errs():
    from musicsync.ytm import QuotaOut, SearchSkipped, YTMError
    return QuotaOut, SearchSkipped, YTMError


class Sp:
    """Stateful fake Spotify: writes change what later reads return."""

    def __init__(self, liked=(), lists=None, catalog=(), forbid_writes=False):
        self.liked = list(liked)
        self.lists = lists or {}
        self.catalog = list(catalog)
        self.saved, self.added, self.created, self.searches = [], {}, [], []
        self.forbid_writes = forbid_writes

    def saved_tracks(self):
        for t in self.liked:
            yield t, None

    def playlists(self):
        return [{"id": k, "name": v["name"], "owner": {"id": "me"}} for k, v in self.lists.items()]

    def playlist_tracks(self, pid):
        return list(self.lists[pid]["items"])

    def search_tracks(self, q, limit=10):
        self.searches.append(q)
        return [t for t in self.catalog if t["title"].lower() in q.lower()]

    def _w(self):
        assert not self.forbid_writes, "Spotify write during a dry run"

    def save_tracks(self, ids):
        self._w()
        self.saved += list(ids)
        self.liked += [t for t in self.catalog if t["id"] in ids]

    def add_to_playlist(self, pid, ids):
        self._w()
        self.added.setdefault(pid, []).extend(ids)
        if pid in self.lists:
            self.lists[pid]["items"] += [t for i in ids for t in self.catalog if t["id"] == i]

    def create_playlist(self, name, desc=""):
        self._w()
        self.created.append(name)
        pid = f"sp-new{len(self.created)}"
        self.lists[pid] = {"name": name, "items": []}
        return {"id": pid}


class Yt:
    """Stateful fake YTM. budget = YouTube writes left today (None = unlimited)."""

    def __init__(self, liked=(), lists=None, catalog=(), budget=None, forbid_writes=False):
        self.liked_ = list(liked)
        self.lists = lists or {}
        self.catalog = list(catalog)
        self.budget = budget
        self.allow_search = True
        self.read_quota_out = False
        self.fresh_quota_out = False
        self.search_quota_out = False
        self.use_local = False
        self.forbid_writes = forbid_writes
        self.log = []
        self.n_created = 0
        self.stale_at = None

    # reads
    def _read(self):
        if self.read_quota_out:
            raise _errs()[0]("YouTube daily limit reached")

    def load_library(self, fresh=False):
        self.log.append(("load", fresh))
        if fresh and self.fresh_quota_out:
            raise _errs()[0]("YouTube daily limit reached")
        self._read()

    def close(self):
        pass

    def liked(self):
        self._read()
        return list(self.liked_)

    def playlists(self):
        self._read()
        return [{"playlistId": k, "title": v["name"]} for k, v in self.lists.items()]

    def playlist(self, pid):
        self._read()
        return {"owned": True}, list(self.lists[pid]["items"])

    def local_candidates(self, src):
        if not self.use_local:
            return []
        lib = self.liked_ + [t for p in self.lists.values() for t in p["items"]]
        return list({t["id"]: t for t in lib}.values())

    def search_songs(self, q, limit=10):
        QuotaOut, SearchSkipped, _ = _errs()
        if not self.allow_search:
            raise SearchSkipped("no YouTube searches in this pass")
        if self.search_quota_out:
            raise QuotaOut("YouTube daily limit reached")
        self.log.append(("search", q))
        return [t for t in self.catalog if t["title"].lower() in q.lower()]

    # writes
    def _spend(self):
        assert not self.forbid_writes, "YouTube write during a dry run"
        if self.budget is not None:
            if self.budget <= 0:
                raise _errs()[0]("limit")
            self.budget -= 1

    def like(self, vid):
        self._spend()
        self.log.append(("like", vid))
        self.liked_ = [t for t in self.catalog if t["id"] == vid] + self.liked_

    def add_one(self, pid, vid):
        if pid not in self.lists:
            self.log.append(("add_missing", pid, vid))
            raise _errs()[2]("YouTube API 404 playlistNotFound: not found")
        self._spend()
        self.log.append(("add", pid, vid))
        self.lists[pid]["items"] += [t for t in self.catalog if t["id"] == vid]

    def create_playlist(self, name, desc=""):
        self._spend()
        self.n_created += 1
        pid = f"yt-new{self.n_created}"
        self.lists[pid] = {"name": name, "items": []}
        self.log.append(("create", name))
        return pid

    def likes_done(self):
        return [e[1] for e in self.log if e[0] == "like"]

    def adds(self, pid=None):
        return [e[2] for e in self.log if e[0] == "add" and (pid is None or e[1] == pid)]


def me(db, con):
    db.put(con, "spotify_user", {"id": "me"})


def cache(con, from_service, src, dst, status="ok", updated=None):
    sp, yt = (src, dst) if from_service == "spotify" else (dst, src)
    con.execute("INSERT INTO track_matches (spotify_id, ytm_id, confidence, method, status, from_service, source_id, updated) "
                "VALUES (?,?,1,'search',?,?,?,?)", (sp, yt, status, from_service, src, time.time() if updated is None else updated))
    con.commit()


def link(con, sid, yid, name):
    con.execute("INSERT INTO playlist_links (spotify_id, ytm_id, name, created) VALUES (?,?,?,0)", (sid, yid, name))
    con.commit()


def one_pass(sync, con, sp, yt, dry=False):
    run = sync.Run(con, dry_run=dry)
    sync.sync_likes(run, sp, yt)
    sync.sync_playlists(run, sp, yt)
    return run


def install(monkeypatch, sync, sp, yt):
    monkeypatch.setattr(sync, "Spotify", lambda con: sp)

    def make(con, allow_search=True):
        yt.allow_search = allow_search
        return yt
    monkeypatch.setattr(sync, "YTM", make)


def summary(db, rid):
    with db.db() as con:
        r = con.execute("SELECT status, summary FROM sync_runs WHERE id=?", (rid,)).fetchone()
        return r["status"], json.loads(r["summary"] or "{}")


# --------------------------------------------------------------------------------------------
# Add-only guarantee
def test_youtube_playlist_removal_respected_across_three_runs(env):
    """README: 'If you take a song out on one side after it was synced, it is not added back.'"""
    db, _, sync = env
    s1, s3 = T("s1", "Yellow"), T("s3", "Clocks")
    v1, v3 = T("v1", "Yellow"), T("v3", "Clocks")
    sp = Sp(lists={"p1": {"name": "Road trip", "items": [s1, s3]}}, catalog=[s1, s3])
    yt = Yt(catalog=[v1, v3])
    with db.db() as con:
        me(db, con)
        one_pass(sync, con, sp, yt)
        assert yt.adds("yt-new1") == ["v1", "v3"]
        yt.lists["yt-new1"]["items"] = [v1]          # the user takes Clocks out of the YouTube copy
        for _ in range(3):
            yt.log.clear()
            one_pass(sync, con, sp, yt)
            assert yt.adds() == [], "a song removed on YouTube came back"


def test_spotify_playlist_removal_respected_across_three_runs(env):
    db, _, sync = env
    v1, v2 = T("v1", "Yellow"), T("v2", "Clocks")
    s1, s2 = T("s1", "Yellow"), T("s2", "Clocks")
    sp = Sp(catalog=[s1, s2])
    yt = Yt(lists={"y1": {"name": "Gym", "items": [v1, v2]}}, catalog=[v1, v2])
    with db.db() as con:
        me(db, con)
        one_pass(sync, con, sp, yt)
        assert sp.added["sp-new1"] == ["s1", "s2"]
        sp.lists["sp-new1"]["items"] = [s1]          # the user takes Clocks out of the Spotify copy
        for _ in range(3):
            sp.added.clear()
            one_pass(sync, con, sp, yt)
            assert sp.added == {}, "a song removed on Spotify came back"


def test_like_removal_respected_across_many_runs(env):
    db, _, sync = env
    s1, v1 = T("s1", "Yellow"), T("v1", "Yellow")
    s2, v2 = T("s2", "Clocks"), T("v2", "Clocks")
    sp = Sp(liked=[s1], catalog=[s1, s2])
    yt = Yt(liked=[v2], catalog=[v1, v2])
    with db.db() as con:
        me(db, con)
        one_pass(sync, con, sp, yt)
        assert yt.likes_done() == ["v1"] and sp.saved == ["s2"]
        yt.liked_ = [t for t in yt.liked_ if t["id"] != "v1"]   # un-liked on YouTube
        sp.liked = [t for t in sp.liked if t["id"] != "s2"]     # un-liked on Spotify
        for _ in range(4):
            yt.log.clear(); sp.saved.clear()
            one_pass(sync, con, sp, yt)
            assert yt.likes_done() == [] and sp.saved == []
        # and nothing is ever un-liked on the other side
        assert {t["id"] for t in sp.liked} == {"s1"} and {t["id"] for t in yt.liked_} == {"v2"}


def test_relike_after_removal_is_not_pushed_again_but_does_not_crash(env):
    db, _, sync = env
    s1, v1 = T("s1", "Yellow"), T("v1", "Yellow")
    sp = Sp(liked=[s1], catalog=[s1])
    yt = Yt(catalog=[v1])
    with db.db() as con:
        me(db, con)
        one_pass(sync, con, sp, yt)
        yt.liked_ = []
        one_pass(sync, con, sp, yt)
        yt.liked_ = [v1]                                  # the user likes it again by hand
        one_pass(sync, con, sp, yt)
        r = con.execute("SELECT removed_at FROM likes WHERE service='ytm' AND track_id='v1'").fetchone()
        assert r["removed_at"] is None


# --------------------------------------------------------------------------------------------
# Duplicates (wasted YouTube quota / double adds)
def test_two_spotify_likes_matching_one_video_like_it_once(env):
    db, _, sync = env
    sa, sb, v1 = T("sA", "Yellow"), T("sB", "Yellow"), T("v1", "Yellow")   # single + album version
    sp = Sp(liked=[sa, sb], catalog=[sa, sb])
    yt = Yt(catalog=[v1])
    with db.db() as con:
        me(db, con)
        cache(con, "spotify", "sA", "v1"); cache(con, "spotify", "sB", "v1")
        run = one_pass(sync, con, sp, yt)
        assert yt.likes_done() == ["v1"], "the same video was liked twice (100 units spent for one like)"
        assert run.counts.get("liked_on_ytm") == 1


def test_two_youtube_likes_matching_one_spotify_track_save_it_once(env):
    db, _, sync = env
    va, vb, s1 = T("vA", "Yellow"), T("vB", "Yellow (Official Video)"), T("s1", "Yellow")
    sp = Sp(catalog=[s1])
    yt = Yt(liked=[va, vb], catalog=[va, vb])
    with db.db() as con:
        me(db, con)
        cache(con, "ytm", "vA", "s1"); cache(con, "ytm", "vB", "s1")
        run = one_pass(sync, con, sp, yt)
        assert sp.saved == ["s1"] and run.counts.get("liked_on_spotify") == 1


def test_playlist_already_holding_another_version_gets_no_duplicate(env):
    """The YouTube copy holds the music video, which the sync knows is s1; it must not add the audio too."""
    db, _, sync = env
    s1, v1, v1mv = T("s1", "Yellow"), T("v1", "Yellow"), T("v1mv", "Yellow (Official Video)")
    sp = Sp(lists={"p1": {"name": "Mix", "items": [s1]}}, catalog=[s1])
    yt = Yt(lists={"y1": {"name": "Mix", "items": [v1mv]}}, catalog=[v1, v1mv])
    with db.db() as con:
        me(db, con)
        link(con, "p1", "y1", "Mix")
        cache(con, "spotify", "s1", "v1"); cache(con, "ytm", "v1mv", "s1")
        one_pass(sync, con, sp, yt)
        assert yt.adds() == [] and sp.added == {}


def test_duplicate_song_in_one_playlist_added_once(env):
    db, _, sync = env
    s1, v1 = T("s1", "Yellow"), T("v1", "Yellow")
    sp = Sp(lists={"p1": {"name": "Mix", "items": [s1, s1]}}, catalog=[s1])
    yt = Yt(lists={"y1": {"name": "Mix", "items": []}}, catalog=[v1])
    with db.db() as con:
        me(db, con)
        link(con, "p1", "y1", "Mix")
        cache(con, "spotify", "s1", "v1")
        one_pass(sync, con, sp, yt)
        assert yt.adds("y1") == ["v1"]


# --------------------------------------------------------------------------------------------
# YouTube quota bookkeeping
class _FixedDT(datetime):
    at = datetime(2026, 12, 13, 7, 59, tzinfo=timezone.utc)

    @classmethod
    def now(cls, tz=None):
        return cls.at.astimezone(tz) if tz else cls.at


def test_quota_day_rolls_over_at_los_angeles_midnight(env, monkeypatch):
    db, _, _ = env
    from musicsync import ytm
    monkeypatch.setattr(ytm, "datetime", _FixedDT)
    with db.db() as con:
        _FixedDT.at = datetime(2026, 12, 13, 0, 30, tzinfo=timezone.utc)   # 16:30 Dec 12 in LA (UTC already Dec 13)
        ytm._spend(con, 8000)
        _FixedDT.at = datetime(2026, 12, 13, 7, 59, tzinfo=timezone.utc)   # 23:59 Dec 12 in LA
        assert ytm.quota(con)["used"] == 8000 and ytm.quota_left(con) == 1000
        _FixedDT.at = datetime(2026, 12, 13, 8, 1, tzinfo=timezone.utc)    # 00:01 Dec 13 in LA
        assert ytm.quota(con) == {"day": "2026-12-13", "used": 0}
        ytm._spend(con, 50)
        assert ytm.quota(con)["used"] == 50


def test_quota_day_follows_daylight_saving(env, monkeypatch):
    db, _, _ = env
    from musicsync import ytm
    monkeypatch.setattr(ytm, "datetime", _FixedDT)
    _FixedDT.at = datetime(2026, 7, 1, 6, 59, tzinfo=timezone.utc)   # PDT: 23:59 Jun 30
    assert ytm._quota_day() == "2026-06-30"
    _FixedDT.at = datetime(2026, 7, 1, 7, 1, tzinfo=timezone.utc)
    assert ytm._quota_day() == "2026-07-01"


def _api(con, monkeypatch, responses, calls=None):
    """A DataAPI whose HTTP goes to a list of canned responses."""
    from musicsync import ytm
    tokens = []
    monkeypatch.setattr(ytm, "_token", lambda c, force=False: tokens.append(force) or "tok")
    monkeypatch.setattr(ytm.time, "sleep", lambda s: None)
    seq = list(responses)
    calls = calls if calls is not None else []

    def handler(req):
        calls.append(req)
        return seq.pop(0)
    api = ytm.DataAPI(con)
    api.http.close()
    api.http = httpx.Client(transport=httpx.MockTransport(handler))
    return api, tokens, calls


def _err(code, reason, msg="nope"):
    return httpx.Response(code, json={"error": {"code": code, "message": msg, "errors": [{"reason": reason}]}})


def test_data_api_stops_at_stop_at_without_calling(env, monkeypatch):
    db, _, _ = env
    from musicsync import ytm
    with db.db() as con:
        ytm._spend(con, ytm.STOP_AT - 49)
        api, _, calls = _api(con, monkeypatch, [httpx.Response(200, json={"ok": 1})])
        with pytest.raises(ytm.QuotaOut):
            api.call("POST", "videos/rate", ytm.WRITE)
        assert calls == [] and ytm.quota(con)["used"] == ytm.STOP_AT - 49
        assert api.call("GET", "playlists", ytm.LIST) == {"ok": 1}     # a 1-unit read still fits
        assert ytm.quota(con)["used"] == ytm.STOP_AT - 48


def test_data_api_quota_exceeded_marks_the_day_spent(env, monkeypatch):
    db, _, _ = env
    from musicsync import ytm
    with db.db() as con:
        api, _, _ = _api(con, monkeypatch, [_err(403, "quotaExceeded")])
        with pytest.raises(ytm.QuotaOut):
            api.call("GET", "playlists", ytm.LIST)
        assert ytm.quota(con)["used"] >= ytm.DAILY and ytm.quota_left(con) == 0


def test_data_api_other_403_is_an_error_not_quota(env, monkeypatch):
    db, _, _ = env
    from musicsync import ytm
    with db.db() as con:
        api, _, _ = _api(con, monkeypatch, [_err(403, "forbidden", "<b>Not</b> allowed")])
        with pytest.raises(ytm.YTMError) as e:
            api.call("POST", "playlistItems", ytm.WRITE)
        assert not isinstance(e.value, ytm.QuotaOut)
        assert "403 forbidden" in str(e.value) and "<b>" not in str(e.value)


def test_data_api_401_refreshes_token_once(env, monkeypatch):
    db, _, _ = env
    from musicsync import ytm
    with db.db() as con:
        api, tokens, calls = _api(con, monkeypatch, [httpx.Response(401), httpx.Response(200, json={"id": "x"})])
        assert api.call("GET", "channels", ytm.LIST) == {"id": "x"}
        assert tokens == [False, True] and len(calls) == 2


def test_data_api_401_twice_is_an_error(env, monkeypatch):
    db, _, _ = env
    from musicsync import ytm
    with db.db() as con:
        api, _, _ = _api(con, monkeypatch, [httpx.Response(401), _err(401, "authError")])
        with pytest.raises(ytm.YTMError):
            api.call("GET", "channels", ytm.LIST)


def test_data_api_retries_500(env, monkeypatch):
    db, _, _ = env
    from musicsync import ytm
    with db.db() as con:
        api, _, calls = _api(con, monkeypatch, [_err(500, "backendError"), _err(503, "backendError"), httpx.Response(200, json={})])
        assert api.call("GET", "playlists", ytm.LIST) == {}
        assert len(calls) == 3
        api, _, calls = _api(con, monkeypatch, [_err(500, "backendError")] * 3)
        with pytest.raises(ytm.YTMError):
            api.call("GET", "playlists", ytm.LIST)
        assert len(calls) == 3


def test_data_api_404_is_an_error_not_quota(env, monkeypatch):
    db, _, _ = env
    from musicsync import ytm
    with db.db() as con:
        api, _, _ = _api(con, monkeypatch, [_err(404, "playlistNotFound")])
        with pytest.raises(ytm.YTMError) as e:
            api.call("POST", "playlistItems", ytm.WRITE)
        assert not isinstance(e.value, ytm.QuotaOut) and "404" in str(e.value)


def test_data_api_non_json_error_body(env, monkeypatch):
    db, _, _ = env
    from musicsync import ytm
    with db.db() as con:
        api, _, _ = _api(con, monkeypatch, [httpx.Response(502, text="<html>Bad gateway</html>")])
        with pytest.raises(ytm.YTMError):
            api.call("GET", "playlists", ytm.LIST)


def test_youtube_limit_during_playlist_creation_carries_over(env):
    db, _, sync = env
    s1, v1 = T("s1", "Yellow"), T("v1", "Yellow")
    sp = Sp(lists={"p1": {"name": "Road trip", "items": [s1]}}, catalog=[s1])
    yt = Yt(catalog=[v1], budget=0)
    with db.db() as con:
        me(db, con)
        cache(con, "spotify", "s1", "v1")
        run = one_pass(sync, con, sp, yt)
        assert yt.lists == {} and run.quota_out
        assert con.execute("SELECT COUNT(*) FROM playlist_links").fetchone()[0] == 0
        row = db.get(con, "playlist_plan")["rows"][0]
        assert row["status"] == "create_yt" and row["pending_yt"] == 2
        yt.budget = None
        one_pass(sync, con, sp, yt)
        assert yt.adds("yt-new1") == ["v1"]
        assert con.execute("SELECT COUNT(*) FROM playlist_links").fetchone()[0] == 1


def test_partial_adds_leave_the_rest_for_next_run(env):
    db, _, sync = env
    ss = [T(f"s{i}", f"Song {i}") for i in range(1, 4)]
    vs = [T(f"v{i}", f"Song {i}") for i in range(1, 4)]
    sp = Sp(lists={"p1": {"name": "Mix", "items": list(ss)}}, catalog=ss)
    yt = Yt(lists={"y1": {"name": "Mix", "items": []}}, catalog=vs, budget=1)
    with db.db() as con:
        me(db, con)
        link(con, "p1", "y1", "Mix")
        for i in range(1, 4):
            cache(con, "spotify", f"s{i}", f"v{i}")
        run = one_pass(sync, con, sp, yt)
        assert yt.adds("y1") == ["v1"] and run.counts["ytm_pending"] == 2
        snap = json.loads(con.execute("SELECT items FROM playlist_snapshots WHERE service='ytm' ORDER BY id DESC").fetchone()[0])
        assert snap == ["v1"]
        yt.budget = None; yt.log.clear()
        one_pass(sync, con, sp, yt)
        assert yt.adds("y1") == ["v2", "v3"]


def test_quota_used_mid_run_is_not_negative_across_midnight(env, monkeypatch):
    db, _, sync = env
    from musicsync import ytm
    sp = Sp()
    yt = Yt()
    with db.db() as con:
        me(db, con)
        db.put(con, "ytm_quota", {"day": ytm._quota_day(), "used": 8000})
    orig = yt.load_library

    def load(fresh=False):
        monkeypatch.setattr(ytm, "_quota_day", lambda: "2099-01-01")   # midnight Pacific passes
        with db.db() as c:
            ytm._spend(c, 5)
        return orig(fresh)
    yt.load_library = load
    install(monkeypatch, sync, sp, yt)
    status, s = summary(db, sync.run_sync(False))
    assert status == "ok" and s["ytm_quota_used"] >= 0


def test_youtube_limit_while_reading_library_real_run(env, monkeypatch):
    db, _, sync = env
    s1 = T("s1", "Yellow")
    sp = Sp(liked=[s1], catalog=[s1])
    yt = Yt(catalog=[T("v1", "Yellow")])
    yt.read_quota_out = True
    with db.db() as con:
        me(db, con)
    install(monkeypatch, sync, sp, yt)
    status, s = summary(db, sync.run_sync(False))
    assert status == "ok" and any("YouTube" in n for n in s["notes"])
    assert yt.likes_done() == [] and sp.saved == []


# --------------------------------------------------------------------------------------------
# two passes in run_sync
def test_known_matches_written_before_any_search(env, monkeypatch):
    db, _, sync = env
    sk, snew = T("sK", "Yellow"), T("sN", "Clocks")
    vk, vnew = T("vK", "Yellow"), T("vN", "Clocks")
    sp = Sp(liked=[snew, sk], catalog=[sk, snew])
    yt = Yt(catalog=[vk, vnew])
    with db.db() as con:
        me(db, con)
        cache(con, "spotify", "sK", "vK")
    install(monkeypatch, sync, sp, yt)
    status, s = summary(db, sync.run_sync(False))
    kinds = [e for e in yt.log if e[0] in ("like", "search")]
    assert kinds[0] == ("like", "vK"), kinds
    assert ("like", "vN") in yt.log and status == "ok"
    assert s.get("ytm_to_search", 0) == 0 and s["ytm_done"] == 2


def test_search_skipped_in_pass_one_does_not_mark_quota_out(env, monkeypatch):
    db, _, sync = env
    snew, vnew = T("sN", "Clocks"), T("vN", "Clocks")
    sp = Sp(liked=[snew], catalog=[snew])
    yt = Yt(catalog=[vnew])
    with db.db() as con:
        me(db, con)
    install(monkeypatch, sync, sp, yt)
    sync.run_sync(False)
    assert ("load", True) in yt.log and yt.likes_done() == ["vN"]


def test_youtube_limit_on_search_in_pass_two_reports_lookups_left(env, monkeypatch):
    db, _, sync = env
    snew = T("sN", "Clocks")
    sp = Sp(liked=[snew], catalog=[snew])
    yt = Yt(catalog=[T("vN", "Clocks")])
    yt.search_quota_out = True
    with db.db() as con:
        me(db, con)
    install(monkeypatch, sync, sp, yt)
    status, s = summary(db, sync.run_sync(False))
    assert status == "ok" and s["ytm_to_search"] == 1 and any("still to look up" in n for n in s["notes"])


def test_youtube_limit_while_rereading_in_pass_two_keeps_counts(env, monkeypatch):
    """Pass 1 found 1 song to look up; the pass-2 re-read hits the limit. The summary must still say so."""
    db, _, sync = env
    snew = T("sN", "Clocks")
    sp = Sp(liked=[snew], lists={"p1": {"name": "Mix", "items": [snew]}}, catalog=[snew])
    yt = Yt(catalog=[T("vN", "Clocks")])
    yt.fresh_quota_out = True
    with db.db() as con:
        me(db, con)
    install(monkeypatch, sync, sp, yt)
    status, s = summary(db, sync.run_sync(False))
    assert status == "ok"
    assert s.get("ytm_to_search") == 1, s
    assert s.get("playlists_synced") == 1, s


def test_second_pass_merges_added_counts_in_plan(env, monkeypatch):
    db, _, sync = env
    sk, snew = T("sK", "Yellow"), T("sN", "Clocks")
    vk, vnew = T("vK", "Yellow"), T("vN", "Clocks")
    sp = Sp(lists={"p1": {"name": "Mix", "items": [sk, snew]}}, catalog=[sk, snew])
    yt = Yt(lists={"y1": {"name": "Mix", "items": []}}, catalog=[vk, vnew])
    with db.db() as con:
        me(db, con)
        link(con, "p1", "y1", "Mix")
        cache(con, "spotify", "sK", "vK")
    install(monkeypatch, sync, sp, yt)
    sync.run_sync(False)
    assert yt.adds("y1") == ["vK", "vN"]
    with db.db() as con:
        rows = db.get(con, "playlist_plan")["rows"]
    assert len(rows) == 1 and rows[0]["added_yt"] == 2 and rows[0]["pending_yt"] == 0


def test_youtube_playlist_created_in_pass_one_not_created_again_in_pass_two(env, monkeypatch):
    db, _, sync = env
    sk, snew = T("sK", "Yellow"), T("sN", "Clocks")
    vk, vnew = T("vK", "Yellow"), T("vN", "Clocks")
    sp = Sp(lists={"p1": {"name": "Road trip", "items": [sk, snew]}}, catalog=[sk, snew])
    yt = Yt(catalog=[vk, vnew])
    with db.db() as con:
        me(db, con)
        cache(con, "spotify", "sK", "vK")
    install(monkeypatch, sync, sp, yt)
    sync.run_sync(False)
    assert [e for e in yt.log if e[0] == "create"] == [("create", "Road trip")]
    assert yt.adds("yt-new1") == ["vK", "vN"]


# --------------------------------------------------------------------------------------------
# write cap
def test_write_cap_is_not_eaten_by_youtube_writes_waiting_for_quota(env, monkeypatch):
    """With YouTube out of quota, no YouTube write happens; Spotify likes must still go through."""
    db, _, sync = env
    monkeypatch.setattr(sync, "MAX_WRITES", 3)
    ss = [T(f"s{i}", f"Song {i}") for i in range(5)]
    ws = [T(f"w{i}", f"Tune {i}") for i in range(2)]
    tune_sp = [T(f"t{i}", f"Tune {i}") for i in range(2)]
    sp = Sp(liked=list(ss), catalog=ss + tune_sp)
    yt = Yt(liked=list(ws), catalog=[T(f"v{i}", f"Song {i}") for i in range(5)] + ws, budget=0)
    with db.db() as con:
        me(db, con)
        for i in range(5):
            cache(con, "spotify", f"s{i}", f"v{i}")
        run = one_pass(sync, con, sp, yt)
        assert sorted(sp.saved) == ["t0", "t1"], run.notes


def test_write_cap_in_playlists_continues_next_run(env, monkeypatch):
    db, _, sync = env
    monkeypatch.setattr(sync, "MAX_WRITES", 2)
    ss = [T(f"s{i}", f"Song {i}") for i in range(3)]
    sp = Sp(lists={"p1": {"name": "Mix", "items": list(ss)}}, catalog=ss)
    yt = Yt(lists={"y1": {"name": "Mix", "items": []}}, catalog=[T(f"v{i}", f"Song {i}") for i in range(3)])
    with db.db() as con:
        me(db, con)
        link(con, "p1", "y1", "Mix")
        for i in range(3):
            cache(con, "spotify", f"s{i}", f"v{i}")
        run = one_pass(sync, con, sp, yt)
        assert yt.adds("y1") == ["v0", "v1"] and "write cap reached" in run.notes
        yt.log.clear()
        one_pass(sync, con, sp, yt)
        assert yt.adds("y1") == ["v2"]


# --------------------------------------------------------------------------------------------
# Spotify 429 handling
def _sp_client(con, monkeypatch, responses):
    from musicsync import db, spotify
    db.put(con, "spotify_token", {"access_token": "a", "refresh_token": "r", "expires_at": time.time() + 3600})
    sleeps, calls = [], []
    monkeypatch.setattr(spotify.time, "sleep", lambda s: sleeps.append(s))
    seq = list(responses)

    def handler(req):
        calls.append(req)
        return seq.pop(0)
    sp = spotify.Spotify(con)
    sp.http.close()
    sp.http = httpx.Client(base_url=spotify.API, transport=httpx.MockTransport(handler))
    return sp, sleeps, calls


def test_spotify_long_429_on_search_pauses_only_search(env, monkeypatch):
    db, _, _ = env
    from musicsync import spotify
    with db.db() as con:
        sp, sleeps, calls = _sp_client(con, monkeypatch, [httpx.Response(429, headers={"Retry-After": "7200"})])
        with pytest.raises(spotify.RateLimited) as e:
            sp.search_tracks("yellow")
        assert e.value.wait == 7200
        until = db.get(con, "spotify_search_wait")
        assert until and 7000 < until - time.time() <= 7200
        assert not [s for s in sleeps if s > 10]           # never slept the long wait
        with pytest.raises(spotify.RateLimited):            # next search: no HTTP at all
            sp.search_tracks("clocks")
        assert len(calls) == 1


def test_spotify_long_429_elsewhere_does_not_pause_search(env, monkeypatch):
    db, _, _ = env
    from musicsync import spotify
    with db.db() as con:
        sp, _, _ = _sp_client(con, monkeypatch, [httpx.Response(429, headers={"Retry-After": "7200"})])
        with pytest.raises(spotify.RateLimited):
            list(sp.saved_tracks())
        assert db.get(con, "spotify_search_wait") is None


def test_spotify_short_429_sleeps_and_retries(env, monkeypatch):
    db, _, _ = env
    with db.db() as con:
        ok = httpx.Response(200, json={"tracks": {"items": [{"id": "s1", "name": "Yellow", "artists": [{"name": "Coldplay"}]}]}})
        sp, sleeps, calls = _sp_client(con, monkeypatch, [httpx.Response(429, headers={"Retry-After": "3"}), ok])
        res = sp.search_tracks("yellow")
        assert [t["id"] for t in res] == ["s1"] and 4 in sleeps and len(calls) == 2
        assert db.get(con, "spotify_search_wait") is None


def test_rate_limited_during_playlist_matching_is_later_and_not_cached(env):
    db, _, sync = env
    from musicsync.spotify import RateLimited
    sp = Sp()
    sp.search_tracks = lambda q, limit=10: (_ for _ in ()).throw(RateLimited("wait", 7200))
    yt = Yt(lists={"y1": {"name": "Gym", "items": [T("v1", "Yellow"), T("v2", "Clocks")]}})
    with db.db() as con:
        me(db, con)
        run = one_pass(sync, con, sp, yt)
        assert run.counts.get("playlist_later") == 2 and run.spotify_paused
        assert sum("Spotify paused" in n for n in run.notes) == 1 and "2 hours" in run.notes[0]
        assert con.execute("SELECT COUNT(*) FROM track_matches").fetchone()[0] == 0


def test_stale_no_match_rows_respect_the_search_cap(env, monkeypatch):
    """'none' matches older than 30 days are searched again; those searches must count toward MAX_SEARCHES."""
    db, _, sync = env
    monkeypatch.setattr(sync, "MAX_SEARCHES", 1)
    vs = [T(f"v{i}", f"Tune {i}") for i in range(4)]
    sp = Sp()
    yt = Yt(liked=vs)
    with db.db() as con:
        me(db, con)
        for v in vs:
            cache(con, "ytm", v["id"], None, status="none", updated=time.time() - 40 * 86400)
        run = sync.Run(con, dry_run=False)
        sync.sync_likes(run, sp, yt)
        songs = {v["title"] for v in vs if any(v["title"].lower() in q.lower() for q in sp.searches)}
        assert len(songs) <= 1, sp.searches


def test_stale_no_match_rows_not_searched_while_spotify_paused(env):
    db, _, sync = env
    vs = [T(f"v{i}", f"Tune {i}") for i in range(3)]
    sp = Sp()
    yt = Yt(liked=vs)
    with db.db() as con:
        me(db, con)
        for v in vs:
            cache(con, "ytm", v["id"], None, status="none", updated=time.time() - 40 * 86400)
        run = sync.Run(con, dry_run=False)
        run.spotify_paused = True
        sync.sync_likes(run, sp, yt)
        assert sp.searches == []


# --------------------------------------------------------------------------------------------
# Matching
def test_score_exact_without_durations_is_auto(env):
    _, m, _ = env
    a, b = T("a", "Yellow", ms=None), T("b", "Yellow", ms=None)
    assert m.score(a, b) >= m.AUTO


def test_score_feat_in_title_and_artists(env):
    _, m, _ = env
    a = T("a", "Levitating (feat. DaBaby)", ["Dua Lipa", "DaBaby"])
    b = T("b", "Levitating", ["Dua Lipa"])
    assert m.score(a, b) >= m.AUTO
    assert m.score(T("a", "Levitating feat. DaBaby", "Dua Lipa"), b) >= m.AUTO


def test_score_joined_artist_names(env):
    _, m, _ = env
    a = T("a", "Tu Hai Kahan", ["AUR", "Raffey Anwar"])
    assert m.score(a, T("b", "Tu Hai Kahan", "AUR, Raffey Anwar")) >= m.AUTO
    assert m.score(a, T("b", "Tu Hai Kahan", "AUR x Raffey Anwar")) >= m.AUTO
    assert m.score(a, T("b", "Tu Hai Kahan", "AUR & Raffey Anwar")) >= m.AUTO


def test_score_empty_artists_does_not_crash(env):
    _, m, _ = env
    assert m.score(T("a", "Yellow", ""), T("b", "Yellow", "")) >= m.REVIEW
    assert m.score(T("a", "", ""), T("b", "", "")) < m.REVIEW


def test_score_different_song_same_artist_never_auto(env):
    _, m, _ = env
    assert m.score(T("a", "Yellow"), T("b", "Clocks")) < m.REVIEW


def test_score_title_that_is_a_prefix_of_another_song_is_not_auto(env):
    """'Love' and 'Lovely' are different songs; character substring matching gives title 0.9."""
    _, m, _ = env
    assert m.score(T("a", "Love", "Kendrick Lamar"), T("b", "Lovely", "Kendrick Lamar", 201000)) < m.AUTO


def test_score_remix_is_not_auto_matched_to_original(env):
    _, m, _ = env
    assert m.score(T("a", "Levitating", "Dua Lipa", 203000), T("b", "Levitating (Remix)", "Dua Lipa", 205000)) < m.AUTO


def test_score_hindi_same_title_auto(env):
    _, m, _ = env
    assert m.score(T("a", "तुम ही हो", "Arijit Singh"), T("b", "तुम ही हो", "Arijit Singh")) >= m.AUTO


def test_score_hindi_titles_differing_only_in_vowel_signs_are_different(env):
    """सजना (sajna) and सजनी (sajni) are different songs; clean() drops Devanagari vowel signs."""
    _, m, _ = env
    assert m.clean("सजना") != m.clean("सजनी")
    assert m.score(T("a", "सजना", "Arijit Singh"), T("b", "सजनी", "Arijit Singh")) < m.AUTO


def test_clean_same_for_composed_and_decomposed_unicode(env):
    _, m, _ = env
    assert m.clean(unicodedata.normalize("NFC", "Beyoncé")) == m.clean(unicodedata.normalize("NFD", "Beyoncé"))
    a, b = "क़िस्मत", "क़िस्मत"   # क़िस्मत two ways
    assert m.clean(a) == m.clean(b)


def test_local_candidates_by_artist_and_title(env):
    db, m, _ = env
    from musicsync import ytm
    with db.db() as con:
        y = ytm.YTM(con)
        try:
            y._items = {"LM": [T("v1", "Yellow"), T("v2", "Shape of You", "Ed Sheeran")],
                        "PL": [T("v3", "Fix You (Remastered 2011)", "Someone Else")]}
            ids = {c["id"] for c in y.local_candidates(T("s", "Clocks", "Coldplay"))}
            assert ids == {"v1"}
            ids = {c["id"] for c in y.local_candidates(T("s", "Fix You", "Coldplay"))}
            assert ids == {"v1", "v3"}
        finally:
            y.close()


def test_local_candidates_split_joined_artist_names(env):
    """A library song with artists 'AUR, Raffey Anwar' shares an artist with a Spotify song by AUR."""
    db, m, _ = env
    from musicsync import ytm
    with db.db() as con:
        y = ytm.YTM(con)
        try:
            y._items = {"LM": [T("v1", "Tu Hai Kahaan", "AUR, Raffey Anwar")]}
            src = T("s", "Tu Hai Kahan", ["AUR"])
            assert m.score(src, y._items["LM"][0]) >= m.AUTO
            assert [c["id"] for c in y.local_candidates(src)] == ["v1"]
        finally:
            y.close()


def _video(title, channel, desc="", dur="PT3M20S"):
    return {"id": "x", "snippet": {"title": title, "channelTitle": channel, "description": desc},
            "contentDetails": {"duration": dur}}


def test_from_video_provided_to_youtube_multi_artist():
    from musicsync import ytm
    s = ytm.from_video(_video("Kesariya", "Pritam - Topic",
                              "Provided to YouTube by Sony Music\n\nKesariya · Pritam · Arijit Singh\n\nBrahmastra\n\n℗ 2022"))
    assert s["title"] == "Kesariya" and s["artists"] == ["Pritam", "Arijit Singh"] and s["album"] == "Brahmastra"
    s = ytm.from_video(_video("Yellow", "Coldplay - Topic", "Provided to YouTube by X\n\nYellow · Coldplay\n\n℗ 2000"))
    assert s["album"] is None and s["extra"]["video_type"] == "song"


def test_from_video_music_video_artist_dash_title():
    from musicsync import ytm
    s = ytm.from_video(_video("Taylor Swift - Shake It Off", "TaylorSwiftVEVO"))
    assert s["title"] == "Shake It Off" and "Taylor Swift" in s["artists"]


def test_from_video_title_dash_remastered_keeps_channel_artist():
    from musicsync import ytm
    s = ytm.from_video(_video("Yellow - Remastered 2011", "Coldplay - Topic"))
    assert s["artists"] == ["Coldplay"] and s["title"].startswith("Yellow")


def test_from_video_artist_dash_title_live():
    from musicsync import ytm
    s = ytm.from_video(_video("Coldplay - Viva La Vida (Live)", "Coldplay"))
    assert s["title"] == "Viva La Vida (Live)" and s["artists"] == ["Coldplay"]


def test_from_video_bollywood_label_video_from_film():
    """Label channels upload 'Singer - Song (From "Film")'; the singer must become the artist."""
    from musicsync import ytm
    s = ytm.from_video(_video('Arijit Singh - Kesariya (From "Brahmastra")', "Sony Music India"))
    assert "Arijit Singh" in s["artists"] and s["title"].startswith("Kesariya")


@pytest.mark.parametrize("iso,ms", [("PT4M27S", 267000), ("PT1H2S", 3602000), ("PT45S", 45000),
                                    ("P1DT1S", 86401000), ("PT2H", 7200000), ("", None), (None, None), ("PT", None)])
def test_duration_parsing(iso, ms):
    from musicsync import ytm
    assert ytm._duration_ms(iso) == ms


# --------------------------------------------------------------------------------------------
# Playlists: pairing and switches
def test_duplicate_name_on_spotify_is_marked_dup_until_switched_on(env):
    db, _, sync = env
    s1, s2 = T("s1", "Yellow"), T("s2", "Clocks")
    sp = Sp(lists={"p1": {"name": "Mix", "items": [s1]}, "p2": {"name": "mix ", "items": [s2]}}, catalog=[s1, s2])
    yt = Yt(lists={"y1": {"name": "Mix", "items": []}}, catalog=[T("v1", "Yellow"), T("v2", "Clocks")])
    with db.db() as con:
        me(db, con)
        cache(con, "spotify", "s1", "v1"); cache(con, "spotify", "s2", "v2")
        one_pass(sync, con, sp, yt)
        rows = {r["key"]: r for r in db.get(con, "playlist_plan")["rows"]}
        assert yt.adds("y1") == ["v1"] and rows["sp:p2"]["status"] == "dup" and yt.n_created == 0
        db.put(con, "playlist_prefs", {"sp:p2": True})
        yt.log.clear()
        one_pass(sync, con, sp, yt)
        assert yt.adds("yt-new1") == ["v2"] and yt.adds("y1") == []


def test_duplicate_name_on_youtube_is_shown_and_syncs_when_switched_on(env):
    db, _, sync = env
    s9 = T("s9", "Clocks")
    sp = Sp(lists={"p1": {"name": "Mix", "items": []}}, catalog=[s9])
    yt = Yt(lists={"y1": {"name": "Mix", "items": []}, "y2": {"name": "Mix", "items": [T("v9", "Clocks")]}})
    with db.db() as con:
        me(db, con)
        one_pass(sync, con, sp, yt)
        rows = {r["key"]: r for r in db.get(con, "playlist_plan")["rows"]}
        assert rows["yt:y2"]["status"] == "dup" and sp.added == {}
        db.put(con, "playlist_prefs", {"yt:y2": True})
        one_pass(sync, con, sp, yt)
        assert any("s9" in ids for ids in sp.added.values())


def test_new_youtube_playlist_named_like_a_linked_spotify_playlist_is_not_ignored(env):
    db, _, sync = env
    s9 = T("s9", "Clocks")
    sp = Sp(lists={"p1": {"name": "New name", "items": []}}, catalog=[s9])
    yt = Yt(lists={"y1": {"name": "Old name", "items": []}, "y2": {"name": "New name", "items": [T("v9", "Clocks")]}})
    with db.db() as con:
        me(db, con)
        link(con, "p1", "y1", "Old name")
        one_pass(sync, con, sp, yt)
        rows = db.get(con, "playlist_plan")["rows"]
        assert any(r["yt_id"] == "y2" for r in rows), rows


def test_renamed_playlist_stays_paired(env):
    db, _, sync = env
    s1 = T("s1", "Yellow")
    sp = Sp(lists={"p1": {"name": "Renamed", "items": [s1]}}, catalog=[s1])
    yt = Yt(lists={"y1": {"name": "Original", "items": []}}, catalog=[T("v1", "Yellow")])
    with db.db() as con:
        me(db, con)
        link(con, "p1", "y1", "Original")
        cache(con, "spotify", "s1", "v1")
        one_pass(sync, con, sp, yt)
        assert yt.adds("y1") == ["v1"] and sp.created == [] and not any(e[0] == "create" for e in yt.log)


def test_deleted_youtube_copy_is_not_written_to(env):
    """The linked YouTube playlist was deleted by the user: no adds (each a wasted 50 units) to a missing playlist."""
    db, _, sync = env
    s1, s2 = T("s1", "Yellow"), T("s2", "Clocks")
    sp = Sp(lists={"p1": {"name": "Mix", "items": [s1, s2]}}, catalog=[s1, s2])
    yt = Yt(catalog=[T("v1", "Yellow"), T("v2", "Clocks")])
    with db.db() as con:
        me(db, con)
        link(con, "p1", "y-gone", "Mix")
        cache(con, "spotify", "s1", "v1"); cache(con, "spotify", "s2", "v2")
        for _ in range(2):
            one_pass(sync, con, sp, yt)
        assert [e for e in yt.log if e[0] == "add_missing"] == []


def test_switched_off_youtube_playlist_is_left_alone(env):
    db, _, sync = env
    yt = Yt(lists={"y2": {"name": "Books", "items": [T("v1", "Yellow")]}})
    sp = Sp(catalog=[T("s1", "Yellow")])
    with db.db() as con:
        me(db, con)
        db.put(con, "playlist_prefs", {"yt:y2": False})
        one_pass(sync, con, sp, yt)
        assert sp.created == [] and sp.added == {}
        assert db.get(con, "playlist_plan")["rows"][0]["status"] == "off"


def test_empty_spotify_playlist_switched_on_is_created(env):
    db, _, sync = env
    sp = Sp(lists={"p9": {"name": "Empty", "items": []}})
    yt = Yt()
    with db.db() as con:
        me(db, con)
        run = one_pass(sync, con, sp, yt)
        assert yt.lists == {} and run.counts["playlists_without_songs"] == 1
        db.put(con, "playlist_prefs", {"sp:p9": True})
        one_pass(sync, con, sp, yt)
        assert [e for e in yt.log if e[0] == "create"] == [("create", "Empty")]
        rows = db.get(con, "playlist_plan")["rows"]
        assert rows[0]["status"] == "paired" and rows[0]["yt_id"] == "yt-new1"


def test_disabled_link_is_off(env):
    db, _, sync = env
    s1 = T("s1", "Yellow")
    sp = Sp(lists={"p1": {"name": "Mix", "items": [s1]}}, catalog=[s1])
    yt = Yt(lists={"y1": {"name": "Mix", "items": []}}, catalog=[T("v1", "Yellow")])
    with db.db() as con:
        me(db, con)
        link(con, "p1", "y1", "Mix")
        con.execute("UPDATE playlist_links SET enabled=0"); con.commit()
        one_pass(sync, con, sp, yt)
        assert yt.adds() == [] and db.get(con, "playlist_plan")["rows"][0]["status"] == "off"


def test_plan_rows_in_a_preview(env):
    db, _, sync = env
    a_sp, c_sp, b_sp = T("s1", "Yellow"), T("s3", "Levitating", "Dua Lipa"), T("s2", "Tum Hi Ho", "Arijit Singh")
    sp = Sp(liked=[a_sp], lists={"p1": {"name": "Road trip", "items": [a_sp, c_sp]}}, catalog=[a_sp, b_sp, c_sp])
    yt = Yt(lists={"y1": {"name": "Gym", "items": [T("v2", "Tum Hi Ho", "Arijit Singh")]}},
            catalog=[T("v1", "Yellow"), T("v3", "Levitating", "Dua Lipa")], forbid_writes=True)
    sp.forbid_writes = True
    with db.db() as con:
        me(db, con)
        one_pass(sync, con, sp, yt, dry=True)
        plan = db.get(con, "playlist_plan")
        rows = {r["name"]: r for r in plan["rows"]}
        assert plan["dry"] is True
        assert rows["Road trip"]["status"] == "create_yt" and rows["Road trip"]["to_yt"] == 2
        assert rows["Gym"]["status"] == "create_sp" and rows["Gym"]["to_sp"] == 1
        assert con.execute("SELECT COUNT(*) FROM playlist_links").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM playlist_snapshots").fetchone()[0] == 0


# --------------------------------------------------------------------------------------------
# Dry runs
def test_dry_run_sync_writes_nothing_anywhere(env, monkeypatch):
    db, _, sync = env
    s1, s2 = T("s1", "Yellow"), T("s2", "Clocks")
    sp = Sp(liked=[s1], lists={"p1": {"name": "Road trip", "items": [s1, s2]}}, catalog=[s1, s2, T("s3", "Fix You")],
            forbid_writes=True)
    yt = Yt(liked=[T("v3", "Fix You")], lists={"y1": {"name": "Gym", "items": [T("v3", "Fix You")]}},
            catalog=[T("v1", "Yellow"), T("v2", "Clocks")], forbid_writes=True)
    with db.db() as con:
        me(db, con)
        cache(con, "spotify", "s1", "v1")
    install(monkeypatch, sync, sp, yt)
    status, s = summary(db, sync.run_sync(True))
    assert status == "ok"
    assert not any(e[0] in ("like", "add", "create", "search") for e in yt.log)
    assert ("load", True) not in yt.log            # no second pass in a preview
    assert s["liked_on_ytm"] == 1 and s["liked_on_spotify"] == 1
    with db.db() as con:
        assert con.execute("SELECT COUNT(*) FROM sync_actions WHERE done=1").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM likes WHERE by_sync=1").fetchone()[0] == 0


def _real_ytm_quota_spent(db, monkeypatch, sync):
    """The real YTM class with today's allowance used up; any HTTP request fails the test."""
    from musicsync import ytm

    def no_http(con, force=False):
        raise AssertionError("tried to call YouTube")
    monkeypatch.setattr(ytm, "_token", no_http)
    monkeypatch.setattr(ytm, "headers_client", lambda con: None)
    monkeypatch.setattr(sync, "YTM", ytm.YTM)
    with db.db() as con:
        db.put(con, "ytm_quota", {"day": ytm._quota_day(), "used": ytm.STOP_AT})


def test_dry_run_with_youtube_quota_spent_uses_saved_library(env, monkeypatch):
    db, _, sync = env
    s1, s2 = T("s1", "Yellow"), T("s2", "Clocks")
    sp = Sp(liked=[s1, s2], lists={"p1": {"name": "Road trip", "items": [s1]}}, catalog=[s1, s2, T("s3", "Fix You")],
            forbid_writes=True)
    monkeypatch.setattr(sync, "Spotify", lambda con: sp)
    _real_ytm_quota_spent(db, monkeypatch, sync)
    with db.db() as con:
        me(db, con)
        db.upsert_track(con, "ytm", T("v3", "Fix You"))
        db.put(con, "ytm_library", {"at": time.time() - 3600, "cost": 10,
                                    "lists": [{"playlistId": "y1", "title": "Gym", "owned": True}],
                                    "items": {"LM": ["v3"], "y1": ["v3"]}})
    status, s = summary(db, sync.run_sync(True))
    assert status == "ok" and s.get("spotify_likes") == 2 and s.get("ytm_likes") == 1, s
    assert s.get("liked_on_spotify") == 1 and s.get("ytm_library_at")
    with db.db() as con:
        names = {r["name"] for r in db.get(con, "playlist_plan")["rows"]}
    assert names == {"Road trip", "Gym"}


def test_dry_run_with_youtube_quota_spent_and_no_saved_library_still_previews(env, monkeypatch):
    """Known bug: when today's YouTube quota is spent (and nothing was read before), Preview returns no counts at all."""
    db, _, sync = env
    s1, s2 = T("s1", "Yellow"), T("s2", "Clocks")
    sp = Sp(liked=[s1, s2], lists={"p1": {"name": "Road trip", "items": [s1]}}, catalog=[s1, s2], forbid_writes=True)
    monkeypatch.setattr(sync, "Spotify", lambda con: sp)
    _real_ytm_quota_spent(db, monkeypatch, sync)
    with db.db() as con:
        me(db, con)
    status, s = summary(db, sync.run_sync(True))
    assert status == "ok"
    assert s.get("spotify_likes") == 2, s
    with db.db() as con:
        plan = db.get(con, "playlist_plan")
    assert plan and any(r["name"] == "Road trip" for r in plan["rows"])


def test_real_run_with_quota_spent_still_makes_spotify_changes_from_saved_library(env, monkeypatch):
    db, _, sync = env
    s2 = T("s2", "Clocks")
    sp = Sp(lists={"p2": {"name": "Gym", "items": []}}, catalog=[s2])
    monkeypatch.setattr(sync, "Spotify", lambda con: sp)
    _real_ytm_quota_spent(db, monkeypatch, sync)
    with db.db() as con:
        me(db, con)
        db.upsert_track(con, "ytm", T("v2", "Clocks"))
        link(con, "p2", "y1", "Gym")
        cache(con, "ytm", "v2", "s2")
        db.put(con, "ytm_library", {"at": time.time() - 3600, "cost": 10,
                                    "lists": [{"playlistId": "y1", "title": "Gym", "owned": True}],
                                    "items": {"LM": [], "y1": ["v2"]}})
    status, s = summary(db, sync.run_sync(False))
    assert status == "ok" and sp.added == {"p2": ["s2"]}
    with db.db() as con:
        assert con.execute("SELECT COUNT(*) FROM playlist_snapshots WHERE service='ytm'").fetchone()[0] == 0


def test_preview_does_not_call_a_playlist_waiting_for_lookups_skipped(env, monkeypatch):
    """A Spotify playlist whose songs still need a YouTube lookup will be created by the real sync;
    the preview must not show it as 'skipped' (no songs)."""
    db, _, sync = env
    s1 = T("s1", "Yellow")
    sp = Sp(lists={"p1": {"name": "Road trip", "items": [s1]}}, catalog=[s1], forbid_writes=True)
    yt = Yt(catalog=[T("v1", "Yellow")], forbid_writes=True)
    with db.db() as con:
        me(db, con)
    install(monkeypatch, sync, sp, yt)
    status, s = summary(db, sync.run_sync(True))
    with db.db() as con:
        row = db.get(con, "playlist_plan")["rows"][0]
    assert s["ytm_to_search"] == 1
    assert row["status"] != "skipped", row


def test_preview_counts_unchanged_by_quota_left(env, monkeypatch):
    """The preview counts the same changes whatever quota is left (it spends none on writes)."""
    db, _, sync = env
    s1 = T("s1", "Yellow")
    sp = Sp(liked=[s1], catalog=[s1], forbid_writes=True)
    yt = Yt(catalog=[T("v1", "Yellow")], forbid_writes=True, budget=0)
    with db.db() as con:
        me(db, con)
        cache(con, "spotify", "s1", "v1")
    install(monkeypatch, sync, sp, yt)
    _, s = summary(db, sync.run_sync(True))
    assert s["liked_on_ytm"] == 1 and s["ytm_planned"] == 1 and s.get("ytm_pending", 0) == 0


def test_new_songs_are_copied_oldest_added_first(env):
    """A YouTube playlist that puts new songs on top was copied top down: the newest arrived first."""
    db, matching, sync = env
    songs = [T(f"y{i}", f"Song number {i}", "Artist") for i in range(4)]
    cat = [T(f"s{i}", f"Song number {i}", "Artist") for i in range(4)]
    sp = Sp(lists={"spP": {"name": "Mix", "items": []}}, catalog=cat)
    yt = Yt(lists={"ytP": {"name": "Mix", "items": songs[::-1]}}, catalog=songs)
    yt.added_at = lambda pid: {"y0": "2024-01-01", "y1": "2024-02-01", "y2": "2025-01-01"}   # y3: not known
    with db.db() as con:
        me(db, con)
        link(con, "spP", "ytP", "Mix")
        one_pass(sync, con, sp, yt)
    assert sp.added["spP"] == ["s0", "s1", "s2", "s3"]


def test_spotify_songs_get_their_own_added_time(env, monkeypatch):
    from musicsync import spotify
    sent, waits = [], []
    monkeypatch.setattr(spotify.time, "sleep", waits.append)
    sp = spotify.Spotify.__new__(spotify.Spotify)
    sp.request = lambda m, path, json=None: sent.append(len(json["uris"]))
    sp.add_to_playlist("p", ["a", "b", "c"])
    assert sent == [1, 1, 1] and len(waits) == 2
    sent.clear()
    sp.add_to_playlist("p", [str(i) for i in range(230)])
    assert sent == [100, 100, 30]
