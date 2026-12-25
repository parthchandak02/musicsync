"""Everything instance-specific comes from the environment (see .env.example)."""
from __future__ import annotations

import os
import secrets
from pathlib import Path
from zoneinfo import ZoneInfo

from . import db


def _env(name, default=""):
    """An empty value means the default."""
    return (os.environ.get(name) or "").strip() or default


# Public address people open, e.g. https://music.example.com. Spotify's redirect URI is built from it.
BASE_URL = _env("MUSICSYNC_BASE_URL", "http://127.0.0.1:8821").rstrip("/")


def _own_zone() -> str:
    """This computer's time zone (Linux and macOS keep a link to it), else UTC."""
    for name in (os.environ.get("TZ", "").lstrip(":"), os.path.realpath("/etc/localtime").partition("zoneinfo/")[2]):
        try:
            if name and ZoneInfo(name):
                return name
        except (ValueError, OSError, KeyError):   # KeyError: ZoneInfoNotFoundError
            continue
    return "UTC"


TZ_NAME = _env("MUSICSYNC_TZ") or _own_zone()
TZ = ZoneInfo(TZ_NAME)
# Daily sync time in MUSICSYNC_TZ, HH:MM.
SYNC_AT = _env("MUSICSYNC_SYNC_AT", "04:00")


def _check_time(v: str) -> str:
    h, sep, m = v.partition(":")
    if not (sep and h.isdigit() and m.isdigit() and len(m) == 2 and 0 <= int(h) < 24 and 0 <= int(m) < 60):
        raise ValueError(f"MUSICSYNC_SYNC_AT must be HH:MM (24-hour), got {v!r}")
    return f"{int(h):02d}:{m}"


SYNC_AT = _check_time(SYNC_AT)
# Run the daily sync and the plays log inside the web process. Turn off if cron/systemd timers run
# `musicsync sync` and `musicsync plays` instead.
SCHEDULER = _env("MUSICSYNC_SCHEDULER", "1").lower() not in ("0", "false", "no", "off")
# "password": the app shows its own sign-in page (needs MUSICSYNC_PASSWORD).
# "proxy": a reverse proxy in front already asks for a password; the app trusts every request.
AUTH = _env("MUSICSYNC_AUTH", "password")
PASSWORD = _env("MUSICSYNC_PASSWORD")
# Extra script origins for the Content-Security-Policy, e.g. a CDN's analytics beacon (space separated).
EXTRA_SCRIPT_SRC = _env("MUSICSYNC_EXTRA_SCRIPT_SRC")
SPOTIFY_REDIRECT = f"{BASE_URL}/auth/spotify/callback"
# The Claude connector at <BASE_URL>/mcp (OAuth sign-in with the same password). 0 turns it off.
MCP = _env("MUSICSYNC_MCP", "1").lower() not in ("0", "false", "no", "off")
MCP_URL = f"{BASE_URL}/mcp"
SECURE_COOKIES = BASE_URL.startswith("https://")


def secret_key() -> bytes:
    """MUSICSYNC_SECRET_KEY, else one generated on first start and kept in the data folder."""
    k = _env("MUSICSYNC_SECRET_KEY")
    if k:
        return k.encode()
    path = Path(db.DATA_DIR) / "secret.key"
    key = path.read_text().strip() if path.exists() else ""
    if len(key) < 32:   # missing, or an empty/partial file from a crash: make a new one
        db.DATA_DIR.mkdir(parents=True, exist_ok=True)
        key = secrets.token_urlsafe(48)
        tmp = path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(key)
        os.replace(tmp, path)
    return key.encode()


def sync_time_label() -> str:
    h, m = (int(x) for x in SYNC_AT.split(":"))
    from datetime import datetime
    d = datetime.now(TZ).replace(hour=h, minute=m)
    return f"{d.strftime('%-I:%M %p')} {d.tzname()}"
