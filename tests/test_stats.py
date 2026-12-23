"""The Stats page's numbers: once-only counting, whose likes count, days in the app's zone, thin data."""
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

LA = ZoneInfo("America/Los_Angeles")
NOW = datetime(2026, 12, 23, 2, 0, tzinfo=LA)


@pytest.fixture
def st(tmp_path, monkeypatch):
    from musicsync import config, db, stats
    monkeypatch.setattr(db, "DATA_DIR", tmp_path)
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.sqlite")
    monkeypatch.setattr(config, "TZ", LA)
    monkeypatch.setattr(config, "TZ_NAME", "America/Los_Angeles")
    with db.db() as con:
        yield type("S", (), {"con": con, "db": db, "stats": stats})


def ts(*a):
    return datetime(*a, tzinfo=LA).timestamp()


def like(st, service, tid, artists=("A",), liked=None, by_sync=0, removed=None, **extra):
    st.db.upsert_track(st.con, service, {"id": tid, "title": tid, "artists": list(artists), "duration_ms": 60000, "extra": extra or None})
    st.con.execute("INSERT INTO likes VALUES (?,?,?,?,?,?)", (service, tid, 1, liked, removed, by_sync))


def match(st, sp, yt, status="ok", side="spotify"):
    st.con.execute("INSERT INTO track_matches VALUES (?,?,1,'search',?,?,?,NULL,1)", (sp, yt, status, side, sp if side == "spotify" else yt))


def play(st, tid, at, service="spotify", precision="exact", artists=("A",), ms=60000):
    st.db.upsert_track(st.con, service, {"id": tid, "title": tid, "artists": list(artists), "duration_ms": ms})
    st.con.execute("INSERT INTO plays VALUES (?,?,?,?,NULL)", (service, tid, at, precision))


def heard(st, now=NOW):
    return st.stats.listening(st.stats.plays(st.con), now)


# --- once across both services
def test_a_song_on_both_services_counts_once(st):
    like(st, "spotify", "s1", ["Dua Lipa"]); like(st, "ytm", "y1", ["Dua Lipa"]); match(st, "s1", "y1")
    like(st, "ytm", "y2", ["Dua Lipa"])
    songs = st.stats.songs(st.con)
    assert sorted(len(s["services"]) for s in songs) == [1, 2]
    assert [(a["name"], a["n"]) for a in st.stats.by_artist(songs, 5)] == [("Dua Lipa", 2)]


@pytest.mark.parametrize("status", ["review", "rejected", "none"])
def test_only_sure_matches_join_songs(st, status):
    like(st, "spotify", "s1"); like(st, "ytm", "y1"); match(st, "s1", "y1", status)
    assert len(st.stats.songs(st.con)) == 2


def test_two_copies_of_one_video_are_one_song(st):
    """A single and its album copy, both matched to the same YouTube song."""
    like(st, "spotify", "s1", liked=ts(2025, 5, 1)); like(st, "spotify", "s2", liked=ts(2024, 5, 1)); like(st, "ytm", "y1")
    match(st, "s1", "y1"); match(st, "s2", "y1")
    songs = st.stats.songs(st.con)
    assert len(songs) == 1 and songs[0]["liked"] == ts(2024, 5, 1)   # the first time it was liked


def test_unliked_songs_are_gone(st):
    like(st, "spotify", "s1"); like(st, "spotify", "s2", removed=5)
    assert len(st.stats.songs(st.con)) == 1


def test_artist_names_join_across_spelling_and_topic_channels(st):
    like(st, "spotify", "s1", ["KAROL G", "Karol G"]); like(st, "ytm", "y1", ["Karol G - Topic"])
    assert [(a["name"], a["n"]) for a in st.stats.by_artist(st.stats.songs(st.con), 5)] == [("KAROL G", 2)]


# --- taste over time
def test_history_leaves_out_likes_the_sync_added(st):
    like(st, "spotify", "mine", ["Me"], liked=ts(2025, 3, 2))
    like(st, "spotify", "synced", ["Sync"], liked=ts(2025, 3, 3), by_sync=1)
    like(st, "ytm", "undated", ["Yt"])
    h = st.stats.history(st.stats.songs(st.con))
    assert h["n"] == 1 and h["undated"] == 2 and sum(m["n"] for m in h["months"]) == 1


def test_history_months_follow_the_app_zone(st):
    like(st, "spotify", "s1", liked=datetime(2025, 1, 1, 7, 59, tzinfo=ZoneInfo("UTC")).timestamp())   # 11:59 PM, 31 Dec here
    like(st, "spotify", "s2", liked=datetime(2025, 1, 1, 8, 0, tzinfo=ZoneInfo("UTC")).timestamp())
    h = st.stats.history(st.stats.songs(st.con))
    assert {(m["year"], m["month"]): m["n"] for m in h["months"] if m["n"]} == {(2024, 12): 1, (2025, 1): 1}
    assert [y["year"] for y in h["years"]] == [2025, 2024]


def test_a_library_moved_in_is_not_taste(st):
    for i in range(st.stats.IMPORT_DAY):
        like(st, "spotify", f"i{i}", ["Bulk"], liked=ts(2023, 1, 17, 9) + i)
    like(st, "spotify", "a", ["Real"], liked=ts(2023, 1, 18)); like(st, "spotify", "b", ["Real"], liked=ts(2023, 2, 18))
    h = st.stats.history(st.stats.songs(st.con))
    assert h["imports"] == [{"day": "17 Jan 2023", "n": st.stats.IMPORT_DAY}] and h["n"] == 2
    assert [a["name"] for a in h["years"][0]["artists"]] == ["Real"]


def test_one_song_does_not_make_a_top_artist_of_the_year(st):
    like(st, "spotify", "a", ["Once"], liked=ts(2025, 2, 1))
    assert st.stats.history(st.stats.songs(st.con))["years"][0]["artists"] == []


# --- listening
def test_days_split_at_midnight_here(st):
    play(st, "late", ts(2026, 12, 22, 23, 59)); play(st, "early", ts(2026, 12, 23, 0, 1))
    assert [d["n"] for d in heard(st)["days"][-2:]] == [1, 1]


def test_clock_change_day_keeps_its_plays(st):
    """1 Nov 2026 has 25 hours in Los Angeles."""
    play(st, "a", ts(2026, 11, 1, 0, 30)); play(st, "b", ts(2026, 11, 1, 23, 30))
    days = {str(d["date"]): d["n"] for d in heard(st, datetime(2026, 11, 2, 9, tzinfo=LA))["days"]}
    assert days["2026-11-01"] == 2 and days["2026-11-02"] == 0


def test_hours_and_weekdays_use_exact_plays_only(st):
    for i in range(4):
        for k in range(2):
            play(st, f"s{i}{k}", ts(2026, 11, 23 + k, 14, i))   # a Monday and a Tuesday
    for d in range(1, 7):
        play(st, f"d{d}", ts(2026, 12, 7, 14) + d)
        play(st, f"e{d}", ts(2026, 12, d, 14))
    play(st, "y", ts(2026, 12, 21), service="ytm", precision="day")
    h = heard(st)
    assert h["n"] == 21 and h["exact"] == 20
    assert h["hours"][14] == 20 and h["hours"][0] == 0 and sum(h["weekdays"]) == 20 and h["weekdays"][0] == 10


def test_one_session_draws_no_pattern(st):
    for i in range(30):
        play(st, f"s{i}", ts(2026, 12, 21, 14, i))
    h = heard(st)
    assert h["hours"] == [] and h["weekdays"] == [] and h["weekdays_on"] == "17 Jan 2027"


def test_weekdays_wait_for_four_of_each(st):
    play(st, "a", ts(2026, 11, 27, 14))
    assert heard(st)["weekdays"] == [] and heard(st)["weekdays_on"] == "24 Dec"
    play(st, "b", ts(2026, 11, 26, 14))
    assert sum(heard(st)["weekdays"]) == 2


def test_a_service_logged_only_lately_is_not_more_listening(st):
    for d in range(1, 23):
        play(st, f"s{d}", ts(2026, 12, d, 14))
    for i in range(30):
        play(st, f"y{i}", ts(2026, 12, 22), service="ytm", precision="day")
    w = heard(st)["week"]
    assert (w["n"], w["only"], w["fair"], w["before"]) == (36, "spotify", 6, 7)


def test_day_only_plays_keep_their_place_in_recent(st):
    play(st, "first", ts(2026, 12, 22, 10))
    play(st, "yt_new", ts(2026, 12, 22), service="ytm", precision="day"); play(st, "yt_old", ts(2026, 12, 22), service="ytm", precision="day")
    play(st, "last", ts(2026, 12, 22, 12))
    play(st, "yt_y", ts(2026, 12, 21), service="ytm", precision="day")
    assert [p["title"] for p in st.stats.latest(st.stats.plays(st.con), 9)] == ["last", "yt_new", "yt_old", "first", "yt_y"]


def test_a_few_plays_draw_no_pattern(st):
    play(st, "a", ts(2026, 12, 22, 14))
    h = heard(st)
    assert h["hours"] == [] and h["weekdays"] == [] and h["week"]["n"] == 1


def test_week_compares_only_when_the_week_before_was_logged(st):
    play(st, "a", ts(2026, 12, 22, 14)); play(st, "b", ts(2026, 12, 11, 14))
    assert heard(st)["week"]["before"] is None      # logging began inside those 7 days
    play(st, "c", ts(2026, 12, 10, 14))
    h = heard(st)["week"]
    assert (h["n"], h["before"]) == (1, 2)


def test_days_before_the_first_play_are_not_zero(st):
    play(st, "a", ts(2026, 12, 22, 14))
    assert [d["logged"] for d in heard(st)["days"]] == [False] * 5 + [True, True]


def test_listening_time_adds_every_play(st):
    play(st, "a", ts(2026, 12, 22, 14), ms=200000); play(st, "a", ts(2026, 12, 22, 15), ms=200000); play(st, "b", ts(2026, 12, 22, 16), ms=None)
    assert heard(st)["ms"] == 400000


@pytest.mark.parametrize("ms,text", [(0, "0 min"), (None, "0 min"), (59 * 60000, "59 min"), (3600000, "1 h"), (5 * 3600000 + 180000, "5 h 3 min"),
                                     (214 * 3600000 + 60000, "214 h")])
def test_length(st, ms, text):
    assert st.stats.length(ms) == text


# --- the rest
def test_moves(st):
    key = lambda a: a["name"]
    items = [{"name": n} for n in "abc"]
    assert [x["move"] for x in st.stats.moves(items, [{"name": n} for n in "bax"], key)] == [1, -1, None]
    assert [x["move"] for x in st.stats.moves(items, None, key)] == [None] * 3


def test_details_encoded_twice_still_read(st):
    like(st, "spotify", "s1", release_date="2019-04-01")
    st.con.execute("UPDATE tracks SET extra=?", (json.dumps(json.dumps({"release_date": "2019-04-01"})),))
    rows = st.stats.releases(st.stats.songs(st.con), NOW.date())
    assert [r["label"] for r in rows if r["n"]] == ["2019"]


@pytest.mark.parametrize("n", [0, 1, 2, 3, 7, 11, 35, 59, 99, 101, 377, 1503])
def test_axis_top_is_round_and_fits(st, n):
    top = st.stats._top(n)
    assert top >= n and top % 2 == 0 and (n < 3 or top <= 2.5 * n)


# --- the page
@pytest.fixture
def client(st):
    from fastapi.testclient import TestClient
    from musicsync import config, web
    st.con.commit()
    web._top_failed.clear()
    config_auth, config.AUTH = config.AUTH, "proxy"
    yield TestClient(web.app)
    config.AUTH = config_auth


def test_page_with_nothing_yet(client):
    r = client.get("/stats")
    assert r.status_code == 200 and "Nothing logged yet" in r.text and "Shows once Spotify is connected" in r.text


def test_page_has_no_inline_style_or_script(st, client):
    for i in range(12):
        play(st, f"<b>{i}", datetime.now(LA).timestamp() - i * 3000, artists=["<script>x</script>"]); like(st, "spotify", f"l{i}", liked=ts(2025, 3, 2 + i), release_date="2020")
    play(st, "y", datetime.now(LA).replace(hour=0, minute=0, second=0, microsecond=0).timestamp(), service="ytm", precision="day")
    st.con.commit()
    text = client.get("/stats?range=nonsense").text
    assert "style=" not in text and "<script>x" not in text and text.count("data-chart") == 3
    assert "YouTube Music plays: each song once a day" in text


def test_failed_refresh_keeps_the_last_list(st, client, monkeypatch):
    from musicsync import spotify
    st.db.put(st.con, "spotify_token", {"access_token": "x"})
    st.db.put(st.con, "top_long_term", {"at": 1, "tracks": [], "artists": [{"name": "Kept", "genres": [], "image": None}]})
    calls = []

    class Down:
        def __init__(self, con): pass
        def top(self, *a): calls.append(a); raise RuntimeError("503")
    monkeypatch.setattr(spotify, "Spotify", Down)
    text = client.get("/stats?range=long_term").text
    assert "Kept" in text and "Spotify did not answer" in text and len(calls) == 1
    client.get("/stats?range=long_term")
    assert len(calls) == 1   # waits before asking again


def test_fresh_lists_ask_spotify_nothing(st, client, monkeypatch):
    import time
    from musicsync import spotify
    st.db.put(st.con, "spotify_token", {"access_token": "x"})
    for r in ("short_term", "medium_term", "long_term"):
        st.db.put(st.con, f"top_{r}", {"at": time.time(), "tracks": [], "artists": []})
    monkeypatch.setattr(spotify, "Spotify", lambda con: pytest.fail("asked Spotify"))
    for r in ("short_term", "medium_term", "long_term"):
        assert client.get(f"/stats?range={r}").status_code == 200


# --- YouTube Music plays through the home relay
@pytest.mark.parametrize("signin,logged", [("signed_in", 1), ("needs_signin", 0)])
def test_plays_are_read_through_the_relay(st, monkeypatch, signin, logged):
    from musicsync import relay, sync, ytm
    monkeypatch.setattr(relay, "URL", "http://relay"); monkeypatch.setattr(relay, "TOKEN", "t")
    st.db.put(st.con, "ytm_relay", {"signin": signin})

    class Client:
        context = {"context": {"client": {"hl": "en"}}}
        def get_history(self):
            assert self.context["context"]["client"]["timeZone"] == "America/Los_Angeles"
            return [{"videoId": "v1", "title": "V", "artists": [{"name": "B"}], "duration_seconds": 100, "played": "Today"},
                    {"videoId": "v2", "title": "W", "artists": [{"name": "B"}], "duration_seconds": 100, "played": "Last week"}]
    monkeypatch.setattr(ytm, "headers_client", lambda con: Client())
    sync.poll_plays(); sync.poll_plays()
    rows = [tuple(r) for r in st.con.execute("SELECT track_id, precision, played_at FROM plays")]
    today = datetime.now(LA).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    assert rows == ([("v1", "day", today)] if logged else [])


def test_a_page_never_waits_for_a_busy_spotify(st, monkeypatch):
    from types import SimpleNamespace
    from musicsync import spotify
    monkeypatch.setattr(spotify.time, "sleep", lambda s: pytest.fail("slept"))
    sp = spotify.Spotify.__new__(spotify.Spotify)
    sp.con, sp.patient, sp._access_token = st.con, False, lambda: "t"
    for code in (429, 503):
        sp.http = SimpleNamespace(request=lambda *a, **k: SimpleNamespace(status_code=code, headers={"Retry-After": "5"}, text="busy", content=b""))
        with pytest.raises(spotify.SpotifyError):
            sp.request("GET", "/me/top/artists")
