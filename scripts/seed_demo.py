"""Fill a throwaway data dir with believable state for screenshots (MUSICSYNC_DATA_DIR must point at it).
Modes: setup (Spotify done, a Google code waiting), fresh (both connected, nothing run), preview (first preview ready),
full (default), failed (the newest sync stopped). Extra words: relay, running, few.
Cover art is made up here as small gradient SVGs (data: URLs), so screenshots never fetch real images."""
import json, random, sys, time
from datetime import datetime
from urllib.parse import quote
from musicsync import config, db

HUES = [(160, 200), (12, 40), (265, 300), (200, 230), (330, 20), (45, 90), (180, 140), (290, 340), (100, 160), (220, 280)]


def cover(i):
    a, b = HUES[i % len(HUES)]
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
           f'<stop offset="0" stop-color="hsl({a},62%,52%)"/><stop offset="1" stop-color="hsl({b},58%,24%)"/></linearGradient></defs>'
           f'<rect width="64" height="64" fill="url(#g)"/><circle cx="{18 + i * 7 % 30}" cy="{40 - i * 5 % 20}" r="{10 + i % 4 * 4}" fill="#fff" fill-opacity=".16"/></svg>')
    return "data:image/svg+xml," + quote(svg)


SONGS = [("Yellow", "Coldplay"), ("Tum Hi Ho", "Arijit Singh"), ("Kesariya", "Arijit Singh"), ("Levitating", "Dua Lipa"),
         ("Blinding Lights", "The Weeknd"), ("Channa Mereya", "Arijit Singh"), ("Fix You", "Coldplay"), ("Raataan Lambiyan", "Jubin Nautiyal"),
         ("As It Was", "Harry Styles"), ("Apna Bana Le", "Arijit Singh"), ("Heat Waves", "Glass Animals"), ("Shape of You", "Ed Sheeran")]

mode = sys.argv[1] if len(sys.argv) > 1 else "full"
with db.db() as con:
    db.put(con, "spotify_app", {"client_id": "3f9a1c0d2b7e4e8f9a6b5c4d3e2f1a0b", "client_secret": "y"})
    db.put(con, "spotify_user", {"id": "me", "name": "Alex"})
    if mode == "setup":
        db.put(con, "ytm_app", {"client_id": "123456789012-abcdefghijklmnop.apps.googleusercontent.com", "client_secret": "z"})
        db.put(con, "ytm_pending", {"user_code": "KQX-RVW-PLM", "verification_url": "https://www.google.com/device", "device_code": "d"})
        print("seeded setup"); raise SystemExit
    db.put(con, "spotify_token", {"access_token": "demo", "refresh_token": "demo", "expires_at": time.time() + 10**9})
    db.put(con, "ytm_auth", {"kind": "oauth", "token": {}})
    db.put(con, "ytm_check", {"ok": True, "error": None, "at": time.time()})
    if mode in ("fresh", "off"):   # off: signed in, but YouTube Data API v3 is not turned on
        if mode == "off":
            db.put(con, "ytm_check", {"ok": False, "at": time.time(), "error": "YouTube Data API v3 has not been used in project 123456789012 before or it is disabled."})
        print("seeded", mode); raise SystemExit
    artists = ["Arijit Singh", "Coldplay", "Pritam", "Dua Lipa", "The Weeknd", "Shreya Ghoshal", "Harry Styles", "A. R. Rahman"]
    top = {"at": time.time() + 10**9,
           "artists": [{"name": n, "genres": g, "image": cover(i + 3) if i != 5 else None}
                       for i, (n, g) in enumerate(zip(artists, [["filmi", "bollywood"], ["pop", "rock"], ["filmi"], ["dance pop"],
                                                               ["r&b"], ["filmi"], ["pop"], ["filmi", "soundtrack"]]))],
           "tracks": [{"id": f"s{i}", "title": t, "artists": [a], "extra": {"image": cover(i)} if i != 4 else {}}
                      for i, (t, a) in enumerate(SONGS[:8])]}
    for i, r in enumerate(("long_term", "medium_term", "short_term")):   # each period in another order, one name of its own
        a, t = top["artists"][:], top["tracks"][:]
        for k in range(i):
            a.insert(k, a.pop(3 + k * 2)); t.insert(1, t.pop(4 + k))
        if i:
            a[5] = {"name": ["Glass Animals", "Anuv Jain"][i - 1], "genres": [], "image": cover(20 + i)}
        db.put(con, f"top_{r}", {**top, "artists": a, "tracks": t})
    now = time.time()
    today0 = datetime.now(config.TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    for i, (t, a) in enumerate(SONGS):
        s = "spotify" if i % 3 else "ytm"
        db.upsert_track(con, s, {"id": f"t{i}", "title": t, "artists": [a], "duration_ms": 200000,
                                 "extra": {"image": cover(i)} if i != 7 else None})
        con.execute("INSERT INTO likes (service, track_id, first_seen) VALUES (?,?,?)", (s, f"t{i}", now - i * 600))
        con.execute("INSERT INTO plays VALUES (?,?,?,?,?)", (s, f"t{i}", now - i * 3600 if s == "spotify" else today0 - i // 6 * 86400,
                                                                "exact" if s == "spotify" else "day", None))
    db.upsert_track(con, "spotify", {"id": "r1", "title": "Channa Mereya", "artists": ["Arijit Singh"], "duration_ms": 289000,
                                     "extra": {"image": cover(5)}})
    db.upsert_track(con, "ytm", {"id": "v9", "title": "Channa Mereya (From \"Ae Dil Hai Mushkil\")", "artists": ["Pritam", "Arijit Singh"],
                                 "duration_ms": 289000, "extra": {"image": cover(5)}})
    con.execute("INSERT INTO track_matches VALUES (?,?,?,?,?,?,?,?,?)", ("r1", "v9", 0.7, "search", "review", "spotify", "r1",
        json.dumps([{"id": "v9", "title": "Channa Mereya (From \"Ae Dil Hai Mushkil\")", "artists": ["Pritam", "Arijit Singh"], "duration_ms": 289000, "score": .7},
                    {"id": "v8", "title": "Channa Mereya (Unplugged)", "artists": ["Arijit Singh"], "duration_ms": 250000, "score": .62}]), now))
    for sid, title, who, img, options in [
            ("r2", "Fix You - Live", "Coldplay", 6, [("Fix You (Live in Buenos Aires)", 312000), ("Fix You", 296000)]),
            ("r3", "Heat Waves", "Glass Animals", 10, [("Heat Waves (Slowed)", 279000), ("Heat Waves (Official Audio)", 239000)])]:
        db.upsert_track(con, "spotify", {"id": sid, "title": title, "artists": [who], "duration_ms": 290000 if sid == "r2" else 238000, "extra": {"image": cover(img)}})
        con.execute("INSERT INTO track_matches VALUES (?,?,.6,'search','review','spotify',?,?,?)", (sid, f"{sid}0", sid,
            json.dumps([{"id": f"{sid}{k}", "title": t, "artists": [who], "duration_ms": d, "score": .6} for k, (t, d) in enumerate(options)]), now - 60))
    # fan uploads: nothing official passed, so a person decides (one on its own, one beside another upload)
    for sid, title, who, img, ms, options in [
            ("r4", "Night Changes", "One Direction", 3, 226000, [("One Direction - Night Changes (Lyrics)", "Lyrics Corner", 227000)]),
            ("r5", "Tum Se Hi", "Mohit Chauhan", 8, 323000, [("Tum Se Hi", "Mohit Chauhan", 323000), ("Tum Se Hi (Live)", "Mohit Chauhan", 351000)])]:
        db.upsert_track(con, "spotify", {"id": sid, "title": title, "artists": [who], "duration_ms": ms, "extra": {"image": cover(img)}})
        con.execute("INSERT INTO track_matches VALUES (?,?,.9,'search','review','spotify',?,?,?)", (sid, f"{sid}0", sid,
            json.dumps([{"id": f"{sid}{k}", "title": t, "artists": [by], "duration_ms": d, "score": .9,
                         "extra": {"video_type": "MUSIC_VIDEO_TYPE_UGC"}} for k, (t, by, d) in enumerate(options)]), now + 1))
    con.execute("INSERT INTO playlist_links VALUES ('p1','y1','Road trip',1,?)", (now,))
    con.execute("INSERT INTO playlist_links VALUES ('p2','y2','Wedding sangeet mix with a long name',0,?)", (now,))
    con.execute("INSERT INTO playlist_links VALUES ('p3','y3','Sunday morning',1,?)", (now,))
    for svc, pid, name, n in [("spotify", "p1", "Road trip", 42), ("ytm", "y1", "Road trip", 40), ("spotify", "p3", "Sunday morning", 18),
                              ("ytm", "y3", "Sunday morning", 18), ("spotify", "p4", "Gym", 61), ("ytm", "y5", "Old favourites", 0)]:
        con.execute("INSERT INTO playlists VALUES (?,?,?,1,?,?)", (svc, pid, name, n, now))
    for svc, pid, ids in [("spotify", "p1", ["t1", "t2"]), ("ytm", "y1", ["t0", "t3"]), ("spotify", "p3", ["t5"]), ("ytm", "y3", ["t6"]),
                          ("spotify", "p4", ["t4"])]:
        con.execute("INSERT INTO playlist_snapshots (service, playlist_id, taken, items) VALUES (?,?,?,?)", (svc, pid, now, json.dumps(ids)))
    for k, name in enumerate(["Late night drive", "Focus", "Dinner with friends", "Monsoon", "Running", "Old school Bollywood", "Sangeet practice",
                              "Rainy Sunday", "Discover later"]):   # paired lists, four covers each
        n, ids = 20 + k * 13, [f"d{k * 20 + j}" for j in range(8)]
        for svc, pid in (("spotify", f"q{k}"), ("ytm", f"z{k}")):
            con.execute("INSERT INTO playlists VALUES (?,?,?,1,?,?)", (svc, pid, name, n, now))
        con.execute("INSERT INTO playlist_links VALUES (?,?,?,1,?)", (f"q{k}", f"z{k}", name, now))
        con.execute("INSERT INTO playlist_snapshots (service, playlist_id, taken, items) VALUES ('spotify',?,?,?)", (f"q{k}", now, json.dumps(ids)))
    cur = con.execute("INSERT INTO sync_runs (kind, dry_run, started, finished, status, summary) VALUES ('sync',1,?,?,'ok',?)",
        (now - 3 * 86400, now - 3 * 86400 + 95, json.dumps({"spotify_likes": 628, "ytm_likes": 219, "liked_on_ytm": 420, "liked_on_spotify": 11, "added_to_ytm_playlists": 96, "playlists_synced": 9, "likes_review": 14, "likes_none": 6, "notes": []})))
    act, rnd = "INSERT INTO sync_actions (run_id, action, service, target, track_id, detail, done) VALUES (?,?,?,?,?,?,0)", random.Random(3)
    song = lambda: f"{rnd.choice('Golden Paper Midnight River Neon Quiet Summer Glass'.split())} {rnd.choice('Hours Lights Garden Signals Roads Weather'.split())} by {rnd.choice(artists)}"
    for i in range(420):
        con.execute(act, (cur.lastrowid, "like", "ytm", "likes", f"v{i}", song()))
    for i in range(11):
        con.execute(act, (cur.lastrowid, "like", "spotify", "likes", f"w{i}", song()))
    for name, k in (("Road trip", 42), ("Gym", 38), ("Sunday morning", 16)):
        for _ in range(k):
            con.execute(act, (cur.lastrowid, "playlist_add", "ytm", "y1", "x", f"{name}\t{song()}"))
    if mode != "preview":
        con.execute("INSERT INTO sync_runs (kind, dry_run, started, finished, status, error) VALUES ('sync',0,?,?,'error','SpotifyError: 403 Active premium subscription required')", (now - 97200, now - 97190))
        if mode != "failed":
            cur = con.execute("INSERT INTO sync_runs (kind, dry_run, started, finished, status, summary) VALUES ('sync',0,?,?,'ok',?)",
                (now - 7500, now - 7300, json.dumps({"spotify_likes": 628, "ytm_likes": 572, "likes_none": 53, "liked_on_ytm": 12, "liked_on_spotify": 3,
                                                     "added_to_ytm_playlists": 7, "playlists_synced": 11, "likes_review": 3, "notes": []})))
            for i in range(22):
                con.execute(act.replace(",0)", ",1)"), (cur.lastrowid, "playlist_add" if i > 14 else "like", "ytm" if i > 2 else "spotify", "likes", f"x{i}",
                                                        ("Road trip\t" if i > 14 else "") + song()))
    if "relay" in sys.argv:   # serve with MUSICSYNC_RELAY_URL / _TOKEN set to see the Mac route
        db.put(con, "ytm_relay", {"online": True, "signin": "signed_in", "at": now, "keepalive_at": now - 300, "last_request": now - 120})
    if "running" in sys.argv:   # a sync in progress, for the live line
        cur = con.execute("INSERT INTO sync_runs (kind, dry_run, started, status) VALUES ('sync',0,?,'running')", (now - 240,))
        db.put(con, "sync_progress", {"run_id": cur.lastrowid, "phase": "Matching liked songs", "detail": "Kesariya by Arijit Singh",
                                      "done": 1240, "total": 3100, "done0": 400, "since": now - 200, "at": now})
    if "few" not in sys.argv:   # years of made-up likes and three weeks of plays, for Stats
        rnd = random.Random(7)
        names = artists + ["Glass Animals", "Jubin Nautiyal", "Ed Sheeran", "Anuv Jain", "Prateek Kuhad", "Odesza", "Bonobo", "Local Natives"]
        words = "Golden Paper Midnight River Neon Quiet Summer Glass Electric Velvet Distant Silver".split()
        things = "Hours Lights Garden Signals Roads Weather Letters Echoes Skyline Tides".split()
        for i in range(620):
            who, year = rnd.choices(names, [16 - k * .8 for k in range(16)])[0], int(now // 31556952 + 1970) - int(rnd.expovariate(.25))
            imported = i < 240
            db.upsert_track(con, "spotify", {"id": f"d{i}", "title": f"{rnd.choice(words)} {rnd.choice(things)}", "artists": [who],
                                             "duration_ms": rnd.randint(150, 290) * 1000,
                                             "extra": {"image": cover(i), "release_date": f"{max(1974, year)}-05-01"}})
            liked = now - 1400 * 86400 + i if imported else now - rnd.uniform(0, 1395) ** 1.0 * 86400
            con.execute("INSERT INTO likes (service, track_id, first_seen, liked_at) VALUES ('spotify',?,?,?)", (f"d{i}", now, liked))
            if mode != "preview" and i % 12:   # and its copy on YouTube Music
                src = db.track(con, "spotify", f"d{i}")
                db.upsert_track(con, "ytm", {"id": f"y{i}", "title": src["title"], "artists": [who], "duration_ms": src["duration_ms"], "extra": {"image": cover(i)}})
                con.execute("INSERT INTO likes (service, track_id, first_seen, by_sync) VALUES ('ytm',?,?,1)", (f"y{i}", now - 10**6))
                con.execute("INSERT INTO track_matches VALUES (?,?,1,'search','ok','spotify',?,NULL,?)", (f"d{i}", f"y{i}", f"d{i}", now))
        for d in range(22):
            for _ in range(rnd.choice([0, 3, 6, 9, 14, 20])):
                hour = rnd.choices(range(24), [1, 1, 0, 0, 0, 0, 1, 4, 7, 6, 4, 3, 3, 4, 5, 6, 6, 7, 8, 9, 10, 9, 6, 3])[0]
                at = today0 - d * 86400 + hour * 3600 + rnd.randint(0, 3500)
                if at < now:
                    con.execute("INSERT OR IGNORE INTO plays VALUES ('spotify',?,?,'exact',NULL)", (f"d{rnd.randint(0, 619)}", at))
print("seeded")
