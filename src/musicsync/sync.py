"""The daily sync. Add-only: nothing is ever removed or unliked on either service.

Likes: a song liked on one side is liked on the other, unless it was liked there before and
later un-liked (that removal is respected). Playlists: every playlist you own is mirrored by name
(created on the other side if missing, private); songs are added both ways, again skipping
songs that used to be in the other copy and were taken out. Uncertain matches wait in the
review list. Every run is logged with each action; dry runs log what would happen."""
from __future__ import annotations

import json
import traceback

from . import db, matching
from .spotify import Spotify
from .ytm import YTM

MAX_SEARCHES = 700     # new song lookups per run; the rest continue tomorrow
MAX_WRITES = 1500      # safety cap on changes per run


class Budget(Exception):
    pass


class Run:
    def __init__(self, con, dry_run: bool, kind="sync"):
        self.con, self.dry = con, dry_run
        cur = con.execute("INSERT INTO sync_runs (kind, dry_run, started, status) VALUES (?,?,?, 'running')",
                          (kind, int(dry_run), db.now()))
        con.commit()
        self.id = cur.lastrowid
        self.counts: dict[str, int] = {}
        self.searches = 0
        self.writes = 0
        self.notes: list[str] = []

    def count(self, key, n=1):
        self.counts[key] = self.counts.get(key, 0) + n

    def action(self, action, service, target, track_id, detail="", done=False):
        self.con.execute("INSERT INTO sync_actions (run_id, action, service, target, track_id, detail, done) VALUES (?,?,?,?,?,?,?)",
                         (self.id, action, service, target, track_id, detail, int(done)))

    def finish(self, status, error=None):
        self.con.execute("UPDATE sync_runs SET finished=?, status=?, summary=?, error=? WHERE id=?",
                         (db.now(), status, json.dumps({**self.counts, "notes": self.notes}), error, self.id))
        self.con.commit()


def _match(run: Run, from_service, src, sp, ytm):
    if not matching.cached(run.con, from_service, src["id"]) and not matching.known_pair(run.con, from_service, src["id"]):
        if run.searches >= MAX_SEARCHES:
            raise Budget()
        run.searches += 1
    other, status = matching.find(run.con, from_service, src, sp, ytm)
    run.con.commit()
    return other, status


def _write_ok(run: Run, n=1) -> bool:
    if run.writes + n > MAX_WRITES:
        if "write cap reached" not in run.notes:
            run.notes.append("write cap reached")
        return False
    run.writes += n
    return True


# ---------------------------------------------------------------------------------------------
def record_likes(con, service, tracks: list[dict], liked_at: dict | None = None) -> set[str]:
    now = db.now()
    ids = set()
    for t in tracks:
        db.upsert_track(con, service, t)
        ids.add(t["id"])
        con.execute("""INSERT INTO likes (service, track_id, first_seen, liked_at) VALUES (?,?,?,?)
                       ON CONFLICT(service, track_id) DO UPDATE SET removed_at=NULL""",
                    (service, t["id"], now, (liked_at or {}).get(t["id"])))
    for r in con.execute("SELECT track_id FROM likes WHERE service=? AND removed_at IS NULL", (service,)).fetchall():
        if r["track_id"] not in ids:
            con.execute("UPDATE likes SET removed_at=? WHERE service=? AND track_id=?", (now, service, r["track_id"]))
    con.commit()
    return ids


def _was_removed_like(con, service, track_id) -> bool:
    r = con.execute("SELECT removed_at FROM likes WHERE service=? AND track_id=?", (service, track_id)).fetchone()
    return bool(r and r["removed_at"])


def sync_likes(run: Run, sp: Spotify, ytm: YTM):
    from datetime import datetime
    sp_tracks, sp_when = [], {}
    for t, added in sp.saved_tracks():
        sp_tracks.append(t)
        if added:
            sp_when[t["id"]] = datetime.fromisoformat(added.replace("Z", "+00:00")).timestamp()
    yt_tracks = list(ytm.liked())
    sp_ids = record_likes(run.con, "spotify", sp_tracks, sp_when)
    yt_ids = record_likes(run.con, "ytm", yt_tracks)
    run.count("spotify_likes", len(sp_ids))
    run.count("ytm_likes", len(yt_ids))

    to_ytm, to_sp = [], []
    # oldest first, so the other side ends up in roughly the same order
    for t in reversed(sp_tracks):
        other, status = _match(run, "spotify", t, sp, ytm)
        if not other:
            run.count(f"likes_{status}")
            continue
        if other in yt_ids or _was_removed_like(run.con, "ytm", other):
            continue
        to_ytm.append((t, other))
    for t in reversed(yt_tracks):
        other, status = _match(run, "ytm", t, sp, ytm)
        if not other:
            run.count(f"likes_{status}")
            continue
        if other in sp_ids or _was_removed_like(run.con, "spotify", other):
            continue
        to_sp.append((t, other))

    for t, vid in to_ytm:
        if not _write_ok(run):
            break
        if not run.dry:
            ytm.like(vid)
            run.con.execute("INSERT INTO likes (service, track_id, first_seen, by_sync) VALUES ('ytm',?,?,1) "
                            "ON CONFLICT DO UPDATE SET removed_at=NULL", (vid, db.now()))
        run.action("like", "ytm", "likes", vid, f"{t['title']} — {', '.join(t['artists'])}", not run.dry)
        run.count("liked_on_ytm")
    sp_new = []
    for t, sid in to_sp:
        if not _write_ok(run):
            break
        sp_new.append(sid)
        run.action("like", "spotify", "likes", sid, f"{t['title']} — {', '.join(t['artists'])}", not run.dry)
        run.count("liked_on_spotify")
    if sp_new and not run.dry:
        sp.save_tracks(sp_new)
        for sid in sp_new:
            run.con.execute("INSERT INTO likes (service, track_id, first_seen, by_sync) VALUES ('spotify',?,?,1) "
                            "ON CONFLICT DO UPDATE SET removed_at=NULL", (sid, db.now()))
    run.con.commit()


# ---------------------------------------------------------------------------------------------
def _key(name: str) -> str:
    return " ".join(name.lower().split())


def _last_snapshot(con, service, pid) -> set[str]:
    r = con.execute("SELECT items FROM playlist_snapshots WHERE service=? AND playlist_id=? ORDER BY taken DESC LIMIT 1",
                    (service, pid)).fetchone()
    return set(json.loads(r["items"])) if r else set()


def _snapshot(con, service, pid, items: list[str]):
    con.execute("INSERT INTO playlist_snapshots (service, playlist_id, taken, items) VALUES (?,?,?,?)",
                (service, pid, db.now(), json.dumps(items)))


def sync_playlists(run: Run, sp: Spotify, ytm: YTM):
    con = run.con
    me = db.get(con, "spotify_user")["id"]
    now = db.now()

    sp_lists = {}
    for p in sp.playlists():
        owned = (p.get("owner") or {}).get("id") == me
        con.execute("""INSERT INTO playlists (service, service_id, name, owned, track_count, last_seen) VALUES ('spotify',?,?,?,?,?)
                       ON CONFLICT DO UPDATE SET name=excluded.name, owned=excluded.owned, track_count=excluded.track_count, last_seen=excluded.last_seen""",
                    (p["id"], p["name"], int(owned), ((p.get("items") or p.get("tracks") or {}).get("total")), now))
        if owned:
            sp_lists[p["id"]] = p["name"]

    yt_lists, yt_contents = {}, {}
    for p in ytm.playlists():
        pid = p["playlistId"]
        meta, items = ytm.playlist(pid)
        owned = bool(meta.get("owned"))
        con.execute("""INSERT INTO playlists (service, service_id, name, owned, track_count, last_seen) VALUES ('ytm',?,?,?,?,?)
                       ON CONFLICT DO UPDATE SET name=excluded.name, owned=excluded.owned, track_count=excluded.track_count, last_seen=excluded.last_seen""",
                    (pid, p.get("title") or meta.get("title") or pid, int(owned), len(items), now))
        if owned:
            yt_lists[pid] = p.get("title") or meta.get("title") or pid
            yt_contents[pid] = items
    con.commit()

    links = {r["spotify_id"]: dict(r) for r in con.execute("SELECT * FROM playlist_links")}
    linked_yt = {r["ytm_id"] for r in links.values()}
    yt_by_name = {}
    for pid, name in yt_lists.items():
        yt_by_name.setdefault(_key(name), pid)
    sp_by_name = {}
    for pid, name in sp_lists.items():
        sp_by_name.setdefault(_key(name), pid)

    pairs = []  # (sp_id, yt_id or None, name)
    for sid, name in sp_lists.items():
        if sid in links:
            if links[sid]["enabled"]:
                pairs.append((sid, links[sid]["ytm_id"], name))
            continue
        yid = yt_by_name.get(_key(name))
        if yid and yid not in linked_yt:
            linked_yt.add(yid)
            if not run.dry:
                con.execute("INSERT INTO playlist_links (spotify_id, ytm_id, name, created) VALUES (?,?,?,?)", (sid, yid, name, now))
            run.action("playlist_link", "both", sid, yid, name, not run.dry)
            pairs.append((sid, yid, name))
        else:
            pairs.append((sid, None, name))
    for yid, name in yt_lists.items():
        if yid in linked_yt or _key(name) in sp_by_name:
            continue
        pairs.append((None, yid, name))
    con.commit()

    sp_cache: dict[str, list] = {}
    for sid, yid, name in pairs:
        sp_items = sp_cache.setdefault(sid, list(sp.playlist_tracks(sid))) if sid else []
        yt_items = yt_contents.get(yid, []) if yid else []
        for t in sp_items:
            db.upsert_track(con, "spotify", t)
        for t in yt_items:
            db.upsert_track(con, "ytm", t)

        # create the missing side
        if sid is None or yid is None:
            target = "ytm" if yid is None else "spotify"
            if not _write_ok(run):
                continue
            new_id = None
            if not run.dry:
                desc = "Kept in sync with Spotify by musicsync" if target == "ytm" else "Kept in sync with YouTube Music by musicsync"
                new_id = ytm.create_playlist(name, desc) if target == "ytm" else sp.create_playlist(name, desc)["id"]
                if target == "ytm":
                    yid = new_id
                else:
                    sid = new_id
                con.execute("INSERT INTO playlist_links (spotify_id, ytm_id, name, created) VALUES (?,?,?,?)", (sid, yid, name, now))
            run.action("playlist_create", target, new_id, None, name, not run.dry)
            run.count(f"playlists_created_on_{target}")

        sp_set = {t["id"] for t in sp_items}
        yt_set = {t["id"] for t in yt_items}
        sp_before = _last_snapshot(con, "spotify", sid) if sid else set()
        yt_before = _last_snapshot(con, "ytm", yid) if yid else set()

        add_yt, add_sp = [], []
        try:
            for t in sp_items:
                other, status = _match(run, "spotify", t, sp, ytm)
                if not other:
                    run.count(f"playlist_{status}")
                elif other not in yt_set and other not in yt_before and other not in add_yt:
                    add_yt.append(other)
                    run.action("playlist_add", "ytm", yid, other, f"{name}: {t['title']} — {', '.join(t['artists'])}", not run.dry)
            for t in yt_items:
                other, status = _match(run, "ytm", t, sp, ytm)
                if not other:
                    run.count(f"playlist_{status}")
                elif other not in sp_set and other not in sp_before and other not in add_sp:
                    add_sp.append(other)
                    run.action("playlist_add", "spotify", sid, other, f"{name}: {t['title']} — {', '.join(t['artists'])}", not run.dry)
        finally:
            if not run.dry:
                if add_yt and yid:
                    if _write_ok(run, len(add_yt)):
                        ytm.add_to_playlist(yid, add_yt)
                    else:
                        add_yt = []
                if add_sp and sid:
                    if _write_ok(run, len(add_sp)):
                        sp.add_to_playlist(sid, add_sp)
                    else:
                        add_sp = []
            run.count("added_to_ytm_playlists", len(add_yt))
            run.count("added_to_spotify_playlists", len(add_sp))
            if not run.dry:
                if sid:
                    _snapshot(con, "spotify", sid, [t["id"] for t in sp_items] + add_sp)
                if yid:
                    _snapshot(con, "ytm", yid, [t["id"] for t in yt_items] + add_yt)
            con.commit()
    run.count("playlists_synced", len(pairs))


# ---------------------------------------------------------------------------------------------
def run_sync(dry_run: bool = False) -> int:
    with db.db() as con:
        run = Run(con, dry_run)
        ytm = None
        try:
            sp = Spotify(con)
            ytm = YTM(con)
            try:
                sync_likes(run, sp, ytm)
                sync_playlists(run, sp, ytm)
            except Budget:
                run.notes.append(f"looked up {MAX_SEARCHES} new songs; the rest continue next run")
            run.finish("ok")
        except Exception as e:  # noqa: BLE001 - logged in the run row
            run.finish("error", f"{type(e).__name__}: {e}\n{traceback.format_exc()[-2000:]}")
            raise
        finally:
            if ytm:
                ytm.close()
        return run.id


def poll_plays() -> int:
    """Spotify recently played (exact times) + YouTube Music history (day only)."""
    from datetime import datetime, timezone
    with db.db() as con:
        run = Run(con, dry_run=False, kind="plays")
        ytm = None
        try:
            if db.get(con, "spotify_token"):
                sp = Spotify(con)
                after = db.get(con, "spotify_played_after")
                items = sp.recently_played(after)
                newest = after or 0
                for it in items:
                    from .spotify import norm
                    t = norm(it["track"])
                    db.upsert_track(con, "spotify", t)
                    ts = datetime.fromisoformat(it["played_at"].replace("Z", "+00:00")).timestamp()
                    ctx = (it.get("context") or {}).get("uri")
                    cur = con.execute("INSERT OR IGNORE INTO plays (service, track_id, played_at, precision, context) VALUES ('spotify',?,?,'exact',?)",
                                      (t["id"], ts, ctx))
                    run.count("spotify_plays", cur.rowcount)
                    newest = max(newest, int(ts * 1000))
                if newest:
                    db.put(con, "spotify_played_after", newest)
            if db.get(con, "ytm_auth"):
                ytm = YTM(con)
                today = datetime.now(timezone.utc).astimezone().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
                from .ytm import norm as ynorm
                for h in ytm.history():
                    if (h.get("played") or "").lower() != "today":
                        continue
                    t = ynorm(h)
                    if not t:
                        continue
                    db.upsert_track(con, "ytm", t)
                    cur = con.execute("INSERT OR IGNORE INTO plays (service, track_id, played_at, precision) VALUES ('ytm',?,?,'day')",
                                      (t["id"], today))
                    run.count("ytm_plays", cur.rowcount)
            run.finish("ok")
        except Exception as e:  # noqa: BLE001
            run.finish("error", f"{type(e).__name__}: {e}")
            raise
        finally:
            if ytm:
                ytm.close()
        return run.id
