"""musicsync serve | sync [--dry-run] [--force] | plays | catchup | relay | backup"""
from __future__ import annotations

import argparse
import sys


def _ready(port: int) -> bool:
    """Start with nothing configured: the address is this computer, and the password is made up once and
    kept in the data folder. Both are read by config.py, which is imported after this. True when the
    address was not chosen: someone is trying it on their own computer."""
    import os
    import secrets
    os.environ.setdefault("MUSICSYNC_BASE_URL", "")
    local = not os.environ["MUSICSYNC_BASE_URL"].strip()
    if local:
        os.environ["MUSICSYNC_BASE_URL"] = f"http://127.0.0.1:{port}"
    url = os.environ["MUSICSYNC_BASE_URL"].strip()
    note = ""
    if (os.environ.get("MUSICSYNC_AUTH") or "password").strip() == "password" and not (os.environ.get("MUSICSYNC_PASSWORD") or "").strip():
        from . import db
        path = db.DATA_DIR / "password.txt"
        word = path.read_text().strip() if path.exists() else ""
        if len(word) < 12:
            db.DATA_DIR.mkdir(parents=True, exist_ok=True)
            word = "-".join("".join(secrets.choice("abcdefghjkmnpqrstuvwxyz23456789") for _ in range(5)) for _ in range(3))
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(word + "\n")
            note = f"  Password  {word}\n            (kept in {path})\n"
        else:
            note = f"  Password  in {path}\n"
        os.environ["MUSICSYNC_PASSWORD"] = word
    print(f"\n  Music sync\n  Open      {url}\n{note}  It syncs while this runs. Ctrl+C stops it.\n", flush=True)
    return local


def _open_browser(url: str) -> None:
    """Once the server is up. Only on a computer with a screen."""
    import os
    import threading
    import webbrowser
    if sys.platform == "darwin" or os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        t = threading.Timer(1.5, webbrowser.open, [url])
        t.daemon = True
        t.start()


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
    sub.add_parser("catchup", help="sync now if songs wait for Spotify and its search quota is open again (every 30 minutes)")
    r = sub.add_parser("relay", help="check the home relay and keep its sign-in fresh (every 10 minutes)")
    r.add_argument("--signin", action="store_true", help="open the sign-in window on the relay computer")
    b = sub.add_parser("backup", help="copy the database to the backup folder")
    b.add_argument("--keep", type=int, default=14)
    a = p.parse_args(argv)

    if a.cmd == "serve":
        import uvicorn
        by_hand = _ready(a.port) and sys.stdout.isatty()
        if by_hand:
            _open_browser(f"http://127.0.0.1:{a.port}")
        # in a terminal the password stays in view; as a service every request is logged
        uvicorn.run("musicsync.web:app", host=a.host, port=a.port, proxy_headers=True, forwarded_allow_ips="*",
                    log_level="warning" if by_hand else "info")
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
    elif a.cmd == "catchup":
        print(jobs.scheduled_catchup())
    elif a.cmd == "relay":
        from . import db, relay
        if not relay.configured():
            print("no relay configured")
            return 0
        with db.db() as con:
            if a.signin:
                print(relay.start_signin(con))
                return 0
            st = relay.keepalive(con)
        print("online" if st.get("online") else f"offline: {st.get('error')}", f"sign-in: {st.get('signin')}")
    elif a.cmd == "backup":
        print(jobs.backup(keep=a.keep))
    return 0


if __name__ == "__main__":
    sys.exit(main())
