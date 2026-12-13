"""musicsync serve | sync [--dry-run] [--force] | plays | backup"""
from __future__ import annotations

import argparse
import sys


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="musicsync")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="run the web app (and the built-in schedule)")
    s.add_argument("--port", type=int, default=8821)
    s.add_argument("--host", default="127.0.0.1")
    y = sub.add_parser("sync", help="sync now")
    y.add_argument("--dry-run", action="store_true", help="only record what would change")
    y.add_argument("--force", action="store_true", help="run even before the first sync was started from the page")
    sub.add_parser("plays", help="log recently played songs")
    sub.add_parser("relay", help="check the home relay and keep the browser sign-in fresh (every 10 minutes)")
    b = sub.add_parser("backup", help="copy the database to the backup folder")
    b.add_argument("--keep", type=int, default=14)
    a = p.parse_args(argv)

    if a.cmd == "serve":
        import uvicorn
        uvicorn.run("musicsync.web:app", host=a.host, port=a.port, proxy_headers=True, forwarded_allow_ips="*")
        return 0
    from . import jobs, sync
    if a.cmd == "sync":
        if a.dry_run:
            from . import db
            with db.db() as con:
                if not all(jobs.connected(con)):
                    print("not connected yet; skipping")
                    return 0
            rid = jobs.run_locked(sync.run_sync, True)
            print("another sync is running" if rid is None else f"run {rid} done")
        else:
            print(jobs.scheduled_sync(force=a.force))
    elif a.cmd == "plays":
        print(jobs.scheduled_plays())
    elif a.cmd == "relay":
        from . import db, relay
        if not relay.configured():
            print("no relay configured")
            return 0
        with db.db() as con:
            st = relay.keepalive(con)
        print("online" if st.get("online") else f"offline: {st.get('error')}",
              f"keepalive: {st.get('keepalive_error') or ('ok' if st.get('keepalive_at') else 'no sign-in')}")
    elif a.cmd == "backup":
        print(jobs.backup(keep=a.keep))
    return 0


if __name__ == "__main__":
    sys.exit(main())
