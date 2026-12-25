"""SQLite storage. Everything the app knows lives in one file: settings, tokens, the track
catalogue, matches between services, playlist snapshots, likes with history, plays and sync runs.

History is kept from day one so the stats page can be built on it later."""
from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

def _default_dir() -> Path:
    """<checkout>/data when run from the source folder; else a folder in the person's home (an installed
    copy lives in a cache that updates throw away)."""
    root = Path(__file__).resolve().parents[2]
    if (root / "pyproject.toml").exists():
        return root / "data"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "musicsync"


DATA_DIR = Path(os.environ["MUSICSYNC_DATA_DIR"]) if os.environ.get("MUSICSYNC_DATA_DIR") else _default_dir()
DB_PATH = DATA_DIR / "musicsync.sqlite"

SCHEMA = [
    # v1
    """
    CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);

    -- one row per track per service; key is (service, service_id)
    CREATE TABLE tracks (
        id INTEGER PRIMARY KEY,
        service TEXT NOT NULL CHECK (service IN ('spotify','ytm')),
        service_id TEXT NOT NULL,
        title TEXT NOT NULL,
        artists TEXT NOT NULL,          -- JSON list of names
        album TEXT,
        duration_ms INTEGER,
        isrc TEXT,
        extra TEXT,                     -- JSON, anything else worth keeping (popularity, explicit, art)
        first_seen REAL NOT NULL,
        UNIQUE (service, service_id)
    );

    -- spotify track <-> ytm video
    CREATE TABLE track_matches (
        spotify_id TEXT,
        ytm_id TEXT,
        confidence REAL NOT NULL,
        method TEXT NOT NULL,           -- search | isrc | manual
        status TEXT NOT NULL,           -- ok | review | none | rejected
        from_service TEXT NOT NULL,     -- which side we searched from
        source_id TEXT NOT NULL,        -- id on that side
        candidates TEXT,                -- JSON of top candidates, for review
        updated REAL NOT NULL,
        PRIMARY KEY (from_service, source_id)
    );

    CREATE TABLE playlists (
        service TEXT NOT NULL,
        service_id TEXT NOT NULL,
        name TEXT NOT NULL,
        owned INTEGER NOT NULL DEFAULT 1,
        track_count INTEGER,
        last_seen REAL NOT NULL,
        PRIMARY KEY (service, service_id)
    );

    -- spotify playlist <-> ytm playlist
    CREATE TABLE playlist_links (
        spotify_id TEXT NOT NULL UNIQUE,
        ytm_id TEXT NOT NULL UNIQUE,
        name TEXT NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1,
        created REAL NOT NULL
    );

    CREATE TABLE playlist_snapshots (
        id INTEGER PRIMARY KEY,
        service TEXT NOT NULL,
        playlist_id TEXT NOT NULL,
        taken REAL NOT NULL,
        items TEXT NOT NULL             -- JSON list of track ids in order
    );
    CREATE INDEX playlist_snapshots_pl ON playlist_snapshots (service, playlist_id, taken);

    -- likes with history: removed_at is set when a like disappears
    CREATE TABLE likes (
        service TEXT NOT NULL,
        track_id TEXT NOT NULL,
        first_seen REAL NOT NULL,
        liked_at REAL,                  -- when the service says it was liked, if it says
        removed_at REAL,
        by_sync INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (service, track_id)
    );

    CREATE TABLE plays (
        service TEXT NOT NULL,
        track_id TEXT NOT NULL,
        played_at REAL NOT NULL,        -- exact on spotify; day bucket on ytm
        precision TEXT NOT NULL,        -- exact | day
        context TEXT,
        PRIMARY KEY (service, track_id, played_at)
    );

    CREATE TABLE sync_runs (
        id INTEGER PRIMARY KEY,
        kind TEXT NOT NULL,             -- sync | plays
        dry_run INTEGER NOT NULL,
        started REAL NOT NULL,
        finished REAL,
        status TEXT NOT NULL,           -- running | ok | error
        summary TEXT,                   -- JSON counts
        error TEXT
    );

    CREATE TABLE sync_actions (
        id INTEGER PRIMARY KEY,
        run_id INTEGER NOT NULL REFERENCES sync_runs(id),
        action TEXT NOT NULL,           -- like | playlist_add | playlist_create | review | skip
        service TEXT NOT NULL,          -- service changed
        target TEXT,                    -- playlist id or 'likes'
        track_id TEXT,
        detail TEXT,
        done INTEGER NOT NULL           -- 1 applied, 0 dry-run / not applied
    );
    CREATE INDEX sync_actions_run ON sync_actions (run_id);
    """,
    # v2: the Claude connector (OAuth for /mcp), and songs you took out of a paired playlist
    """
    -- apps allowed to use /mcp: registered (DCR) or known by their metadata URL (CIMD)
    CREATE TABLE oauth_clients (
        client_id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,             -- dcr | cimd
        name TEXT,
        redirect_uris TEXT NOT NULL,    -- JSON list
        created REAL NOT NULL,
        fetched REAL,                   -- cimd: when the metadata document was read
        last_used REAL
    );

    -- only hashes of codes and tokens are stored
    CREATE TABLE oauth_codes (
        code_hash TEXT PRIMARY KEY,
        client_id TEXT NOT NULL,
        redirect_uri TEXT NOT NULL,
        challenge TEXT NOT NULL,
        scope TEXT,
        resource TEXT NOT NULL,
        expires REAL NOT NULL
    );

    CREATE TABLE oauth_tokens (
        token_hash TEXT PRIMARY KEY,
        kind TEXT NOT NULL,             -- access | refresh
        grant_id TEXT NOT NULL,         -- one sign-in; refresh tokens rotate within it
        client_id TEXT NOT NULL,
        scope TEXT,
        resource TEXT NOT NULL,
        generation TEXT NOT NULL,       -- tied to the password and the revoke-all counter
        created REAL NOT NULL,
        expires REAL NOT NULL,
        last_used REAL
    );
    CREATE INDEX oauth_tokens_grant ON oauth_tokens (grant_id);

    -- a song taken out of a playlist (through the connector): the daily sync never adds it back
    CREATE TABLE kept_out (
        service TEXT NOT NULL,
        playlist_id TEXT NOT NULL,
        track_id TEXT NOT NULL,
        at REAL NOT NULL,
        PRIMARY KEY (service, playlist_id, track_id)
    );
    """,
    # v3: each approval of a connected app, shown on Setup (when, from where); codes carry it
    """
    CREATE TABLE oauth_grants (
        grant_id TEXT PRIMARY KEY,
        client_id TEXT NOT NULL,
        approved_at REAL NOT NULL,
        ip TEXT,
        user_agent TEXT
    );
    ALTER TABLE oauth_codes ADD COLUMN grant_id TEXT;
    INSERT INTO oauth_grants (grant_id, client_id, approved_at)
        SELECT grant_id, client_id, MIN(created) FROM oauth_tokens GROUP BY grant_id;
    """,
    # v4: songs read back from this database were stored with "extra" JSON-encoded once more each
    # time, doubling its size every sync (one row reached 537 MB). Undo every layer.
    r"""
    UPDATE tracks SET extra=trim(replace(extra, '\', ''), '"') WHERE extra LIKE '"%';
    UPDATE tracks SET extra=NULL WHERE extra IS NOT NULL AND NOT json_valid(extra);
    """,
]


def connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    return con


def migrate(con: sqlite3.Connection) -> None:
    version = con.execute("PRAGMA user_version").fetchone()[0]
    for i, script in enumerate(SCHEMA[version:], start=version + 1):
        con.executescript(script)
        con.execute(f"PRAGMA user_version={i}")
    con.commit()
    for p in (DB_PATH, Path(f"{DB_PATH}-wal"), Path(f"{DB_PATH}-shm")):
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass


@contextmanager
def db():
    con = connect()
    migrate(con)
    try:
        yield con
        con.commit()
    finally:
        con.close()


# settings (secrets live here too; the file is 0600 and owned by the service user)
def get(con, key, default=None):
    row = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def put(con, key, value) -> None:
    con.execute("INSERT INTO settings (key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value)))
    con.commit()


def delete(con, key) -> None:
    con.execute("DELETE FROM settings WHERE key=?", (key,))
    con.commit()


def now() -> float:
    return time.time()


def uniq(names) -> list[str]:
    """Artists without repeats, first spelling and order kept ("A, B, B, B" -> "A, B")."""
    seen, out = set(), []
    for n in names or []:
        k = (n or "").strip().casefold()
        if k and k not in seen:
            seen.add(k)
            out.append(n.strip())
    return out


def upsert_track(con, service, t: dict) -> None:
    con.execute(
        """INSERT INTO tracks (service, service_id, title, artists, album, duration_ms, isrc, extra, first_seen)
           VALUES (?,?,?,?,?,?,?,?,?)
           ON CONFLICT(service, service_id) DO UPDATE SET title=excluded.title, artists=excluded.artists,
             album=COALESCE(excluded.album, album), duration_ms=COALESCE(excluded.duration_ms, duration_ms),
             isrc=COALESCE(excluded.isrc, isrc), extra=COALESCE(excluded.extra, extra)""",
        (service, t["id"], t["title"], json.dumps(uniq(t["artists"])), t.get("album"), t.get("duration_ms"),
         t.get("isrc"), json.dumps(t["extra"]) if t.get("extra") else None, now()),
    )


def track(con, service, service_id):
    r = con.execute("SELECT * FROM tracks WHERE service=? AND service_id=?", (service, service_id)).fetchone()
    if not r:
        return None
    d = dict(r)
    d["artists"] = uniq(json.loads(d["artists"]))
    d["extra"] = json.loads(d["extra"]) if d["extra"] else {}   # the same shape upsert_track takes
    d["id"] = d["service_id"]
    return d
