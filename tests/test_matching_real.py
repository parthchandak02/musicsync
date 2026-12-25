"""The matcher on real songs from Parth's Review list and library (Dec 2026)."""
from musicsync import matching as m


def T(title, artists, secs=None):
    return {"id": title, "title": title, "artists": artists if isinstance(artists, list) else [artists],
            "duration_ms": secs * 1000 if secs else None}


def auto(a, b):
    return m.score(a, b) >= m.AUTO


def shown(a, b):     # offered in Review at least
    return m.score(a, b) >= m.REVIEW


def test_split_keeps_the_song_name_and_the_version_apart():
    assert m.split("Are You with Me - Extended Mix") == ("are you with me", frozenset({"extended mix"}))
    assert m.split("Are You With Me (Extended Mix)") == ("are you with me", frozenset({"extended mix"}))
    assert m.split('Tum Hi Ho (From "Aashiqui 2")') == ("tum hi ho", frozenset())
    assert m.split("Bilionera - Radio Edit") == ("bilionera", frozenset())
    assert m.split("Khaare Raste Reprise")[1] == frozenset({"reprise"})
    assert m.split('Wild Nothing - "Paradise" (Official Music Video)', ["Wild Nothing"]) == ("paradise", frozenset())


def test_another_song_by_the_same_artist_is_never_offered():
    src = T("Are You with Me - Extended Mix", "Lost Frequencies", 287)
    for other in ("You (Extended Mix) (feat. Flynn)", "Crazy (Extended Mix)", "Melody (Extended Mix) (feat. James Blunt)"):
        assert not shown(src, T(other, "Lost Frequencies", 242))
    assert auto(src, T("Are You With Me (Extended Mix)", "Lost Frequencies", 288))
    # the plain mix is the same song in another version: a person decides
    plain = T("Are You With Me", "Lost Frequencies", 138)
    assert shown(src, plain) and not auto(src, plain)


def test_a_similar_name_is_another_artist():
    src = T("Blue", "Gemini", 316)
    assert not shown(src, T("Blue", "Gemini Haze", 376))
    assert not shown(src, T("Blue Moon", "A.D. The Gemini", 189))
    assert auto(src, T("Blue", "Gemini", 317))
    assert not shown(T("Jungle", "Drake", 320), T("City Jungle", "Mr.Drake", 179))
    assert not shown(T("Want to Want Me", "Jason Derulo", 207), T("I Want You to Want Me", "Jason De'rae", 215))
    assert not shown(T("Attention", "Charlie Puth", 211), T("Attention", "Charles Poot", 212))
    assert not shown(T("Bring Me To Life", "Evanescence", 235), T("Bring Me to Life", "Eminescence", 238))


def test_other_peoples_recordings_and_medleys():
    iz = T("Over the Rainbow", "Israel Kamakawiwo'ole", 212)
    assert auto(iz, T("Over the Rainbow", "Israel Kamakawiwo'ole", 212))
    assert not shown(iz, T("Over the Rainbow", "Willie Nelson", 216))
    assert not shown(iz, T("Somewhere over the Rainbow", "FaveAhh", 210))
    assert not shown(iz, T("Somewhere Over The Rainbow/What A Wonderful World", "Israel Kamakawiwo'ole", 309))
    mj = T("Beat It", "Michael Jackson", 258)
    assert not shown(mj, T("Beat It (Christian Rock Version)", "Joel Jackson", 186))
    assert auto(mj, T("Beat It", "Michael Jackson", 259))
    ts = T("You Belong With Me", "Taylor Swift", 231)
    assert not shown(ts, T("You Belong With Me (Taylor Swift Cover)", "Taylor Swift Piano Covers", 164))
    assert not shown(T("Style", "Taylor Swift", 231), T("Style", "We Love Taylor Swift", 236))


def test_same_song_written_differently_still_matches():
    assert auto(T("Just Can’t Get Enough", "Black Eyed Peas", 219), T("Just Can’t Get Enough", "The Black Eyed Peas", 220))
    assert auto(T("Hey Ya !", ["Clinton Cerejo", "Shankar Mahadevan"], 254), T("Hey Ya !", "Clinton Cerejo | Shankar Mahadevan | Loy Mendonsa", 255))
    assert auto(T("Bin Tere (Reprise)", "Vishal & Shekhar", 221), T("Bin Tere - Reprise", ["Vishal-Shekhar", "Shekhar Ravjiani"], 220))
    assert shown(T("Paradise", "Wild Nothing", 330), T('Wild Nothing - "Paradise" (Official Music Video)', "Pitchfork", 329))
    assert auto(T("Ji Huzoor", "Sparsh", 167), T("Ji Huzoor", "Sparsh Shrivastava", 166))
    assert auto(T("Dilli-6", ["Blaaze", "Benny Dayal"], 215), T("Dilli - 6", ["Benny Dayal", "A.R. Rahman"], 214))
    assert auto(T("Delorean", "Mi$HNRZ", 188), T("Delorean", "MiSHNRZ", 189))
    assert auto(T("Machayenge", "Emiway Bantai", 181), T("EMIWAY- MACHAYENGE  (PROD BY.TONY JAMES)", "Emiway Bantai", 181))
    assert not shown(T("Body On My", "Loud Luxury", 192), T("Loud Luxury - Body Ft. Brando {Slowed & Reverbed}", "Cozmic 24", 230))


def test_another_version_or_length_goes_to_review():
    assert not auto(T("Nobody", "Renao", 151), T("Nobody (Stripped Version)", "Renao", 152))
    assert not auto(T("Chasing The Sun", "The Wanted", 199), T("Chasing The Sun (Hardwell Extended)", "The Wanted", 316))
    assert shown(T("Chasing The Sun", "The Wanted", 199), T("Chasing The Sun (Hardwell Extended)", "The Wanted", 316))
    assert not auto(T("Pal (From \"Monsoon Shootout\")", ["Neeti Mohan"], 221), T("Pal Reprise", ["Neeti Mohan"], 220))
    assert not auto(T("Paradise - Recorded At AIR Studios, London", "SG Lewis", 292), T("Paradise", "SG Lewis", 192))
    # a name inside the other: only with a matching length
    assert shown(T("Itni Si Baat Hain", ["Pritam", "Arijit Singh"], 294), T("Itni Si Baat", "Arijit Singh", 296))
    assert not shown(T("Jeet", "Ritviz", 184), T("Jeet 2.0", "Ritviz", 230))


def test_shorts_and_mashups_are_not_matches():
    assert not shown(T("Closer", ["The Chainsmokers", "Halsey"], 244), T("Closer #shorts", ["The Chainsmokers x Halsey", "Musix Lyrixx"], 29))
    assert not shown(T("Soni Soni", ["Darshan Raval"], 176), T("Soni Soni x Akhiyaan Gulaab", ["DJ Anupya", "Darshan Raval"], 182))


def test_uploads_without_an_artist_and_long_medleys_stay_out():
    bee = T("Stayin Alive", "Bee Gees", 285)
    assert not shown(bee, {"title": "Stayin Alive (128 Bpm)", "artists": [], "duration_ms": 290000})
    iz = T("Over the Rainbow", "Israel Kamakawiwo'ole", 212)
    assert not shown(iz, T("Somewhere Over the Rainbow / What a Wonderful World (Lyric Video)",
                           ["Robin Schulz", "Alle Farben", "Israel Kamakawiwo'ole"], 210))


def test_official_upload_beats_a_lyrics_channel():
    mj = T("Beat It", "Michael Jackson", 258)
    official = T("Beat It", "Michael Jackson", 259)
    lyrics = T("Michael Jackson - Beat It (Lyrics)", "Music Lyrics channel", 258)
    assert auto(mj, official) and shown(mj, lyrics) and not auto(mj, lyrics)
    assert not shown(T("There's Nothing Holdin' Me Back", "Shawn Mendes", 199), T("There′s Nothing Holdin′ Me Back", ["박지환"], 210))


def test_uploaders_instrumentals_and_acapellas_are_not_offered():
    jungle = T("Jungle", "Drake", 320)
    for t in ("Drake - Jungle (INSTRUMENTAL) [Prod. Jed Official]", "Drake - Jungle (HQ Almost Studio Acapella)",
              "Drake - Jungle ft. Bryson Tiller (unreleased)"):
        assert not shown(jungle, T(t, "Some Channel", 317))


def test_a_tribute_on_either_side_is_not_the_original():
    assert not shown(T("Dancing Queen", "Abba Tribute Band", 233), T("Dancing Queen", "ABBA", 230))
    assert not shown(T("Dancing Queen", "ABBA", 230), T("Dancing Queen", "Abba Tribute Band", 233))


def test_review_candidates_keep_their_order():
    src = T("Attention", "Charlie Puth", 211)
    plain, acoustic = T("Attention", "Charlie Puth", 232), T("Attention (Acoustic)", "Charlie Puth", 207)
    assert m.REVIEW <= m.score(src, acoustic) < m.score(src, plain) < m.AUTO


def test_same_label_wins_a_tie(monkeypatch):
    """Bilionera - Radio Edit: the Radio Edit, not the plain or a DJ remix."""
    import sqlite3
    from musicsync import db
    con = sqlite3.connect(":memory:"); con.row_factory = sqlite3.Row
    db.init(con) if hasattr(db, "init") else None
    src = {"id": "s1", "title": "Bilionera - Radio Edit", "artists": ["Otilia"], "duration_ms": 185000}

    class Y:
        def local_candidates(self, s): return []
        def search_songs(self, q, limit=10, kind="songs"):
            return [{"id": "plain", "title": "Bilionera", "artists": ["Otilia"], "duration_ms": 186000, "extra": {"video_type": "MUSIC_VIDEO_TYPE_ATV"}},
                    {"id": "radio", "title": "Bilionera (Radio Edit)", "artists": ["Otilia"], "duration_ms": 186000, "extra": {"video_type": "MUSIC_VIDEO_TYPE_ATV"}},
                    {"id": "dj", "title": "Bilionera (Robber DJ Remix)", "artists": ["Otilia"], "duration_ms": 165000}]
    saved = {}
    monkeypatch.setattr(m, "cached", lambda *a: None)
    monkeypatch.setattr(m, "known_pair", lambda *a: None)
    monkeypatch.setattr(m, "save", lambda con, fs, sid, best, conf, status, cands, method="search": saved.update(best=best["id"] if best else None))
    monkeypatch.setattr(m.db, "upsert_track", lambda *a: None)
    assert m.find(None, "spotify", src, None, Y()) == ("radio", "ok")


def _find(monkeypatch, src, cands):
    class Y:
        def local_candidates(self, s): return []
        def search_songs(self, q, limit=10, kind="songs"): return cands if kind == "songs" else []
    saved = {}
    monkeypatch.setattr(m, "cached", lambda *a: None)
    monkeypatch.setattr(m, "known_pair", lambda *a: None)
    monkeypatch.setattr(m, "save", lambda con, fs, sid, best, conf, status, cands, method="search": saved.update(best=best and best["id"], status=status))
    monkeypatch.setattr(m.db, "upsert_track", lambda *a: None)
    return m.find(None, "spotify", src, None, Y()), saved


def test_a_fan_upload_is_never_added_without_asking(monkeypatch):
    """Dec 24: "Drake - One Dance" uploaded by West Indies Finest was liked on YouTube Music: there is no
    official One Dance there, so the upload scored as the same recording."""
    src = {"id": "s1", "title": "One Dance", "artists": ["Drake", "Wizkid", "Kyla"], "duration_ms": 173000}
    fan = {"id": "fan", "title": "Drake - One Dance", "artists": ["Drake", "West Indies Finest"], "duration_ms": 174000,
           "extra": {"video_type": "MUSIC_VIDEO_TYPE_UGC"}}
    got, saved = _find(monkeypatch, src, [fan])
    assert got == (None, "review") and saved == {"best": "fan", "status": "review"}


def test_an_official_song_that_passes_beats_a_closer_upload(monkeypatch):
    src = {"id": "s1", "title": "Way Back When", "artists": ["SOLOMON"], "duration_ms": 200000}
    fan = {"id": "fan", "title": "Way Back When", "artists": ["SOLOMON"], "duration_ms": 200000, "extra": {"video_type": "MUSIC_VIDEO_TYPE_UGC"}}
    omv = {"id": "omv", "title": "Way Back When (Official Video)", "artists": ["SOLOMON"], "duration_ms": 204000, "extra": {"video_type": "MUSIC_VIDEO_TYPE_OMV"}}
    assert m.score(src, fan) >= m.score(src, omv) >= m.AUTO
    got, _ = _find(monkeypatch, src, [fan, omv])
    assert got == ("omv", "ok")


def test_the_official_apis_label_upload_counts_as_official():
    assert m._official({"extra": {"video_type": "song"}}) == 2 and m._official({"extra": {"video_type": "video"}}) == 0
