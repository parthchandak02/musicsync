"""Fill a throwaway data dir with believable state for screenshots (MUSICSYNC_DATA_DIR must point at it)."""
import json, sys, time
from musicsync import db
mode = sys.argv[1] if len(sys.argv) > 1 else "full"
with db.db() as con:
    db.put(con, "spotify_app", {"client_id": "3f9a1c0d2b7e4e8f9a6b5c4d3e2f1a0b", "client_secret": "y"})
    db.put(con, "spotify_user", {"id": "me", "name": "Alex"})
    if mode == "setup":
        db.put(con, "ytm_app", {"client_id": "123456789012-abcdefghijklmnop.apps.googleusercontent.com", "client_secret": "z"})
        db.put(con, "ytm_pending", {"user_code": "KQX-RVW-PLM", "verification_url": "https://www.google.com/device", "device_code": "d"})
        print("seeded setup"); raise SystemExit
    db.put(con, "ytm_auth", {"kind": "browser", "headers": {}})
    db.put(con, "ytm_check", {"ok": True, "error": None, "at": time.time()})
    db.put(con, "top_medium_term", {"at": time.time() + 10**9, "artists": [{"name": n, "genres": ["bollywood"], "image": None} for n in ["Arijit Singh", "Coldplay", "Pritam", "Dua Lipa"]],
        "tracks": [{"id": str(i), "title": t, "artists": [a], "extra": {}} for i, (t, a) in enumerate([("Tum Hi Ho", "Arijit Singh"), ("Yellow", "Coldplay"), ("Levitating", "Dua Lipa")])]})
    now = time.time()
    for i, (t, a, s) in enumerate([("Yellow", "Coldplay", "spotify"), ("Tum Hi Ho", "Arijit Singh", "ytm"), ("Kesariya", "Arijit Singh", "spotify")]):
        db.upsert_track(con, s, {"id": f"t{i}", "title": t, "artists": [a], "duration_ms": 200000})
        con.execute("INSERT INTO likes (service, track_id, first_seen) VALUES (?,?,?)", (s, f"t{i}", now))
        con.execute("INSERT INTO plays VALUES (?,?,?,?,?)", (s, f"t{i}", now - i * 3600, "exact", None))
    db.upsert_track(con, "spotify", {"id": "r1", "title": "Channa Mereya", "artists": ["Arijit Singh"], "duration_ms": 289000})
    con.execute("INSERT INTO track_matches VALUES (?,?,?,?,?,?,?,?,?)", ("r1", "v9", 0.7, "search", "review", "spotify", "r1",
        json.dumps([{"id": "v9", "title": "Channa Mereya (From \"Ae Dil Hai Mushkil\")", "artists": ["Pritam", "Arijit Singh"], "duration_ms": 289000, "score": .7},
                    {"id": "v8", "title": "Channa Mereya (Unplugged)", "artists": ["Arijit Singh"], "duration_ms": 250000, "score": .62}]), now))
    con.execute("INSERT INTO playlist_links VALUES ('p1','y1','Road trip',1,?)", (now,))
    con.execute("INSERT INTO playlist_links VALUES ('p2','y2','Wedding sangeet mix with a long name',0,?)", (now,))
    con.execute("INSERT INTO playlists VALUES ('spotify','p1','Road trip',1,42,?)", (now,))
    con.execute("INSERT INTO playlists VALUES ('ytm','y1','Road trip',1,40,?)", (now,))
    cur = con.execute("INSERT INTO sync_runs (kind, dry_run, started, finished, status, summary) VALUES ('sync',1,?,?,'ok',?)",
        (now - 600, now - 500, json.dumps({"spotify_likes": 812, "ytm_likes": 403, "liked_on_ytm": 420, "liked_on_spotify": 11, "added_to_ytm_playlists": 96, "playlists_synced": 9, "likes_review": 14, "likes_none": 6, "notes": []})))
    for i in range(5):
        con.execute("INSERT INTO sync_actions (run_id, action, service, target, track_id, detail, done) VALUES (?,?,?,?,?,?,0)",
            (cur.lastrowid, "like", "ytm", "likes", f"v{i}", f"Song {i} by Artist {i}"))
    con.execute("INSERT INTO sync_runs (kind, dry_run, started, finished, status, error) VALUES ('sync',0,?,?,'error','SpotifyError: 403 Active premium subscription required')", (now - 90000, now - 89990))
print("seeded")
