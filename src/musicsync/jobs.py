"""Running syncs one at a time, and the built-in daily schedule."""
from __future__ import annotations

import fcntl
import logging
import threading
import time
from datetime import datetime, timedelta

from . import config, db, relay, sync

log = logging.getLogger("musicsync")
LOCK = db.DATA_DIR / "sync.lock"


def run_locked(fn, *a):
    """Run fn unless another sync holds the lock (from the page, the timer or the CLI). None if busy."""
    db.DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOCK, "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        return fn(*a)


def connected(con) -> tuple[bool, bool]:
    return bool(db.get(con, "spotify_token")), bool(db.get(con, "ytm_auth"))


def plays_sources(con) -> bool:
    """Plays come from Spotify, and from YouTube Music only with the optional headers."""
    return bool(db.get(con, "spotify_token")) or bool(db.get(con, "ytm_headers"))


def first_sync_done(con) -> bool:
    return bool(con.execute("SELECT 1 FROM sync_runs WHERE kind='sync' AND dry_run=0 AND status='ok'").fetchone())


def scheduled_sync(force=False) -> str:
    with db.db() as con:
        sp, yt = connected(con)
        if not (sp and yt):
            return "not connected yet; skipping"
        if not force and not first_sync_done(con):
            return "waiting for the first sync to be started from the page; skipping"
    rid = run_locked(sync.run_sync, False)
    return "another sync is running" if rid is None else f"run {rid} done"


def scheduled_plays() -> str:
    with db.db() as con:
        if not plays_sources(con):
            return "not connected yet; skipping"
    rid = sync.poll_plays()
    return "another look is running" if rid is None else f"run {rid} done"


def scheduled_catchup() -> str:
    with db.db() as con:
        db.put(con, "catchup_checked_at", time.time())   # Home's estimate knows the check is running
    why = catchup_due()
    if not why:
        return "nothing to catch up"
    rid = run_locked(sync.run_sync, False)
    return f"catch-up sync ({why}): " + ("another sync is running" if rid is None else f"run {rid} done")


CATCHUP_GAP = 3 * 3600   # at most one catch-up sync this often


def catchup_due(now: float | None = None) -> str | None:
    """Songs wait for a Spotify lookup and Spotify's search quota is open again: sync now instead of
    waiting for the daily run (checked every 30 minutes)."""
    now = now or time.time()
    with db.db() as con:
        if not all(connected(con)) or not first_sync_done(con):
            return None
        if (db.get(con, "spotify_search_wait") or 0) > now:
            return None
        last = con.execute("SELECT started, status, summary FROM sync_runs WHERE kind='sync' AND dry_run=0 "
                           "ORDER BY id DESC LIMIT 1").fetchone()
        if not last or last["status"] == "running" or now - last["started"] < CATCHUP_GAP:
            return None
        import json
        left = json.loads(last["summary"] or "{}").get("spotify_to_search", 0)
        nxt = next_sync_at(datetime.now(config.TZ)).timestamp()
        if not left or nxt - now < CATCHUP_GAP:   # the daily run is close anyway
            return None
        return f"{left} songs wait for Spotify"


def backup(dest=None, keep=14):
    import os
    import sqlite3
    from pathlib import Path
    if not Path(db.DB_PATH).exists():
        raise FileNotFoundError(f"no database at {db.DB_PATH} yet; nothing to back up")
    keep = max(1, keep)
    out = Path(dest or os.environ.get("MUSICSYNC_BACKUP_DIR") or db.DATA_DIR / "backups")
    out.mkdir(parents=True, exist_ok=True)
    dst = out / f"musicsync-{time.strftime('%Y%m%d')}.sqlite"
    old_mask = os.umask(0o077)   # the copy holds tokens: never readable by others, not even briefly
    try:
        src = sqlite3.connect(f"file:{db.DB_PATH}?mode=ro", uri=True)
        d = sqlite3.connect(dst)
        src.backup(d)
        # Plain rollback-journal copy: a later reader (another backup tool) then leaves no -wal/-shm
        # files behind that it owns, which would lock this app out of its own backup.
        d.execute("PRAGMA journal_mode=DELETE")
        d.close()
        src.close()
    finally:
        os.umask(old_mask)
    dst.chmod(0o600)
    dated = sorted(p for p in out.glob("musicsync-*.sqlite") if p.stem[10:].isdigit())
    for old in dated[:-keep]:
        old.unlink()
    return dst


def next_sync_at(now: datetime) -> datetime:
    h, m = (int(x) for x in config.SYNC_AT.split(":"))
    t = now.replace(hour=h, minute=m, second=0, microsecond=0)
    return t if t > now else t + timedelta(days=1)


def _loop():
    next_sync = next_sync_at(datetime.now(config.TZ))
    next_plays = time.time() + 60
    next_keep = time.time() + 20
    while True:
        try:
            if time.time() >= next_keep:
                next_keep = time.time() + relay.KEEPALIVE_EVERY
                if relay.configured():
                    with db.db() as con:
                        relay.keepalive(con)
            if time.time() >= next_plays:
                next_plays = time.time() + 30 * 60
                log.info("plays: %s", scheduled_plays())
                log.info("catch-up: %s", scheduled_catchup())
            if datetime.now(config.TZ) >= next_sync:
                next_sync = next_sync_at(datetime.now(config.TZ) + timedelta(minutes=1))
                with db.db() as con:
                    ready = all(connected(con))
                if ready:
                    try:
                        log.info("backup: %s", backup())
                    except Exception:  # noqa: BLE001 - a failed backup must not cost the day's sync
                        log.exception("backup failed")
                log.info("sync: %s", scheduled_sync())
        except Exception:  # noqa: BLE001 - keep the schedule alive; the run row has the error
            log.exception("scheduled job failed")
        time.sleep(30)


def start_scheduler():
    threading.Thread(target=_loop, name="musicsync-scheduler", daemon=True).start()
