"""The daily sync. Add-only: nothing is ever removed or unliked on either service.

Likes: a song liked on one side is liked on the other, unless it was liked there before and
later un-liked (that removal is respected). Playlists: every playlist you own is mirrored by name
(created on the other side if missing, private); songs are added both ways, again skipping
songs that used to be in the other copy and were taken out. Uncertain matches wait in the
review list. Every run is logged with each action; dry runs log what would happen."""
from __future__ import annotations

import json
import time
import traceback

from . import db, matching
from .spotify import RateLimited, Spotify
from . import ytm as ytm_mod
from .ytm import YTM, QuotaOut, SearchSkipped, YTMError

MAX_SEARCHES = 1000    # new Spotify lookups per run; Spotify's own daily quota (about 575) usually stops it first
MAX_WRITES = 1500      # safety cap on changes per run
MAX_WRITES_FREE = 6000  # the same cap when YouTube writes go through the home relay (no quota)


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
        self.spotify_paused = False
        self.spotify_writes_paused = False
        self.to_search: set[str] = set()   # Spotify songs waiting for a YouTube search
        self.later: set[str] = set()       # YouTube songs waiting for a Spotify search
        self.quota_out = False   # YouTube's daily limit reached: YouTube changes wait for tomorrow
        self.free_writes = False  # YouTube writes go through the home relay (no daily limit)
        self.second = False       # the second pass (new songs looked up)
        self._p = {"phase": None, "since": 0.0, "at": 0.0, "done0": 0, "mark": (0.0, 0)}

    def progress(self, phase: str, done: int = 0, total: int = 0, detail: str = ""):
        """What the run is doing now, for the live line on Home (written at most every 2 seconds)."""
        t, p = time.time(), self._p
        if self.second:
            phase = "New songs: " + phase[0].lower() + phase[1:]
        if phase != p["phase"]:
            p.update(phase=phase, since=t, done0=done, mark=(t, done))
        elif t - p["at"] < 2 and done < total:
            return
        if t - p["mark"][0] >= 30:   # time left from the last 30-60 seconds, not from the phase start
            p["since"], p["done0"] = p["mark"]
            p["mark"] = (t, done)
        p["at"] = t
        db.put(self.con, "sync_progress", {"run_id": self.id, "dry": self.dry, "relay": self.free_writes,
                                           "phase": phase, "detail": detail, "done": done, "total": total,
                                           "since": p["since"], "done0": p["done0"], "at": t})

    def count(self, key, n=1):
        self.counts[key] = self.counts.get(key, 0) + n

    def action(self, action, service, target, track_id, detail="", done=False):
        self.con.execute("INSERT INTO sync_actions (run_id, action, service, target, track_id, detail, done) VALUES (?,?,?,?,?,?,?)",
                         (self.id, action, service, target, track_id, detail, int(done)))

    def finish(self, status, error=None):
        self.con.execute("DELETE FROM settings WHERE key='sync_progress'")
        self.con.execute("UPDATE sync_runs SET finished=?, status=?, summary=?, error=? WHERE id=?",
                         (db.now(), status, json.dumps({**self.counts, "notes": self.notes}), error, self.id))
        self.con.commit()


def _match(run: Run, from_service, src, sp, ytm):
    c = matching.cached(run.con, from_service, src["id"])
    stale_none = c and c["status"] == "none" and db.now() - c["updated"] > matching.RETRY_NONE
    if (not c or stale_none) and not matching.known_pair(run.con, from_service, src["id"]):
        if from_service == "ytm":   # Spotify searches: capped per run (YouTube's are capped by the quota)
            hit, _ = matching.find_local(run.con, src, sp)   # a Spotify song we already know: no search
            if hit:
                run.con.commit()
                return hit, "ok"
            if run.searches >= MAX_SEARCHES or run.spotify_paused:
                run.later.add(src["id"])
                return None, "later"    # not cached: looked up on a later run
            run.searches += 1
    try:
        other, status = matching.find(run.con, from_service, src, sp, ytm)
    except QuotaOut as e:
        if not isinstance(e, SearchSkipped):
            run.quota_out = True
        run.to_search.add(src["id"])
        return None, "pending"      # needs a YouTube search: a later day
    except RateLimited as e:
        if not run.spotify_paused:
            run.spotify_paused = True
            h = max(1, round(e.wait / 3600))
            run.notes.append(f"Spotify paused searches for about {h} hour{'s' if h > 1 else ''}; those songs are looked up on a later run.")
        run.later.add(src["id"])
        return None, "later"
    run.con.commit()
    return other, status


def _spotify_writes_paused(run: Run) -> None:
    run.spotify_writes_paused = True
    run.notes.append("Spotify's daily allowance for playlist changes ran out; the rest are added at a later run.")


def _write_ok(run: Run, n=1) -> bool:
    if run.writes + n > (MAX_WRITES_FREE if run.free_writes else MAX_WRITES):
        if "write cap reached" not in run.notes:
            run.notes.append("write cap reached")
        return False
    run.writes += n
    return True


# ---------------------------------------------------------------------------------------------
def record_likes(con, service, tracks: list[dict], liked_at: dict | None = None, mark_removed=True,
                 seen_before: set | None = None) -> set[str]:
    """mark_removed=False when the list is an older saved copy: a song missing from it is not
    necessarily un-liked. With seen_before, only songs in it can count as un-liked."""
    now = db.now()
    ids = set()
    for t in tracks:
        db.upsert_track(con, service, t)
        ids.add(t["id"])
        con.execute("""INSERT INTO likes (service, track_id, first_seen, liked_at) VALUES (?,?,?,?)
                       ON CONFLICT(service, track_id) DO UPDATE SET removed_at=NULL""",
                    (service, t["id"], now, (liked_at or {}).get(t["id"])))
    for r in con.execute("SELECT track_id FROM likes WHERE service=? AND removed_at IS NULL", (service,)).fetchall():
        if mark_removed and r["track_id"] not in ids and (seen_before is None or r["track_id"] in seen_before):
            con.execute("UPDATE likes SET removed_at=? WHERE service=? AND track_id=?", (now, service, r["track_id"]))
    con.commit()
    return ids


def _was_removed_like(con, service, track_id) -> bool:
    r = con.execute("SELECT removed_at FROM likes WHERE service=? AND track_id=?", (service, track_id)).fetchone()
    return bool(r and r["removed_at"])


def _ytm_write(run: Run, fn, *args) -> bool:
    """One YouTube write (50 quota units). False when the daily limit is reached: it waits for tomorrow."""
    run.count("ytm_planned")
    if run.quota_out and not run.free_writes:
        run.count("ytm_pending")
        return False
    if run.dry:
        return True
    try:
        fn(*args)
    except QuotaOut:
        run.quota_out = True
        run.count("ytm_pending")
        return False
    except YTMError as e:
        run.count("ytm_failed")
        if len(run.notes) < 20:
            run.notes.append(f"YouTube refused one change: {e}"[:200])
        return False
    run.count("ytm_done")
    return True


def sync_likes(run: Run, sp: Spotify, ytm: YTM):
    from datetime import datetime
    sp_tracks, sp_when = [], {}
    for t, added in sp.saved_tracks():
        sp_tracks.append(t)
        if added:
            sp_when[t["id"]] = datetime.fromisoformat(added.replace("Z", "+00:00")).timestamp()
    yt_tracks = ytm.liked()
    sp_ids = record_likes(run.con, "spotify", sp_tracks, sp_when)
    stale = getattr(ytm, "stale_at", None)
    yt_ids = record_likes(run.con, "ytm", yt_tracks, mark_removed=not stale, seen_before=getattr(ytm, "liked_before", None))
    # every like we know of, also from a saved copy or the other route: never like those again
    yt_ids |= {r["track_id"] for r in run.con.execute("SELECT track_id FROM likes WHERE service='ytm' AND removed_at IS NULL")}
    run.counts["spotify_likes"] = len(sp_ids)
    run.counts["ytm_likes"] = len(yt_ids)

    to_ytm, to_sp = [], []
    total, i = len(yt_tracks) + len(sp_tracks), 0
    run.progress("Matching liked songs", 0, total)
    no_rate = set(db.get(run.con, "ytm_no_rate") or [])   # videos whose owner turned likes off
    # YouTube -> Spotify first: Spotify searches are free, and every pair found there saves a
    # YouTube search below. Oldest first, so the other side ends up in roughly the same order.
    for t in reversed(yt_tracks):
        i += 1
        run.progress("Matching liked songs", i, total)
        other, status = _match(run, "ytm", t, sp, ytm)
        if not other:
            run.count(f"likes_{status}")
            continue
        run.count("likes_matched")
        if other in sp_ids or _was_removed_like(run.con, "spotify", other) or other in {o for _, o in to_sp}:
            continue
        to_sp.append((t, other))
    for t in reversed(sp_tracks):
        i += 1
        run.progress("Matching liked songs", i, total)
        other, status = _match(run, "spotify", t, sp, ytm)
        if not other:
            run.count(f"likes_{status}")
            continue
        run.count("likes_matched")
        if other in yt_ids or other in no_rate or _was_removed_like(run.con, "ytm", other) \
                or other in {o for _, o in to_ytm}:
            continue
        to_ytm.append((t, other))

    for i, (t, vid) in enumerate(to_ytm, 1):
        run.progress("Liking songs on YouTube Music", i, len(to_ytm))
        if not _ytm_write(run, ytm.like, vid):
            continue
        if not run.dry:
            run.con.execute("INSERT INTO likes (service, track_id, first_seen, by_sync) VALUES ('ytm',?,?,1) "
                            "ON CONFLICT DO UPDATE SET removed_at=NULL", (vid, db.now()))
        run.action("like", "ytm", "likes", vid, f"{t['title']} — {', '.join(db.uniq(t['artists']))}", not run.dry)
        run.count("liked_on_ytm")
    sp_new = []
    for t, sid in to_sp:
        if not _write_ok(run):
            break
        sp_new.append((t, sid))
    if sp_new and not run.dry:
        try:
            sp.save_tracks([sid for _, sid in sp_new])
        except RateLimited:   # Spotify's quota: these wait for the next run
            run.notes.append("Spotify's daily allowance for likes ran out; the rest are liked at a later run.")
            sp_new = []
    for t, sid in sp_new:
        run.action("like", "spotify", "likes", sid, f"{t['title']} — {', '.join(db.uniq(t['artists']))}", not run.dry)
        run.count("liked_on_spotify")
    sp_new = [sid for _, sid in sp_new]
    if sp_new and not run.dry:
        for sid in sp_new:
            run.con.execute("INSERT INTO likes (service, track_id, first_seen, by_sync) VALUES ('spotify',?,?,1) "
                            "ON CONFLICT DO UPDATE SET removed_at=NULL", (sid, db.now()))
    run.con.commit()


# ---------------------------------------------------------------------------------------------
def _key(name: str) -> str:
    return " ".join(name.lower().split())


def _ever_in(con, service, pid) -> set[str]:
    """Every song any earlier snapshot saw in this playlist. One that is missing now was taken
    out by you, so it is never added back (not only on the next run)."""
    out: set[str] = set()
    for r in con.execute("SELECT items FROM playlist_snapshots WHERE service=? AND playlist_id=?", (service, pid)):
        out.update(json.loads(r["items"]))
    # songs taken out through the Claude connector, which may never have been in a snapshot here
    out.update(r["track_id"] for r in con.execute("SELECT track_id FROM kept_out WHERE service=? AND playlist_id=?",
                                                  (service, pid)))
    return out


def _snapshot(con, service, pid, items: list[str]):
    con.execute("INSERT INTO playlist_snapshots (service, playlist_id, taken, items) VALUES (?,?,?,?)",
                (service, pid, db.now(), json.dumps(items)))


def _by_added(adds: list, source: dict, service, pid) -> list:
    """Songs to copy in the order they were added to the playlist they come from."""
    if len(adds) < 2 or not hasattr(service, "added_at"):
        return adds
    when = service.added_at(pid)
    return sorted(adds, key=lambda a: when.get(source[a[0]]) or "9999")   # no date known: last, order kept


def sync_playlists(run: Run, sp: Spotify, ytm: YTM):
    con = run.con
    me = db.get(con, "spotify_user")["id"]
    now = db.now()

    sp_lists = {}
    try:
        sp_playlists = sp.playlists()
    except RateLimited:
        run.notes.append("Spotify's daily allowance for reading playlists is used up; playlists sync at a later run.")
        return
    for p in sp_playlists:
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

    prefs = db.get(con, "playlist_prefs") or {}   # "sp:<id>" / "yt:<id>" -> True (always) / False (off)
    plan = []                                      # what the Playlists page shows
    yt_count = {pid: len(items) for pid, items in yt_contents.items()}
    sp_count = {r["service_id"]: r["track_count"] for r in con.execute("SELECT service_id, track_count FROM playlists WHERE service='spotify'")}

    def off(key, sid, yid, name):
        plan.append({"key": key, "name": name, "sp_id": sid, "yt_id": yid, "sp_count": sp_count.get(sid), "yt_count": yt_count.get(yid),
                     "status": "off", "to_yt": 0, "to_sp": 0, "pending_yt": 0})

    pairs = []  # (sp_id, yt_id or None, name, key)
    for sid, name in sp_lists.items():
        key = f"sp:{sid}"
        if sid in links:
            gone = links[sid]["ytm_id"] not in yt_lists and not getattr(ytm, "stale_at", None)
            if links[sid]["enabled"] and gone:   # deleted on YouTube: don't write into it
                off(key, sid, None, name)
                plan[-1]["status"] = "gone"
            elif links[sid]["enabled"]:
                pairs.append((sid, links[sid]["ytm_id"], name, key))
            else:
                off(key, sid, links[sid]["ytm_id"], name)
            continue
        yid = yt_by_name.get(_key(name))
        if prefs.get(key) is False:
            off(key, sid, yid if yid not in linked_yt else None, name)
            continue
        if yid and yid not in linked_yt:
            linked_yt.add(yid)
            if not run.dry:
                con.execute("INSERT INTO playlist_links (spotify_id, ytm_id, name, created) VALUES (?,?,?,?)", (sid, yid, name, now))
            run.action("playlist_link", "both", sid, yid, name, not run.dry)
            pairs.append((sid, yid, name, key))
        else:
            pairs.append((sid, None, name, key))
    for yid, name in yt_lists.items():
        if yid in linked_yt:
            continue
        key = f"yt:{yid}"
        if _key(name) in sp_by_name and prefs.get(key) is not True:
            off(key, None, yid, name)
            plan[-1]["status"] = "dup"
            continue
        if prefs.get(key) is False:
            off(key, None, yid, name)
            continue
        pairs.append((None, yid, name, key))
    con.commit()

    sp_cache: dict[str, list] = {}
    for n, (sid, yid, name, key) in enumerate(pairs):
        run.progress("Playlists", n, len(pairs), name)
        row = {"key": key, "name": name, "sp_id": sid, "yt_id": yid, "sp_count": sp_count.get(sid), "yt_count": yt_count.get(yid),
               "status": "paired", "to_yt": 0, "to_sp": 0, "pending_yt": 0}
        plan.append(row)
        try:
            sp_items = sp_cache.setdefault(sid, list(sp.playlist_tracks(sid))) if sid else []
        except RateLimited:   # never read before and Spotify's allowance is used up: next run
            row["status"] = "waiting"
            if "Some Spotify playlists could not be read" not in " ".join(run.notes):
                run.notes.append("Some Spotify playlists could not be read (Spotify's daily allowance); they sync at a later run.")
            continue
        yt_items = yt_contents.get(yid, []) if yid else []
        for t in sp_items:
            db.upsert_track(con, "spotify", t)
        for t in yt_items:
            db.upsert_track(con, "ytm", t)

        sp_set = {t["id"] for t in sp_items}
        yt_set = {t["id"] for t in yt_items} | (ytm.present(yid) if yid and hasattr(ytm, "present") else set())
        sp_before = _ever_in(con, "spotify", sid) if sid else set()
        yt_before = _ever_in(con, "ytm", yid) if yid else set()

        add_yt, add_sp = [], []   # (id, label)
        source = {}               # id to add -> the song it comes from
        unsearched = 0            # songs not looked up yet (paused or over today's allowance)
        yt_m = [(t, *_match(run, "ytm", t, sp, ytm)) for t in yt_items]
        sp_m = [(t, *_match(run, "spotify", t, sp, ytm)) for t in sp_items]
        on_yt = {o for _, o, _ in yt_m if o}   # Spotify songs the YouTube copy already has (any version)
        on_sp = {o for _, o, _ in sp_m if o}   # YouTube songs the Spotify copy already has
        for t, other, status in sp_m:
            if not other:
                run.count(f"playlist_{status}")
                unsearched += status in ("later", "pending")
            elif (other not in yt_set and other not in yt_before and t["id"] not in on_yt
                  and other not in {a for a, _ in add_yt}):
                source[other] = t["id"]
                add_yt.append((other, f"{name}\t{t['title']} — {', '.join(db.uniq(t['artists']))}"))
        for t, other, status in yt_m:
            if not other:
                run.count(f"playlist_{status}")
                unsearched += status in ("later", "pending")
            elif (other not in sp_set and other not in sp_before and t["id"] not in on_sp
                  and other not in {a for a, _ in add_sp}):
                source[other] = t["id"]
                add_sp.append((other, f"{name}\t{t['title']} — {', '.join(db.uniq(t['artists']))}"))

        row["to_yt"], row["to_sp"] = len(add_yt), len(add_sp)
        if not run.dry:   # oldest first, so "recently added" means the same on both sides
            add_yt = _by_added(add_yt, source, sp, sid)
            add_sp = _by_added(add_sp, source, ytm, yid)
        # create the missing side, only when there is something to put in it (or it was switched on)
        if sid is None or yid is None:
            target = "ytm" if yid is None else "spotify"
            row["status"] = "create_yt" if target == "ytm" else "create_sp"
            taken = _key(name) in (yt_by_name if target == "ytm" else sp_by_name)
            if taken and prefs.get(key) is not True:
                row["status"] = "dup"   # that name is already a playlist there: no second copy
                continue
            if not (add_yt if target == "ytm" else add_sp) and prefs.get(key) is not True:
                row["status"] = "waiting" if unsearched else "skipped"
                row["unsearched"] = unsearched
                run.count("playlists_without_songs")
                continue
            if not _write_ok(run):
                continue
            desc = "Kept in sync with Spotify by musicsync" if target == "ytm" else "Kept in sync with YouTube Music by musicsync"
            new_id = None
            if target == "ytm":
                made = []
                if not _ytm_write(run, lambda: made.append(ytm.create_playlist(name, desc))):
                    run.count("ytm_pending", len(add_yt))   # its songs wait too
                    run.count("ytm_planned", len(add_yt))
                    row["pending_yt"] = len(add_yt) + 1
                    continue
                new_id = yid = made[0] if made else None
            elif not run.dry:
                if run.spotify_writes_paused:
                    continue
                try:
                    new_id = sid = sp.create_playlist(name, desc)["id"]
                except RateLimited:
                    _spotify_writes_paused(run)
                    continue
            if not run.dry:
                con.execute("INSERT INTO playlist_links (spotify_id, ytm_id, name, created) VALUES (?,?,?,?)", (sid, yid, name, now))
            run.action("playlist_create", target, new_id, None, name, not run.dry)
            run.count(f"playlists_created_on_{target}")
            if not run.dry:
                row.update(sp_id=sid, yt_id=yid, status="paired")

        done_yt, done_sp = [], []
        batch = []
        for vid, label in add_yt:
            if not _write_ok(run):
                break
            batch.append((vid, label))
        if batch and run.free_writes and not run.dry and getattr(ytm, "free_writes", False):
            try:
                went = len(batch) if ytm.add_many(yid, [v for v, _ in batch]) else 0
            except ytm_mod.PartialAdd as e:
                went = e.done
            for vid, label in batch[:went]:
                done_yt.append(vid)
                run.action("playlist_add", "ytm", yid, vid, label, True)
            run.count("ytm_planned", went)
            run.count("ytm_done", went)
            batch = batch[went:]      # the rest one by one (official API)
        for vid, label in batch:
            if _ytm_write(run, ytm.add_one, yid, vid):
                done_yt.append(vid)
                run.action("playlist_add", "ytm", yid, vid, label, not run.dry)
        todo_sp = []
        for tid, label in add_sp:
            if run.spotify_writes_paused or not _write_ok(run):
                break
            todo_sp.append((tid, label))
        if todo_sp and not run.dry:
            try:
                sp.add_to_playlist(sid, [t for t, _ in todo_sp])
            except RateLimited:   # Spotify's quota: these wait for the next run
                _spotify_writes_paused(run)
                todo_sp = []
        for tid, label in todo_sp:
            done_sp.append(tid)
            run.action("playlist_add", "spotify", sid, tid, label, not run.dry)
        if not run.dry:
            row["pending_yt"] = len(add_yt) - len(done_yt)
            row["to_yt"], row["to_sp"] = 0, len(add_sp) - len(done_sp)
            row["added_yt"], row["added_sp"] = len(done_yt), len(done_sp)
        run.count("added_to_ytm_playlists", len(done_yt))
        run.count("added_to_spotify_playlists", len(done_sp))
        if not run.dry:
            if sid:
                _snapshot(con, "spotify", sid, [t["id"] for t in sp_items] + done_sp)
            seen = [] if getattr(ytm, "stale_at", None) else [t["id"] for t in yt_items]   # an old copy: not "now"
            if yid and (seen or done_yt):   # songs this run added are remembered either way
                _snapshot(con, "ytm", yid, seen + done_yt)
        con.commit()
    run.count("playlists_synced", len(pairs))
    prev = db.get(con, "playlist_plan") or {}
    if prev.get("run_id") == run.id:   # second pass of the same run: keep what the first one added
        for old in prev.get("rows", []):
            for r in plan:
                if (old.get("sp_id") and old["sp_id"] == r.get("sp_id")) or (old.get("yt_id") and old["yt_id"] == r.get("yt_id")):
                    r["added_sp"] = r.get("added_sp", 0) + old.get("added_sp", 0)
                    r["added_yt"] = r.get("added_yt", 0) + old.get("added_yt", 0)
                    break
    db.put(con, "playlist_plan", {"at": now, "dry": run.dry, "run_id": run.id, "rows": plan})


# ---------------------------------------------------------------------------------------------
def run_sync(dry_run: bool = False) -> int:
    with db.db() as con:
        run = Run(con, dry_run)
        ytm = None
        try:
            sp = Spotify(con)
            ytm = YTM(con, allow_search=not dry_run)
            ytm.preview = dry_run
            run.free_writes = bool(getattr(ytm, "free_writes", False))
            run.progress("Reading your libraries")
            spent0 = ytm_mod.spent()   # not the day's counter: that one resets at midnight Pacific
            reads = 0
            try:
                # pass 1: every change whose match is already known (no searches), so YouTube's
                # allowance goes to writes first; pass 2: search new songs with what is left
                ytm.allow_search = False
                try:
                    ytm.load_library()
                except QuotaOut:
                    if not dry_run:
                        raise
                    ytm._use_saved({"at": time.time(), "lists": [], "items": {ytm_mod.LIKED: []}})
                    run.notes.append("YouTube's allowance is used up for today and your YouTube library hasn't been "
                                     "read yet, so this preview shows the Spotify side only.")
                reads = ytm_mod.spent() - spent0
                sync_likes(run, sp, ytm)
                sync_playlists(run, sp, ytm)
                if not dry_run and not run.quota_out and run.to_search:
                    ytm.allow_search = True
                    try:
                        ytm.load_library(fresh=True)
                    except QuotaOut:
                        run.quota_out = True
                        run.notes.append("YouTube's allowance ran out before new songs could be looked up; "
                                         "they are looked up at the next run.")
                    else:
                        _second_pass(run)
                        run.second = True
                        sync_likes(run, sp, ytm)
                        sync_playlists(run, sp, ytm)
            except QuotaOut:
                run.quota_out = True
                run.notes.append("YouTube's allowance ran out while reading your library; the sync continues at the next run.")
                reads = reads or ytm_mod.spent() - spent0
            if ytm.stale_at:
                run.counts["ytm_library_at"] = ytm.stale_at
            run.counts["ytm_free"] = int(run.free_writes)
            run.notes.extend(n for n in getattr(ytm, "notes", []) if n not in run.notes)
            if run.searches >= MAX_SEARCHES:
                run.notes.append(f"Looked up {MAX_SEARCHES} new songs; the rest continue next run.")
            run.count("ytm_quota_used", ytm_mod.spent() - spent0)
            _quota_notes(run, reads)
            run.finish("ok")
        except Exception as e:  # noqa: BLE001 - logged in the run row
            run.finish("error", f"{type(e).__name__}: {e}\n{traceback.format_exc()[-2000:]}")
            raise
        finally:
            if ytm:
                ytm.close()
        return run.id


def _second_pass(run: Run):
    """Matching counts are recomputed by the second pass; changes made so far are kept."""
    c = run.counts
    for k in list(c):
        if k.startswith(("likes_", "playlist_")) or k in ("playlists_synced", "playlists_without_songs"):
            del c[k]
    c["ytm_planned"] = c.get("ytm_done", 0)
    c["ytm_pending"] = 0
    run.to_search = set()
    run.later = set()


def _quota_notes(run: Run, reads: int):
    c = run.counts
    planned, done, waiting = c.get("ytm_planned", 0), c.get("ytm_done", 0), c.get("ytm_pending", 0)
    lookups = len(run.to_search)
    c["ytm_to_search"] = lookups
    c["spotify_to_search"] = len(run.later)
    if run.dry and run.free_writes:
        minutes = -(-round((planned + lookups * 2) * 1.1) // 60) if planned or lookups else 0
        c["ytm_days"] = 0
        c["ytm_minutes"] = minutes
        if planned or lookups:
            run.notes.append(f"YouTube Music: {planned} changes ready, {lookups} songs still to look up. Through the home "
                             f"relay (no daily limit) that is about {max(minutes, 1)} minute{'s' if minutes > 1 else ''}.")
    elif run.dry:
        units = planned * ytm_mod.WRITE + lookups * (ytm_mod.SEARCH + ytm_mod.WRITE + 1)
        per_day = max(1000, ytm_mod.STOP_AT - max(reads, 100) * 2)
        days = -(-units // per_day) if units else 0
        c["ytm_days"] = days
        if planned or lookups:
            run.notes.append(f"YouTube Music: {planned} changes ready, {lookups} songs still to look up on YouTube. "
                             f"At YouTube's daily limit that is about {max(days, 1)} day{'s' if days > 1 else ''} of syncing.")
    elif waiting or lookups:
        run.notes.append(f"{done} of {planned} YouTube Music changes done; the rest continue tomorrow (YouTube's daily limit)."
                         + (f" {lookups} songs still to look up." if lookups else ""))


def poll_plays() -> int | None:
    """Spotify recently played (exact times) + YouTube Music history (day only; needs the home
    relay signed in, or browser headers).
    Each source is read on its own: one failing never loses the other's plays.
    One at a time (the timer and the Claude connector both call it); None if one is running."""
    import fcntl
    db.DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(db.DATA_DIR / "plays.lock", "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        return _poll_plays()


def refresh_plays(con, max_age=300) -> float:
    """Log new plays now unless a look was made in the last max_age seconds. Returns when the
    newest look was made, for "as of" in answers."""
    last = con.execute("SELECT started FROM sync_runs WHERE kind='plays' ORDER BY id DESC LIMIT 1").fetchone()
    if last and time.time() - last["started"] < max_age:
        return last["started"]
    try:
        poll_plays()
    except Exception:  # noqa: BLE001 - noted in the plays run; the logged plays still answer
        pass
    last = con.execute("SELECT started FROM sync_runs WHERE kind='plays' ORDER BY id DESC LIMIT 1").fetchone()
    return last["started"] if last else time.time()


def _poll_plays() -> int:
    from datetime import datetime, timedelta

    from . import config
    from .spotify import norm
    with db.db() as con:
        run = Run(con, dry_run=False, kind="plays")
        errors = []
        if db.get(con, "spotify_token"):
            try:
                sp = Spotify(con)
                # Always the newest 50, not "after" the newest logged: Spotify lists some plays hours
                # late (Dec 25: a 5:43 play first showed at 8:37), and a cursor past them loses them.
                newest = db.get(con, "spotify_played_after") or 0
                for it in sp.recently_played(None):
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
                con.commit()
            except Exception as e:  # noqa: BLE001
                errors.append(f"Spotify: {type(e).__name__}: {e}")
        if ytm_mod.can_read_history(con):
            try:
                def midnight():
                    return datetime.now(config.TZ).replace(hour=0, minute=0, second=0, microsecond=0)
                today = midnight()
                # yesterday as well: songs played after the last look of the day, or while the relay was off
                days = {"today": today.timestamp(), "yesterday": (today - timedelta(days=1)).timestamp()}
                history = ytm_mod.read_history(con)
                if midnight() != today:   # read across midnight: whose "Today" is it? The next look tells
                    history = []
                for h in history:
                    day = days.get((h.get("played") or "").lower())
                    t = ytm_mod.norm(h) if day else None
                    if not t:
                        continue
                    db.upsert_track(con, "ytm", t)
                    cur = con.execute("INSERT OR IGNORE INTO plays (service, track_id, played_at, precision) VALUES ('ytm',?,?,'day')",
                                      (t["id"], day))
                    run.count("ytm_plays", cur.rowcount)
                con.commit()
            except Exception as e:  # noqa: BLE001 - optional extra: noted, never fails the run
                run.notes.append(f"YouTube Music history failed: {str(e)[:150]}")
        if errors:
            run.finish("error", "\n".join(errors))
            raise RuntimeError(errors[0])
        run.finish("ok")
        return run.id
