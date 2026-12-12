"""Running syncs one at a time, and the built-in daily schedule."""
from __future__ import annotations

import fcntl
import logging
import threading
import time
from datetime import datetime, timedelta

from . import config, db, sync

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
        if not any(connected(con)):
            return "not connected yet; skipping"
    return f"run {sync.poll_plays()} done"


def backup(dest=None, keep=14):
    import os
    import sqlite3
    from pathlib import Path
    out = Path(dest or os.environ.get("MUSICSYNC_BACKUP_DIR") or db.DATA_DIR / "backups")
    out.mkdir(parents=True, exist_ok=True)
    dst = out / f"musicsync-{time.strftime('%Y%m%d')}.sqlite"
    src = sqlite3.connect(db.DB_PATH)
    d = sqlite3.connect(dst)
    src.backup(d)
    # Plain rollback-journal copy: a later reader (another backup tool) then leaves no -wal/-shm files
    # behind that it owns, which would lock this app out of its own backup.
    d.execute("PRAGMA journal_mode=DELETE")
    d.close()
    src.close()
    dst.chmod(0o600)
    for old in sorted(out.glob("musicsync-*.sqlite"))[:-keep]:
        old.unlink()
    return dst


def next_sync_at(now: datetime) -> datetime:
    h, m = (int(x) for x in config.SYNC_AT.split(":"))
    t = now.replace(hour=h, minute=m, second=0, microsecond=0)
    return t if t > now else t + timedelta(days=1)


def _loop():
    next_sync = next_sync_at(datetime.now(config.TZ))
    next_plays = time.time() + 60
    while True:
        try:
            if time.time() >= next_plays:
                next_plays = time.time() + 30 * 60
                log.info("plays: %s", scheduled_plays())
            if datetime.now(config.TZ) >= next_sync:
                next_sync = next_sync_at(datetime.now(config.TZ) + timedelta(minutes=1))
                with db.db() as con:
                    ready = all(connected(con))
                if ready:
                    log.info("backup: %s", backup())
                log.info("sync: %s", scheduled_sync())
        except Exception:  # noqa: BLE001 - keep the schedule alive; the run row has the error
            log.exception("scheduled job failed")
        time.sleep(30)


def start_scheduler():
    threading.Thread(target=_loop, name="musicsync-scheduler", daemon=True).start()
