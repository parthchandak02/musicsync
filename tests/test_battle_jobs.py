"""Battle tests for the background jobs: lock, schedule, plays, backups, CLI, config.

Every external API is faked. Every test runs on its own temporary data folder.
Failing tests here document bugs (they assert the correct behaviour)."""
import importlib
import os
import sqlite3
import stat
import threading
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("MUSICSYNC_DATA_DIR", str(tmp_path / "data"))
    for k in ("MUSICSYNC_TZ", "MUSICSYNC_SYNC_AT", "MUSICSYNC_BASE_URL", "MUSICSYNC_SECRET_KEY",
              "MUSICSYNC_BACKUP_DIR", "MUSICSYNC_SCHEDULER"):
        monkeypatch.delenv(k, raising=False)
    from musicsync import config, db, jobs, spotify, sync, ytm
    importlib.reload(db); importlib.reload(config); importlib.reload(ytm); importlib.reload(spotify)
    importlib.reload(sync); importlib.reload(jobs)
    return type("Env", (), dict(db=db, config=config, jobs=jobs, sync=sync, ytm=ytm, tmp=tmp_path))


def reload_config(monkeypatch, **envs):
    for k, v in envs.items():
        if v is None:
            monkeypatch.delenv(k, raising=False)
        else:
            monkeypatch.setenv(k, v)
    from musicsync import config
    return importlib.reload(config)


def connect_both(db, con, spotify=True, ytm=True):
    if spotify:
        db.put(con, "spotify_token", {"access_token": "x", "refresh_token": "r", "expires_at": time.time() + 3600})
    if ytm:
        db.put(con, "ytm_auth", {"kind": "oauth", "token": {"access_token": "y", "refresh_token": "r",
                                                             "expires_at": time.time() + 3600}})


def mark_first_sync(con):
    con.execute("INSERT INTO sync_runs (kind, dry_run, started, finished, status) VALUES ('sync',0,?,?,'ok')",
                (time.time(), time.time()))
    con.commit()


# --- run_locked -----------------------------------------------------------------------------------
def test_run_locked_second_concurrent_run_returns_none(env):
    started, release = threading.Event(), threading.Event()
    out = {}

    def slow():
        started.set()
        release.wait(5)
        return 7

    t = threading.Thread(target=lambda: out.setdefault("a", env.jobs.run_locked(slow)))
    t.start()
    assert started.wait(5)
    assert env.jobs.run_locked(lambda: 99) is None
    release.set()
    t.join(5)
    assert out["a"] == 7
    assert env.jobs.run_locked(lambda: 99) == 99


def test_run_locked_nested_in_same_process_returns_none(env):
    assert env.jobs.run_locked(lambda: env.jobs.run_locked(lambda: 1)) is None


def test_run_locked_releases_after_exception(env):
    def boom():
        raise RuntimeError("x")
    with pytest.raises(RuntimeError):
        env.jobs.run_locked(boom)
    assert env.jobs.run_locked(lambda a, b: a + b, 2, 3) == 5


def test_run_locked_blocks_other_process(env):
    import subprocess
    import sys
    code = ("import fcntl,sys,time;f=open(sys.argv[1],'w');fcntl.flock(f,fcntl.LOCK_EX);"
            "print('locked',flush=True);time.sleep(3)")
    env.db.DATA_DIR.mkdir(parents=True, exist_ok=True)
    p = subprocess.Popen([sys.executable, "-c", code, str(env.jobs.LOCK)], stdout=subprocess.PIPE, text=True)
    try:
        assert p.stdout.readline().strip() == "locked"
        assert env.jobs.run_locked(lambda: 1) is None
    finally:
        p.kill(); p.wait()
    assert env.jobs.run_locked(lambda: 1) == 1


# --- scheduled_sync -------------------------------------------------------------------------------
@pytest.fixture
def fake_run_sync(env, monkeypatch):
    calls = []

    def run_sync(dry):
        calls.append(dry)
        return 42
    monkeypatch.setattr(env.sync, "run_sync", run_sync)
    return calls


@pytest.mark.parametrize("sp,yt", [(False, False), (True, False), (False, True)])
def test_scheduled_sync_skips_when_not_connected(env, fake_run_sync, sp, yt):
    with env.db.db() as con:
        connect_both(env.db, con, sp, yt)
        mark_first_sync(con)
    assert "not connected" in env.jobs.scheduled_sync(force=True)
    assert fake_run_sync == []


def test_scheduled_sync_waits_for_first_real_sync(env, fake_run_sync):
    with env.db.db() as con:
        connect_both(env.db, con)
        # a dry run and a failed run do not count as the first sync
        con.execute("INSERT INTO sync_runs (kind,dry_run,started,status) VALUES ('sync',1,0,'ok')")
        con.execute("INSERT INTO sync_runs (kind,dry_run,started,status) VALUES ('sync',0,0,'error')")
        con.execute("INSERT INTO sync_runs (kind,dry_run,started,status) VALUES ('plays',0,0,'ok')")
    assert "waiting for the first sync" in env.jobs.scheduled_sync()
    assert fake_run_sync == []
    assert env.jobs.scheduled_sync(force=True) == "run 42 done"
    assert fake_run_sync == [False]


def test_scheduled_sync_runs_after_first_sync(env, fake_run_sync):
    with env.db.db() as con:
        connect_both(env.db, con)
        mark_first_sync(con)
    assert env.jobs.scheduled_sync() == "run 42 done"
    assert fake_run_sync == [False]


def test_scheduled_sync_busy(env, fake_run_sync, monkeypatch):
    with env.db.db() as con:
        connect_both(env.db, con)
        mark_first_sync(con)
    monkeypatch.setattr(env.jobs, "run_locked", lambda fn, *a: None)
    assert env.jobs.scheduled_sync() == "another sync is running"


def test_scheduled_sync_when_youtube_check_failed_still_runs_and_records_error(env, monkeypatch):
    """Documents current behaviour: a failed YouTube check does not stop the daily sync; the run
    itself fails and is stored as an error row (the exception reaches the caller)."""
    with env.db.db() as con:
        connect_both(env.db, con)
        mark_first_sync(con)
        env.db.put(con, "ytm_check", {"ok": False, "error": "revoked", "at": time.time()})

    class Sp:
        def __init__(self, con): pass

    class Yt:
        def __init__(self, con, allow_search=True): pass
        def load_library(self, fresh=False):
            raise env.ytm.YTMError("Google sign-in expired or was revoked")
        def close(self): pass
    monkeypatch.setattr(env.sync, "Spotify", Sp)
    monkeypatch.setattr(env.sync, "YTM", Yt)
    with pytest.raises(env.ytm.YTMError):
        env.jobs.scheduled_sync()
    with env.db.db() as con:
        r = con.execute("SELECT status, error FROM sync_runs WHERE kind='sync' ORDER BY id DESC").fetchone()
    assert r["status"] == "error" and "revoked" in r["error"]
    assert env.jobs.run_locked(lambda: 1) == 1  # lock released


# --- built-in schedule ----------------------------------------------------------------------------
def test_next_sync_at_basic_and_midnight(env, monkeypatch):
    tz = ZoneInfo("UTC")
    monkeypatch.setattr(env.config, "SYNC_AT", "04:00")
    assert env.jobs.next_sync_at(datetime(2026, 12, 12, 3, 59, tzinfo=tz)) == datetime(2026, 12, 12, 4, 0, tzinfo=tz)
    assert env.jobs.next_sync_at(datetime(2026, 12, 12, 4, 0, tzinfo=tz)) == datetime(2026, 12, 13, 4, 0, tzinfo=tz)
    monkeypatch.setattr(env.config, "SYNC_AT", "00:00")
    assert env.jobs.next_sync_at(datetime(2026, 12, 31, 23, 59, 30, tzinfo=tz)) == datetime(2027, 1, 1, 0, 0, tzinfo=tz)
    monkeypatch.setattr(env.config, "SYNC_AT", "23:59")
    assert env.jobs.next_sync_at(datetime(2026, 12, 31, 23, 59, 30, tzinfo=tz)) == datetime(2027, 1, 1, 23, 59, tzinfo=tz)


def test_bad_sync_at_is_rejected_at_startup(monkeypatch):
    """A bad MUSICSYNC_SYNC_AT must fail loudly when the app starts (config import), not kill the
    scheduler thread silently later (jobs.py:76 raises outside _loop's try, jobs.py:80)."""
    accepted = []
    for bad in ("25:00", "04:60", "4", "4am", "04:00:00"):
        try:
            reload_config(monkeypatch, MUSICSYNC_SYNC_AT=bad)
            accepted.append(bad)
        except ValueError:
            pass
    reload_config(monkeypatch, MUSICSYNC_SYNC_AT=None)
    assert accepted == []


def test_empty_env_values_fall_back_to_defaults(monkeypatch):
    """`MUSICSYNC_TZ=` / `MUSICSYNC_SYNC_AT=` / `MUSICSYNC_BASE_URL=` (left empty in .env) should mean 'default'."""
    monkeypatch.setenv("TZ", "Asia/Kolkata")
    try:
        cfg = reload_config(monkeypatch, MUSICSYNC_TZ="", MUSICSYNC_SYNC_AT="", MUSICSYNC_BASE_URL="")
        assert cfg.TZ_NAME == "Asia/Kolkata"   # this computer's own zone
        assert cfg.SYNC_AT == "04:00"
        assert cfg.BASE_URL == "http://127.0.0.1:8821"
    finally:
        reload_config(monkeypatch, MUSICSYNC_TZ=None, MUSICSYNC_SYNC_AT=None, MUSICSYNC_BASE_URL=None)


class Stop(BaseException):
    pass


def run_loop(env, monkeypatch, nows, sync_at="04:00", tz="UTC"):
    """Drive jobs._loop with a fake clock: one tick per entry in nows (local wall times)."""
    zone = ZoneInfo(tz)
    monkeypatch.setattr(env.config, "SYNC_AT", sync_at)
    monkeypatch.setattr(env.config, "TZ", zone)
    ticks = iter(nows)
    state = {"now": next(ticks)}

    class FakeDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return state["now"]

    def sleep(_):
        try:
            state["now"] = next(ticks)
        except StopIteration:
            raise Stop()
    events = []
    monkeypatch.setattr(env.jobs, "datetime", FakeDT)
    monkeypatch.setattr(env.jobs.time, "sleep", sleep)
    monkeypatch.setattr(env.jobs.time, "time", lambda: state["now"].timestamp())
    monkeypatch.setattr(env.jobs, "scheduled_sync", lambda force=False: events.append(("sync", state["now"])) or "ok")
    monkeypatch.setattr(env.jobs, "scheduled_plays", lambda: events.append(("plays", state["now"])) or "ok")
    monkeypatch.setattr(env.jobs, "backup", lambda *a, **k: events.append(("backup", state["now"])) or "b")
    with env.db.db() as con:
        connect_both(env.db, con)
    with pytest.raises(Stop):
        env.jobs._loop()
    return events


def ticks(start, end, step=timedelta(seconds=30)):
    """Real elapsed time converted to local wall time (so DST jumps show up)."""
    out, t = [], start.astimezone(ZoneInfo("UTC"))
    end = end.astimezone(ZoneInfo("UTC"))
    while t <= end:
        out.append(t.astimezone(start.tzinfo))
        t += step
    return out


def test_loop_runs_sync_once_per_day(env, monkeypatch):
    tz = ZoneInfo("UTC")
    ev = run_loop(env, monkeypatch, ticks(datetime(2026, 12, 12, 3, 0, tzinfo=tz), datetime(2026, 12, 14, 5, 0, tzinfo=tz),
                                          timedelta(minutes=1)))
    syncs = [t for k, t in ev if k == "sync"]
    assert [(t.day, t.hour) for t in syncs] == [(12, 4), (13, 4), (14, 4)]
    assert len([1 for k, _ in ev if k == "backup"]) == 3
    plays = [t for k, t in ev if k == "plays"]
    assert all((b - a) >= timedelta(minutes=30) for a, b in zip(plays, plays[1:]))


def test_loop_no_double_run_at_dst_fall_back(env, monkeypatch):
    tz = ZoneInfo("America/New_York")  # 2026-11-01 01:00-02:00 happens twice
    ev = run_loop(env, monkeypatch, ticks(datetime(2026, 11, 1, 0, 0, tzinfo=tz), datetime(2026, 11, 1, 4, 0, tzinfo=tz)),
                  sync_at="01:30", tz="America/New_York")
    assert len([1 for k, _ in ev if k == "sync"]) == 1


def test_loop_runs_once_at_dst_spring_forward_gap(env, monkeypatch):
    tz = ZoneInfo("America/New_York")  # 2026-03-08 02:00-03:00 does not exist
    ev = run_loop(env, monkeypatch, ticks(datetime(2026, 3, 8, 0, 0, tzinfo=tz), datetime(2026, 3, 9, 4, 0, tzinfo=tz),
                                          timedelta(minutes=1)),
                  sync_at="02:30", tz="America/New_York")
    syncs = [t for k, t in ev if k == "sync"]
    assert [t.day for t in syncs] == [8, 9]


def test_loop_with_timezone(env, monkeypatch):
    tz = ZoneInfo("Asia/Kolkata")
    ev = run_loop(env, monkeypatch, ticks(datetime(2026, 12, 12, 3, 0, tzinfo=tz), datetime(2026, 12, 12, 5, 0, tzinfo=tz)),
                  sync_at="04:00", tz="Asia/Kolkata")
    syncs = [t for k, t in ev if k == "sync"]
    assert len(syncs) == 1 and syncs[0].astimezone(ZoneInfo("UTC")).hour == 22  # 04:00 IST = 22:30 UTC


def test_loop_backup_failure_still_runs_sync(env, monkeypatch):
    """A failing backup (disk full, bad MUSICSYNC_BACKUP_DIR) should be logged but must not cancel
    the day's sync; today backup() raising skips scheduled_sync (jobs.py:91-93 share one try)."""
    tz = ZoneInfo("UTC")
    synced = []
    nows = ticks(datetime(2026, 12, 12, 3, 59, tzinfo=tz), datetime(2026, 12, 12, 4, 2, tzinfo=tz))
    monkeypatch.setattr(env.config, "SYNC_AT", "04:00")
    monkeypatch.setattr(env.config, "TZ", tz)
    it = iter(nows)
    state = {"now": next(it)}

    class FakeDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return state["now"]

    def sleep(_):
        try:
            state["now"] = next(it)
        except StopIteration:
            raise Stop()

    def bad_backup(*a, **k):
        raise OSError("No space left on device")
    monkeypatch.setattr(env.jobs, "datetime", FakeDT)
    monkeypatch.setattr(env.jobs.time, "sleep", sleep)
    monkeypatch.setattr(env.jobs.time, "time", lambda: state["now"].timestamp())
    monkeypatch.setattr(env.jobs, "scheduled_sync", lambda force=False: synced.append(1) or "ok")
    monkeypatch.setattr(env.jobs, "scheduled_plays", lambda: "ok")
    monkeypatch.setattr(env.jobs, "backup", bad_backup)
    with env.db.db() as con:
        connect_both(env.db, con)
    with pytest.raises(Stop):
        env.jobs._loop()
    assert synced == [1]


# --- plays ----------------------------------------------------------------------------------------
def sp_item(tid, played_at, ctx=None):
    return {"track": {"id": tid, "name": f"Song {tid}", "artists": [{"name": "A", "id": "a1"}],
                      "album": {"name": "Al", "images": []}, "duration_ms": 1000},
            "played_at": played_at, "context": {"uri": ctx} if ctx else None}


def ms(iso):
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)


class FakeSpotify:
    """Honours `after` like the real endpoint: only plays strictly after the cursor."""
    history: list = []
    calls: list = []

    def __init__(self, con):
        pass

    def recently_played(self, after_ms=None):
        FakeSpotify.calls.append(after_ms)
        items = [i for i in self.history if after_ms is None or ms(i["played_at"]) > after_ms]
        return list(reversed(items))[:50]  # newest first


@pytest.fixture
def fake_sp(env, monkeypatch):
    FakeSpotify.history, FakeSpotify.calls = [], []
    monkeypatch.setattr(env.sync, "Spotify", FakeSpotify)
    return FakeSpotify


def plays(env, service=None):
    with env.db.db() as con:
        q = "SELECT service, track_id, played_at, precision FROM plays"
        rows = con.execute(q + (" WHERE service=?" if service else ""), (service,) if service else ()).fetchall()
        return [tuple(r) for r in rows]


def last_run(env, kind="plays"):
    with env.db.db() as con:
        return dict(con.execute("SELECT * FROM sync_runs WHERE kind=? ORDER BY id DESC", (kind,)).fetchone())


def test_plays_spotify_only_cursor_and_no_duplicates(env, fake_sp, monkeypatch):
    called = []
    monkeypatch.setattr(env.ytm, "headers_client", lambda con: called.append(1))
    with env.db.db() as con:
        connect_both(env.db, con, ytm=False)
    fake_sp.history = [sp_item("t1", "2026-12-12T10:00:00.500Z", "spotify:playlist:p"),
                       sp_item("t2", "2026-12-12T10:05:00Z")]
    env.jobs.scheduled_plays()
    assert len(plays(env, "spotify")) == 2
    with env.db.db() as con:
        cur1 = env.db.get(con, "spotify_played_after")
    assert cur1 == ms("2026-12-12T10:05:00Z")
    # same history again + one new song played twice
    fake_sp.history += [sp_item("t1", "2026-12-12T10:10:00Z"), sp_item("t1", "2026-12-12T10:13:00Z")]
    env.jobs.scheduled_plays()
    assert len(plays(env, "spotify")) == 4
    assert fake_sp.calls == [None, None]   # always the newest 50: Spotify lists some plays late
    # API misbehaves and returns old items: cursor must not go back, nothing is doubled
    fake_sp.history = [sp_item("t2", "2026-12-12T10:05:00Z")]
    monkeypatch.setattr(FakeSpotify, "recently_played", lambda self, after_ms=None: list(fake_sp.history))
    env.jobs.scheduled_plays()
    with env.db.db() as con:
        assert env.db.get(con, "spotify_played_after") == ms("2026-12-12T10:13:00Z")
    assert len(plays(env, "spotify")) == 4
    assert called == []  # no headers saved: YouTube history never touched
    assert last_run(env)["status"] == "ok"


def test_plays_a_play_listed_late_is_still_logged(env, fake_sp):
    """Dec 25: Spotify first listed a 5:43 play at 8:37, after newer ones could have moved a cursor past it."""
    with env.db.db() as con:
        connect_both(env.db, con, ytm=False)
    fake_sp.history = [sp_item("t2", "2026-12-12T10:05:00Z")]
    env.jobs.scheduled_plays()
    fake_sp.history = [sp_item("t1", "2026-12-12T09:00:00Z"), sp_item("t2", "2026-12-12T10:05:00Z")]
    env.jobs.scheduled_plays()
    assert sorted(r[1] for r in plays(env, "spotify")) == ["t1", "t2"]


def test_plays_one_look_at_a_time(env, fake_sp, monkeypatch):
    import fcntl
    with env.db.db() as con:
        connect_both(env.db, con, ytm=False)
    env.db.DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(env.db.DATA_DIR / "plays.lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        assert env.sync.poll_plays() is None
        assert env.jobs.scheduled_plays() == "another look is running"
    assert env.sync.poll_plays()


def test_plays_empty_spotify_keeps_cursor(env, fake_sp):
    with env.db.db() as con:
        connect_both(env.db, con, ytm=False)
        env.db.put(con, "spotify_played_after", 12345)
    env.jobs.scheduled_plays()
    with env.db.db() as con:
        assert env.db.get(con, "spotify_played_after") == 12345


class FakeHdr:
    def __init__(self, history=None, exc=None):
        self.history, self.exc = history or [], exc

    def get_history(self):
        if self.exc:
            raise self.exc
        return self.history


def yt_hist(vid, played="Today"):
    return {"videoId": vid, "title": f"V {vid}", "artists": [{"name": "B"}], "album": None,
            "duration_seconds": 100, "videoType": "MUSIC_VIDEO_TYPE_ATV", "played": played}


def test_plays_ytm_history_with_headers(env, fake_sp, monkeypatch):
    with env.db.db() as con:
        connect_both(env.db, con, spotify=False)
        env.db.put(con, "ytm_headers", {"cookie": "x"})
    hdr = FakeHdr([yt_hist("v1"), yt_hist("v2", "Yesterday"), yt_hist("v1"), {"title": "no id", "played": "Today"}])
    monkeypatch.setattr(env.ytm, "headers_client", lambda con: hdr)
    env.jobs.scheduled_plays()
    env.jobs.scheduled_plays()
    rows = plays(env, "ytm")
    assert {r[1]: r[3] for r in rows} == {"v1": "day", "v2": "day"} and len(rows) == 2
    assert rows[0][2] != rows[1][2]   # today and yesterday, each on its own day
    assert fake_sp.calls == []  # Spotify not connected: not asked


def test_plays_ytm_day_bucket_uses_app_timezone(env, fake_sp, monkeypatch):
    """The YouTube 'Today' bucket should be midnight in MUSICSYNC_TZ, not the server's local zone
    (sync.py:474 uses datetime.now(timezone.utc).astimezone(), i.e. the OS zone, UTC in Docker)."""
    monkeypatch.setenv("TZ", "UTC"); time.tzset()
    try:
        cfg = reload_config(monkeypatch, MUSICSYNC_TZ="Asia/Kolkata")
        with env.db.db() as con:
            env.db.put(con, "ytm_headers", {"cookie": "x"})
        monkeypatch.setattr(env.ytm, "headers_client", lambda con: FakeHdr([yt_hist("v1")]))
        env.sync.poll_plays()
        got = plays(env, "ytm")[0][2]
        want = datetime.now(cfg.TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        assert got == want
    finally:
        monkeypatch.delenv("TZ"); time.tzset()
        reload_config(monkeypatch, MUSICSYNC_TZ=None)


@pytest.mark.parametrize("where", ["client", "history"])
def test_plays_ytm_headers_failing_does_not_break_spotify(env, fake_sp, monkeypatch, where):
    """Expired browser headers are optional extras: the Spotify plays must still be saved, the run
    should finish 'ok' (with a note) and the job must not raise (sync.py:472-486 share one try)."""
    with env.db.db() as con:
        connect_both(env.db, con)
        env.db.put(con, "ytm_headers", {"cookie": "expired"})
    fake_sp.history = [sp_item("t1", "2026-12-12T10:00:00Z")]
    if where == "client":
        def boom(con):
            raise RuntimeError("bad headers")
        monkeypatch.setattr(env.ytm, "headers_client", boom)
    else:
        monkeypatch.setattr(env.ytm, "headers_client", lambda con: FakeHdr(exc=RuntimeError("401")))
    try:
        env.jobs.scheduled_plays()
    finally:
        assert len(plays(env, "spotify")) == 1  # the Spotify part is kept either way
    assert last_run(env)["status"] == "ok"


def test_plays_spotify_failing_does_not_block_ytm_history(env, fake_sp, monkeypatch):
    with env.db.db() as con:
        connect_both(env.db, con)
        env.db.put(con, "ytm_headers", {"cookie": "x"})

    def revoked(self, after_ms=None):
        raise RuntimeError("Spotify token revoked")
    monkeypatch.setattr(FakeSpotify, "recently_played", revoked)
    monkeypatch.setattr(env.ytm, "headers_client", lambda con: FakeHdr([yt_hist("v1")]))
    try:
        env.jobs.scheduled_plays()
    except RuntimeError:
        pass
    assert [r[1] for r in plays(env, "ytm")] == ["v1"]


def test_plays_nothing_connected(env, fake_sp):
    assert "not connected" in env.jobs.scheduled_plays()
    with env.db.db() as con:
        assert con.execute("SELECT COUNT(*) FROM sync_runs").fetchone()[0] == 0


def test_plays_youtube_oauth_only_creates_no_empty_runs(env, fake_sp):
    """With only YouTube OAuth (no Spotify, no browser headers) there is nothing to read plays from;
    every 30 minutes an empty 'plays' run row is still written (48 per day)."""
    with env.db.db() as con:
        connect_both(env.db, con, spotify=False)
    env.jobs.scheduled_plays()
    with env.db.db() as con:
        assert con.execute("SELECT COUNT(*) FROM sync_runs WHERE kind='plays'").fetchone()[0] == 0


def test_plays_headers_only_without_oauth_still_logged(env, fake_sp, monkeypatch):
    """Browser headers alone can read history, but scheduled_plays only looks at spotify_token and
    ytm_auth (jobs.py:27-28), so it skips."""
    with env.db.db() as con:
        env.db.put(con, "ytm_headers", {"cookie": "x"})
    monkeypatch.setattr(env.ytm, "headers_client", lambda con: FakeHdr([yt_hist("v1")]))
    env.jobs.scheduled_plays()
    assert [r[1] for r in plays(env, "ytm")] == ["v1"]


# --- backup ---------------------------------------------------------------------------------------
def seed_db(env):
    with env.db.db() as con:
        env.db.put(con, "hello", "world")


def test_backup_creates_0600_delete_journal_copy(env):
    seed_db(env)
    p = env.jobs.backup()
    assert p.parent == env.db.DATA_DIR / "backups"
    assert p.name == f"musicsync-{time.strftime('%Y%m%d')}.sqlite"
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    c = sqlite3.connect(p)
    assert c.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    assert c.execute("SELECT value FROM settings WHERE key='hello'").fetchone()[0] == '"world"'
    c.close()
    assert not list(p.parent.glob("*-wal")) and not list(p.parent.glob("*-shm"))


def test_backup_same_day_overwrites(env):
    seed_db(env)
    a = env.jobs.backup()
    with env.db.db() as con:
        env.db.put(con, "hello", "again")
    b = env.jobs.backup()
    assert a == b and len(list(a.parent.glob("musicsync-*.sqlite"))) == 1
    c = sqlite3.connect(b)
    assert c.execute("SELECT value FROM settings WHERE key='hello'").fetchone()[0] == '"again"'
    c.close()


def test_backup_keeps_14_newest(env):
    seed_db(env)
    out = env.db.DATA_DIR / "backups"
    out.mkdir(parents=True)
    for d in range(1, 21):
        (out / f"musicsync-202601{d:02d}.sqlite").write_text("x")
    p = env.jobs.backup()
    left = sorted(x.name for x in out.glob("musicsync-*.sqlite"))
    assert len(left) == 14 and left[-1] == p.name and left[0] == "musicsync-20260108.sqlite"


def test_backup_keep_zero_or_one_keeps_only_today(env):
    """`musicsync backup --keep 0` deletes nothing: `[:-0]` is an empty slice (jobs.py:70)."""
    seed_db(env)
    out = env.db.DATA_DIR / "backups"
    out.mkdir(parents=True)
    for d in range(1, 4):
        (out / f"musicsync-202601{d:02d}.sqlite").write_text("x")
    p = env.jobs.backup(keep=0)
    assert [x.name for x in out.glob("musicsync-*.sqlite")] == [p.name]


def test_backup_dir_from_env(env, monkeypatch, tmp_path):
    seed_db(env)
    monkeypatch.setenv("MUSICSYNC_BACKUP_DIR", str(tmp_path / "bk"))
    p = env.jobs.backup()
    assert p.parent == tmp_path / "bk" and p.exists()


def test_backup_while_wal_writer_open(env):
    seed_db(env)
    w = env.db.connect()
    w.execute("BEGIN IMMEDIATE")
    w.execute("INSERT INTO settings VALUES ('uncommitted','1')")
    try:
        p = env.jobs.backup()
    finally:
        w.rollback(); w.close()
    c = sqlite3.connect(p)
    assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert c.execute("SELECT value FROM settings WHERE key='hello'").fetchone()
    assert not c.execute("SELECT 1 FROM settings WHERE key='uncommitted'").fetchone()
    c.close()


def test_backup_includes_committed_wal_frames(env):
    seed_db(env)
    w = env.db.connect()
    w.execute("PRAGMA wal_autocheckpoint=0")
    w.execute("INSERT INTO settings VALUES ('in_wal','1')"); w.commit()
    try:
        p = env.jobs.backup()
    finally:
        w.close()
    c = sqlite3.connect(p)
    assert c.execute("SELECT 1 FROM settings WHERE key='in_wal'").fetchone()
    c.close()


def test_backup_without_database_does_not_create_empty_db(env):
    """backup() on a missing database silently creates an empty musicsync.sqlite (no schema, not 0600)
    via sqlite3.connect(db.DB_PATH) (jobs.py:61) and saves an empty 'backup'. It should refuse."""
    with pytest.raises(Exception):
        env.jobs.backup()
    assert not env.db.DB_PATH.exists()


def test_backup_never_world_readable_while_written(env, monkeypatch):
    """The copy is created with the process umask and only chmod'ed to 0600 after it is complete
    (jobs.py:62-69), so under umask 022 (Docker image) it is 0644 while the secrets are written."""
    seed_db(env)
    real_connect = sqlite3.connect
    seen = []

    class Wrap:
        def __init__(self, real, path):
            self._real, self._path = real, path
        def backup(self, target, *a, **k):
            self._real.backup(target._real, *a, **k)
            for f in (env.db.DATA_DIR / "backups").glob("musicsync-*.sqlite"):
                seen.append(stat.S_IMODE(f.stat().st_mode))
        def __getattr__(self, name):
            return getattr(self._real, name)

    monkeypatch.setattr(sqlite3, "connect", lambda path, *a, **k: Wrap(real_connect(path, *a, **k), path))
    old = os.umask(0o022)
    try:
        env.jobs.backup()
    finally:
        os.umask(old)
    assert seen and all(m & 0o077 == 0 for m in seen), [oct(m) for m in seen]


# --- migrations -----------------------------------------------------------------------------------
def test_migrate_empty_db(env):
    with env.db.db() as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == len(env.db.SCHEMA)
        names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"settings", "tracks", "plays", "sync_runs", "sync_actions"} <= names
    assert stat.S_IMODE(env.db.DB_PATH.stat().st_mode) == 0o600
    with env.db.db() as con:  # idempotent
        assert con.execute("PRAGMA user_version").fetchone()[0] == len(env.db.SCHEMA)


def test_migrate_keeps_old_rows(env):
    env.db.DATA_DIR.mkdir(parents=True)
    c = sqlite3.connect(env.db.DB_PATH)
    c.executescript(env.db.SCHEMA[0]); c.execute("PRAGMA user_version=1")
    c.execute("INSERT INTO settings VALUES ('k','1')"); c.commit(); c.close()
    with env.db.db() as con:
        assert env.db.get(con, "k") == 1


def test_wal_and_shm_files_not_world_readable(env):
    """migrate() chmods musicsync.sqlite to 0600 but its -wal/-shm files (which hold the same
    tokens) keep the umask mode (0644 under Docker's default umask) (db.py:139-142)."""
    old = os.umask(0o022)
    try:
        with env.db.db() as con:
            env.db.put(con, "spotify_token", {"refresh_token": "secret"})
            modes = {p.name: stat.S_IMODE(p.stat().st_mode) for p in env.db.DATA_DIR.glob("musicsync.sqlite*")}
    finally:
        os.umask(old)
    assert any(n.endswith("-wal") for n in modes)
    assert all(m & 0o077 == 0 for m in modes.values()), modes


def test_migrate_settings_moves_browser_headers(env):
    with env.db.db() as con:
        env.db.put(con, "ytm_auth", {"kind": "browser", "headers": {"cookie": "c"}})
        env.db.put(con, "ytm_check", {"ok": True})
        env.ytm.migrate_settings(con)
        assert env.db.get(con, "ytm_headers") == {"cookie": "c"}
        assert env.db.get(con, "ytm_auth") is None and env.db.get(con, "ytm_check") is None
        env.ytm.migrate_settings(con)  # second start: nothing changes
        assert env.db.get(con, "ytm_headers") == {"cookie": "c"}


def test_migrate_settings_leaves_oauth_alone(env):
    with env.db.db() as con:
        oauth = {"kind": "oauth", "token": {"access_token": "a"}}
        env.db.put(con, "ytm_auth", oauth)
        env.ytm.migrate_settings(con)
        assert env.db.get(con, "ytm_auth") == oauth and env.db.get(con, "ytm_headers") is None


# --- CLI ------------------------------------------------------------------------------------------
@pytest.fixture
def cli(env, monkeypatch):
    from musicsync import cli as c
    importlib.reload(c)
    calls = []
    monkeypatch.setattr(env.jobs, "run_locked", lambda fn, *a: calls.append(("locked", fn.__name__, a)) or 5)
    monkeypatch.setattr(env.jobs, "scheduled_sync", lambda force=False: calls.append(("sync", force)) or "s")
    monkeypatch.setattr(env.jobs, "scheduled_plays", lambda: calls.append(("plays",)) or "p")
    monkeypatch.setattr(env.jobs, "backup", lambda keep=14: calls.append(("backup", keep)) or "b")
    monkeypatch.setattr(env.jobs, "connected", lambda con: (True, True))   # a dry run needs both connected
    return c, calls


def test_cli_sync_variants(cli, capsys):
    c, calls = cli
    assert c.main(["sync"]) == 0
    assert c.main(["sync", "--force"]) == 0
    assert c.main(["sync", "--dry-run"]) == 0
    assert calls == [("sync", False), ("sync", True), ("locked", "run_sync", (True,))]
    assert capsys.readouterr().out.splitlines() == ["s", "s", "run 5 done"]


def test_cli_plays_and_backup(cli, capsys):
    c, calls = cli
    assert c.main(["plays"]) == 0 and c.main(["backup"]) == 0 and c.main(["backup", "--keep", "3"]) == 0
    assert calls == [("plays",), ("backup", 14), ("backup", 3)]


def test_cli_serve(cli, monkeypatch):
    c, _ = cli
    import uvicorn
    got = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: got.update(app=app, **kw))
    assert c.main(["serve", "--port", "9000"]) == 0
    assert got["app"] == "musicsync.web:app" and got["port"] == 9000 and got["host"] == "127.0.0.1"


def test_cli_bad_args(cli):
    c, _ = cli
    for argv in ([], ["nope"], ["backup", "--keep", "x"], ["sync", "--bogus"]):
        with pytest.raises(SystemExit) as e:
            c.main(argv)
        assert e.value.code == 2


def test_cli_dry_run_when_not_connected_does_not_crash(env, capsys):
    """`musicsync sync --dry-run` skips the 'connected?' check (cli.py:28-30), so with nothing
    connected it raises SpotifyError with a traceback and stores an error run."""
    from musicsync import cli as c
    importlib.reload(c)
    assert c.main(["sync", "--dry-run"]) == 0
    assert "not connected" in capsys.readouterr().out


def test_cli_busy_sync_exit_code(cli, monkeypatch, capsys):
    """When another sync holds the lock the CLI prints a message; exit code stays 0 (documented)."""
    c, _ = cli
    import musicsync.jobs as j
    monkeypatch.setattr(j, "run_locked", lambda fn, *a: None)
    assert c.main(["sync", "--dry-run"]) == 0
    assert "another sync is running" in capsys.readouterr().out


# --- config ---------------------------------------------------------------------------------------
def test_secret_key_persists_with_0600(env):
    k1 = env.config.secret_key()
    k2 = env.config.secret_key()
    assert k1 == k2 and len(k1) >= 48
    p = env.db.DATA_DIR / "secret.key"
    assert stat.S_IMODE(p.stat().st_mode) == 0o600


def test_secret_key_env_wins(env, monkeypatch):
    monkeypatch.setenv("MUSICSYNC_SECRET_KEY", " abc ")
    assert env.config.secret_key() == b"abc"
    assert not (env.db.DATA_DIR / "secret.key").exists()


def test_secret_key_empty_file_is_not_used(env):
    """An empty secret.key (crash mid-write, disk full) makes secret_key() return b'' and the
    sign-in cookie is then derived from the password alone (config.py:41-45)."""
    env.db.DATA_DIR.mkdir(parents=True)
    (env.db.DATA_DIR / "secret.key").write_text("")
    assert len(env.config.secret_key()) >= 32


def test_base_url_derivations(monkeypatch):
    try:
        cfg = reload_config(monkeypatch, MUSICSYNC_BASE_URL="https://music.example.com/")
        assert cfg.BASE_URL == "https://music.example.com"
        assert cfg.SPOTIFY_REDIRECT == "https://music.example.com/auth/spotify/callback"
        assert cfg.SECURE_COOKIES is True
        cfg = reload_config(monkeypatch, MUSICSYNC_BASE_URL=None)
        assert cfg.BASE_URL == "http://127.0.0.1:8821" and cfg.SECURE_COOKIES is False
    finally:
        reload_config(monkeypatch, MUSICSYNC_BASE_URL=None)


def test_scheduler_flag(monkeypatch):
    try:
        for v, want in (("0", False), ("off", False), ("False", False), ("1", True), ("", True)):
            assert reload_config(monkeypatch, MUSICSYNC_SCHEDULER=v).SCHEDULER is want, v
    finally:
        reload_config(monkeypatch, MUSICSYNC_SCHEDULER=None)
