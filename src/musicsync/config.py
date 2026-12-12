"""Everything instance-specific comes from the environment (see .env.example)."""
from __future__ import annotations

import os
import secrets
from pathlib import Path
from zoneinfo import ZoneInfo

from . import db


def _env(name, default=""):
    return os.environ.get(name, default).strip()


# Public address people open, e.g. https://music.example.com. Spotify's redirect URI is built from it.
BASE_URL = _env("MUSICSYNC_BASE_URL", "http://127.0.0.1:8821").rstrip("/")
TZ_NAME = _env("MUSICSYNC_TZ", "UTC")
TZ = ZoneInfo(TZ_NAME)
# Daily sync time in MUSICSYNC_TZ, HH:MM.
SYNC_AT = _env("MUSICSYNC_SYNC_AT", "04:00")
# Run the daily sync and the plays log inside the web process. Turn off if cron/systemd timers run
# `musicsync sync` and `musicsync plays` instead.
SCHEDULER = _env("MUSICSYNC_SCHEDULER", "1") not in ("0", "false", "no", "off")
# "password": the app shows its own sign-in page (needs MUSICSYNC_PASSWORD).
# "proxy": a reverse proxy in front already asks for a password; the app trusts every request.
AUTH = _env("MUSICSYNC_AUTH", "password")
PASSWORD = _env("MUSICSYNC_PASSWORD")
# Extra script origins for the Content-Security-Policy, e.g. a CDN's analytics beacon (space separated).
EXTRA_SCRIPT_SRC = _env("MUSICSYNC_EXTRA_SCRIPT_SRC")
SPOTIFY_REDIRECT = f"{BASE_URL}/auth/spotify/callback"
SECURE_COOKIES = BASE_URL.startswith("https://")


def secret_key() -> bytes:
    """MUSICSYNC_SECRET_KEY, else one generated on first start and kept in the data folder."""
    k = _env("MUSICSYNC_SECRET_KEY")
    if k:
        return k.encode()
    path = Path(db.DATA_DIR) / "secret.key"
    if not path.exists():
        db.DATA_DIR.mkdir(parents=True, exist_ok=True)
        path.write_text(secrets.token_urlsafe(48))
        path.chmod(0o600)
    return path.read_text().strip().encode()


def sync_time_label() -> str:
    h, m = (int(x) for x in SYNC_AT.split(":"))
    from datetime import datetime
    d = datetime.now(TZ).replace(hour=h, minute=m)
    return f"{d.strftime('%-I:%M %p')} {d.tzname()}"
