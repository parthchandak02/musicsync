"""Home relay: the forwarder, the requests adapter (cookies kept fresh), free YouTube writes and
their fallback to the official API. Everything external is mocked."""
import base64
import importlib
import json
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))
from test_battle_engine import Sp, T, Yt, cache, install, link, me, one_pass, summary  # noqa: E402

COOKIE = "__Secure-3PAPISID=abc; SAPISID=abc; LOGIN_INFO=li; SIDCC=old"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("MUSICSYNC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MUSICSYNC_RELAY_URL", "http://relay.test:8833")
    monkeypatch.setenv("MUSICSYNC_RELAY_TOKEN", "t" * 32)
    from musicsync import config, db, matching, relay, sync, ytm
    importlib.reload(config); importlib.reload(db); importlib.reload(relay); importlib.reload(matching)
    importlib.reload(ytm); importlib.reload(sync)
    return db, relay, ytm, sync


def fake_relay(monkeypatch, relay, handler):
    """handler(forward_request_dict) -> (status, headers_pairs, body_bytes[, blocked])."""
    seen = []
    real = httpx.Client

    def transport(req: httpx.Request):
        if req.headers.get("authorization") != "Bearer " + "t" * 32:
            return httpx.Response(401, json={"error": "token"})
        if req.url.path == "/health":
            return httpx.Response(200, json={"ok": True, "last": time.time() - 30})
        fwd = json.loads(req.content)
        seen.append(fwd)
        out = handler(fwd)
        status, pairs, body = out[:3]
        blocked = out[3] if len(out) > 3 else False
        return httpx.Response(200, json={"status": status, "reason": "OK", "headers": pairs,
                                         "body": base64.b64encode(body).decode(), "blocked": blocked})

    def client(*a, **kw):
        return real(base_url="http://relay.test:8833", headers={"Authorization": "Bearer " + "t" * 32},
                            transport=httpx.MockTransport(transport))
    monkeypatch.setattr(relay, "_http", client)
    monkeypatch.setattr(relay.httpx, "Client", lambda *a, **kw: real(
        base_url=kw.get("base_url", ""), headers=kw.get("headers"), transport=httpx.MockTransport(transport)))
    return seen


def headers(db, con, ok=True):
    """The relay reports it is signed in (or not)."""
    db.put(con, "ytm_relay", {"online": True, "signin": "signed_in" if ok else "needs_signin"})
    con.commit()


# --- the relay program -------------------------------------------------------------------------
def _relay_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("relay_srv", Path(__file__).parent.parent / "relay" / "relay.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_relay_refuses_other_hosts_and_detects_google_block():
    m = _relay_module()
    assert m.forward({"url": "https://evil.example.com/x"})["error"] == "host not allowed"
    assert m.forward({"url": "http://music.youtube.com/x"})["error"] == "host not allowed"
    assert m.blocked(429, [], b"")
    assert m.blocked(302, [("Location", "https://www.google.com/sorry/index?continue=")], b"")
    assert m.blocked(403, [], b"...Our systems have detected unusual traffic from your computer network...")
    assert not m.blocked(200, [], b'{"contents": {}}')
    assert not m.blocked(401, [], b"{}")


def test_relay_server_needs_the_token_and_never_logs(monkeypatch):
    m = _relay_module()
    monkeypatch.setattr(m, "TOKEN", "x" * 32)
    monkeypatch.setattr(m, "forward", lambda req: {"status": 200, "reason": "OK", "headers": [], "body": "", "blocked": False})
    srv = m.ThreadingHTTPServer(("127.0.0.1", 0), m.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        assert httpx.get(base + "/health").status_code == 401
        assert httpx.get(base + "/health", headers={"Authorization": "Bearer wrong"}).status_code == 401
        ok = {"Authorization": "Bearer " + "x" * 32}
        assert httpx.get(base + "/health", headers=ok).json()["ok"] is True
        r = httpx.post(base + "/forward", headers=ok, json={"url": "https://music.youtube.com/youtubei/v1/search"})
        assert r.status_code == 200 and r.json()["status"] == 200
        assert httpx.post(base + "/other", headers=ok, json={}).status_code == 404
    finally:
        srv.shutdown()


# --- the relay keeps the sign-in (cookies never reach the server) ------------------------------
JAR = [{"name": "LOGIN_INFO", "value": "li", "domain": ".youtube.com", "path": "/", "secure": True},
       {"name": "__Secure-3PAPISID", "value": "sid", "domain": ".youtube.com", "path": "/", "secure": True},
       {"name": "SIDCC", "value": "old", "domain": ".youtube.com", "path": "/", "secure": True},
       {"name": "NID", "value": "g", "domain": ".google.com", "path": "/"}]


@pytest.fixture
def srv(tmp_path, monkeypatch):
    m = _relay_module()
    monkeypatch.setattr(m, "HOME", tmp_path)
    monkeypatch.setattr(m, "SESSION", tmp_path / "session.json")
    monkeypatch.setattr(m, "PROFILE", tmp_path / "profile")
    return m


def test_relay_session_file_is_private_and_holds_only_what_it_was_given(srv):
    srv.save_jar(JAR)
    assert oct((srv.SESSION).stat().st_mode & 0o777) == "0o600"
    assert srv.signed_in(srv.load_jar())
    assert srv.cookie_header(srv.load_jar(), "music.youtube.com") == "LOGIN_INFO=li; __Secure-3PAPISID=sid; SIDCC=old; SOCS=CAI"
    h = srv.sapisidhash(JAR, "https://music.youtube.com")
    ts, digest = h.removeprefix("SAPISIDHASH ").split("_")
    import hashlib
    assert digest == hashlib.sha1(f"{ts} sid https://music.youtube.com".encode()).hexdigest()


def test_relay_merges_refreshed_cookies_and_ignores_deletions(srv):
    srv.save_jar(JAR)
    assert srv.merge_set_cookies(["SIDCC=new; Domain=.youtube.com; Path=/; Secure",
                                  "__Secure-1PSIDTS=ts1; Domain=.youtube.com",
                                  "LOGIN_INFO=; Domain=.youtube.com; Max-Age=0",
                                  "NID=x; Domain=.google.com"])
    c = {x["name"]: x["value"] for x in srv.load_jar()}
    assert c["SIDCC"] == "new" and c["__Secure-1PSIDTS"] == "ts1" and c["LOGIN_INFO"] == "li" and c["NID"] == "g"


class _Resp:
    def __init__(self, status, headers=(), body=b"{}"):
        self.status, self.reason, self._h, self._b = status, "OK", list(headers), body

    def read(self, n=None):
        return self._b

    def getheaders(self):
        return self._h


def _fake_https(srv, monkeypatch, resp):
    sent = []

    class Conn:
        def __init__(self, host, timeout=None):
            self.host = host

        def request(self, method, path, body=None, headers=None):
            sent.append((self.host, method, path, dict(headers)))

        def getresponse(self):
            return resp

        def close(self):
            pass
    monkeypatch.setattr(srv.http.client, "HTTPSConnection", Conn)
    monkeypatch.setattr(srv, "GAP", (0, 0))
    return sent


def test_signed_in_requests_get_cookies_and_hash_on_the_relay_and_set_cookie_stays_there(srv, monkeypatch):
    srv.save_jar(JAR)
    sent = _fake_https(srv, monkeypatch, _Resp(200, [("Set-Cookie", "SIDCC=fresh; Domain=.youtube.com"),
                                                     ("Content-Type", "application/json")]))
    res = srv.forward({"url": "https://music.youtube.com/youtubei/v1/browse", "method": "POST", "auth": True,
                       "headers": {"cookie": "__Secure-3PAPISID=relay", "authorization": "SAPISIDHASH relay",
                                   "origin": "https://music.youtube.com"}})
    h = sent[0][3]
    assert "LOGIN_INFO=li" in h["Cookie"] and "relay" not in h["Cookie"]
    assert h["Authorization"].startswith("SAPISIDHASH ") and "relay" not in h["Authorization"]
    assert not any(k.lower() == "set-cookie" for k, _ in res["headers"])          # never sent to the server
    assert {x["name"]: x["value"] for x in srv.load_jar()}["SIDCC"] == "fresh"


def test_signed_in_request_without_a_sign_in_says_so(srv, monkeypatch):
    sent = _fake_https(srv, monkeypatch, _Resp(200))
    assert srv.forward({"url": "https://music.youtube.com/x", "auth": True})["error"] == "needs_signin"
    assert sent == []


def test_relay_notices_google_signing_it_out(srv, monkeypatch):
    srv.save_jar(JAR)
    _fake_https(srv, monkeypatch, _Resp(401))
    srv.state["signin"] = "signed_in"
    srv.rotate()
    assert srv.state["signin"] == "needs_signin"


def test_signin_opens_chrome_with_the_relays_own_profile(srv, monkeypatch):
    calls = []
    monkeypatch.setattr(srv.subprocess, "run", lambda args, **kw: calls.append(args))
    monkeypatch.setattr(srv, "_watch_signin", lambda: srv._chrome_lock.release())
    srv.state["signin"] = "needs_signin"
    assert srv.signin()["ok"]
    args = calls[0]
    assert args[:3] == ["open", "-na", "Google Chrome"]
    assert f"--user-data-dir={srv.PROFILE}" in args and "--use-mock-keychain" in args
    assert args[-1].startswith("https://accounts.google.com/")
    assert oct(srv.PROFILE.stat().st_mode & 0o777) == "0o700"


# --- the server side -----------------------------------------------------------------------------
def test_adapter_marks_signed_in_requests_and_never_sends_cookies(env, monkeypatch):
    db, relay, _, _ = env
    seen = fake_relay(monkeypatch, relay, lambda f: (200, [["Content-Type", "application/json"]], b'{"ok": 1}'))
    s = relay.session(signed_in=True)
    assert s.post("https://music.youtube.com/youtubei/v1/browse", json={"a": 1}).json() == {"ok": 1}
    assert seen[0]["auth"] is True
    s2 = relay.session()
    s2.post("https://music.youtube.com/youtubei/v1/search", json={})
    assert seen[1]["auth"] is False


def test_adapter_raises_blocked_and_signed_out(env, monkeypatch):
    db, relay, _, _ = env
    answers = [(403, [], b"unusual traffic", True), (401, [], b"{}")]
    fake_relay(monkeypatch, relay, lambda f: answers.pop(0))
    s = relay.session(signed_in=True)
    with pytest.raises(relay.Blocked):
        s.post("https://music.youtube.com/youtubei/v1/search", json={})
    with pytest.raises(relay.SignedOut):
        s.post("https://music.youtube.com/youtubei/v1/browse", json={})


def test_keepalive_saves_the_relays_sign_in_state(env, monkeypatch):
    db, relay, ytm, _ = env
    real = httpx.Client

    def transport(req):
        if req.url.path == "/keepalive":
            return httpx.Response(200, json={"ok": True, "signin": "signed_in", "rotated_at": 123, "last": 100})
        return httpx.Response(200, json={"ok": True, "signin": "signing_in"})
    monkeypatch.setattr(relay, "_http", lambda: real(base_url="http://relay.test", transport=httpx.MockTransport(transport)))
    with db.db() as con:
        st = relay.keepalive(con)
        assert st["online"] and st["signin"] == "signed_in" and st["keepalive_at"] == 123
        assert relay.signed_in(con)
        relay.start_signin(con)
        assert db.get(con, "ytm_relay")["signin"] == "signing_in"


# --- free writes in YTM ------------------------------------------------------------------------
class Inner:
    def __init__(self, fail=None):
        self.calls, self.fail = [], fail

    def _maybe(self, what):
        if self.fail and self.fail[0] == what:
            raise self.fail[1]

    def rate_song(self, vid, rating):
        self._maybe("rate")
        self.calls.append(("rate", vid, rating))
        return {}

    def add_playlist_items(self, pid, vids, duplicates=False):
        self._maybe("add")
        self.calls.append(("add", pid, list(vids), duplicates))
        return {"status": "STATUS_SUCCEEDED"}

    def create_playlist(self, name, desc, privacy_status="PRIVATE"):
        self._maybe("create")
        self.calls.append(("create", name, privacy_status))
        return "PLnew"


def yt_with(env, monkeypatch, inner, con):
    db, relay, ytm, _ = env
    headers(db, con)
    monkeypatch.setattr(ytm, "headers_client", lambda c: inner)
    y = ytm.YTM(con)
    api = []
    monkeypatch.setattr(y.api, "call", lambda *a, **kw: api.append(a) or {"id": "PLapi"})
    return y, api


def test_free_writes_use_no_quota_and_batch_by_100(env, monkeypatch):
    db, relay, ytm, _ = env
    inner = Inner()
    with db.db() as con:
        y, api = yt_with(env, monkeypatch, inner, con)
        assert y.free_writes
        y.like("v1")
        assert y.add_many("PL1", [f"v{i}" for i in range(ytm.ONE_BY_ONE + 50)])
        assert y.create_playlist("Road trip") == "PLnew"
    assert api == []
    adds = [c for c in inner.calls if c[0] == "add"]
    assert [len(c[2]) for c in adds] == [100] * 4 + [50] and all(c[3] is False for c in adds)
    assert ("rate", "v1", "LIKE") in inner.calls and ("create", "Road trip", "PRIVATE") in inner.calls
    with db.db() as con:
        assert ytm.quota(con)["used"] == 0


def test_free_write_failure_falls_back_to_the_official_api(env, monkeypatch):
    db, relay, ytm, _ = env
    inner = Inner(fail=("rate", relay.Blocked("slow down")))
    with db.db() as con:
        y, api = yt_with(env, monkeypatch, inner, con)
        y.like("v1")
        assert api and api[0][1] == "videos/rate"           # official API did it
        assert not y.free_writes and "slow down" in y.notes[0]
        assert y.add_many("PL1", ["a"]) is False            # caller adds one by one


def test_expired_sign_in_flags_setup_and_falls_back(env, monkeypatch):
    db, relay, ytm, _ = env
    inner = Inner(fail=("add", relay.SignedOut("expired")))
    with db.db() as con:
        y, api = yt_with(env, monkeypatch, inner, con)
        assert y.add_many("PL1", ["a", "b"]) is False
        assert db.get(con, "ytm_relay")["signin"] == "needs_signin"
        assert "signing in again" in y.notes[0]


def test_no_free_writes_without_relay_or_relay_sign_in(env, monkeypatch):
    db, relay, ytm, _ = env
    with db.db() as con:
        headers(db, con, ok=False)
        monkeypatch.setattr(ytm, "headers_client", lambda c: Inner())
        assert not ytm.YTM(con).free_writes
        headers(db, con, ok=True)
        monkeypatch.setattr(relay, "URL", "")
        assert not ytm.YTM(con).free_writes


def test_previews_never_search(env, monkeypatch):
    db, relay, ytm, _ = env
    with db.db() as con:
        y = ytm.YTM(con)
        y.preview = True
        with pytest.raises(ytm.SearchSkipped):
            y.search_songs("Clocks Coldplay")


class FlakySearch:
    def __init__(self, fails):
        self.fails, self.calls = fails, 0

    def search(self, q, filter=None, limit=10):
        self.calls += 1
        if self.calls <= self.fails:
            raise RuntimeError("Server returned HTTP 500")
        return [{"videoId": "v1", "title": "Clocks", "artists": [{"name": "Coldplay"}]}]


def _searcher(ytm, con, monkeypatch, client):
    monkeypatch.setattr(ytm.time, "sleep", lambda s: None)
    monkeypatch.setattr(ytm.YTM, "_signed_out_search", lambda self, *a: [])
    y = ytm.YTM(con)
    y._hdr, y._hdr_tried, y._inner = client, True, object()
    return y


def test_one_youtube_error_does_not_end_the_searches(env, monkeypatch):
    db, relay, ytm, _ = env
    with db.db() as con:
        y = _searcher(ytm, con, monkeypatch, FlakySearch(1))
        assert [t["id"] for t in y.search_songs("Clocks")] == ["v1"]      # tried again
        y = _searcher(ytm, con, monkeypatch, FlakySearch(3))
        with pytest.raises(ytm.SearchSkipped):
            y.search_songs("Clocks")                                      # only this song waits
        assert [t["id"] for t in y.search_songs("Clocks")] == ["v1"]
        assert y._inner is not None and not y.notes and y._search_fails == 0


def test_searches_that_keep_failing_stop_but_adding_goes_on(env, monkeypatch):
    db, relay, ytm, _ = env
    with db.db() as con:
        y = _searcher(ytm, con, monkeypatch, FlakySearch(999))
        y.allow_search = False
        for _i in range(ytm.YTM.SEARCH_FAILS):
            with pytest.raises(ytm.SearchSkipped):
                y.search_songs("Clocks")
        assert y._hdr is None and y._inner is not None and "kept failing" in y.notes[0]


def test_free_searches_that_drop_out_are_not_paid_for(env, monkeypatch):
    """Dec 24: a run fell back to the official search mid-way, spent 8,800 units and crashed on 429."""
    db, relay, ytm, _ = env
    with db.db() as con:
        client = FlakySearch(0)
        y = _searcher(ytm, con, monkeypatch, client)
        monkeypatch.setattr(y.api, "call", lambda *a, **kw: pytest.fail("no official search"))
        y.search_songs("Clocks")
        client.search = lambda *a, **kw: (_ for _ in ()).throw(relay.RelayError("offline"))
        for kind in ("songs", "videos"):
            with pytest.raises(ytm.SearchSkipped):
                y.search_songs("Yellow", kind=kind)


def test_too_many_searches_a_minute_only_skip_the_song(env, monkeypatch):
    db, relay, ytm, _ = env
    with db.db() as con:
        y = _searcher(ytm, con, monkeypatch, None)

        def limited(*a, **kw):
            raise ytm.YTMError("YouTube API 429 rateLimitExceeded: Search Queries per minute")
        monkeypatch.setattr(y.api, "call", limited)
        with pytest.raises(ytm.SearchSkipped):
            y.search_songs("Clocks")


def test_a_song_without_a_title_is_never_searched(env):
    db, relay, ytm, _ = env
    from musicsync import matching

    class NoSearch:
        def __getattr__(self, name):
            pytest.fail(f"used {name}")
    with db.db() as con:
        gone = {"id": "s1", "title": "", "artists": [], "duration_ms": 0}
        assert matching.find(con, "spotify", gone, NoSearch(), NoSearch()) == (None, "none")


def test_relay_trouble_still_stops_searches_at_once(env, monkeypatch):
    db, relay, ytm, _ = env
    client = FlakySearch(0)
    client.search = lambda *a, **kw: (_ for _ in ()).throw(relay.Blocked("429"))
    with db.db() as con:
        y = _searcher(ytm, con, monkeypatch, client)
        y.allow_search = False
        with pytest.raises(ytm.SearchSkipped):
            y.search_songs("Clocks")
        assert y._hdr is None and y._inner is None


# --- the sync with free writes -----------------------------------------------------------------
class FreeYt(Yt):
    free_writes = True

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.batches = []

    def add_many(self, pid, vids):
        self.batches.append((pid, list(vids)))
        self.lists[pid]["items"] += [t for t in self.catalog if t["id"] in vids]
        return True


def test_sync_batches_playlist_adds_and_ignores_the_quota(env, monkeypatch):
    db, relay, ytm, sync = env
    ss = [T(f"s{i}", f"Song {i}") for i in range(5)]
    sp = Sp(lists={"p1": {"name": "Mix", "items": list(ss)}}, catalog=ss)
    yt = FreeYt(lists={"y1": {"name": "Mix", "items": []}}, catalog=[T(f"v{i}", f"Song {i}") for i in range(5)])
    with db.db() as con:
        me(db, con)
        link(con, "p1", "y1", "Mix")
        for i in range(5):
            cache(con, "spotify", f"s{i}", f"v{i}")
        run = sync.Run(con, dry_run=False)
        run.free_writes = True
        run.quota_out = True          # the official allowance is spent: free writes still go
        sync.sync_playlists(run, sp, yt)
    assert yt.batches == [("y1", ["v0", "v1", "v2", "v3", "v4"])]
    assert run.counts["ytm_done"] == 5 and not run.counts.get("ytm_pending")


def test_sync_partial_batch_continues_one_by_one(env, monkeypatch):
    db, relay, ytm, sync = env

    class Half(FreeYt):
        def add_many(self, pid, vids):
            self.lists[pid]["items"] += [t for t in self.catalog if t["id"] in vids[:2]]
            raise ytm.PartialAdd(2)
    ss = [T(f"s{i}", f"Song {i}") for i in range(4)]
    sp = Sp(lists={"p1": {"name": "Mix", "items": list(ss)}}, catalog=ss)
    yt = Half(lists={"y1": {"name": "Mix", "items": []}}, catalog=[T(f"v{i}", f"Song {i}") for i in range(4)])
    with db.db() as con:
        me(db, con)
        link(con, "p1", "y1", "Mix")
        for i in range(4):
            cache(con, "spotify", f"s{i}", f"v{i}")
        run = sync.Run(con, dry_run=False)
        run.free_writes = True
        sync.sync_playlists(run, sp, yt)
    assert yt.adds("y1") == ["v2", "v3"] and run.counts["ytm_done"] == 4


def test_preview_with_relay_estimates_minutes_not_days(env, monkeypatch):
    db, relay, ytm, sync = env
    s1, s2 = T("s1", "Yellow"), T("s2", "Clocks")
    sp = Sp(liked=[s1, s2], catalog=[s1, s2], forbid_writes=True)
    yt = FreeYt(catalog=[T("v1", "Yellow")], forbid_writes=True)
    with db.db() as con:
        me(db, con)
        cache(con, "spotify", "s1", "v1")
    install(monkeypatch, sync, sp, yt)
    status, s = summary(db, sync.run_sync(True))
    assert status == "ok" and s["ytm_free"] == 1 and s["ytm_days"] == 0 and s["ytm_minutes"] >= 1
    assert any("home relay" in n for n in s["notes"])


# --- 'already exists' and unlikeable videos (Dec 13 run: 15 x 409, 1 x videoRatingDisabled) -----
def test_already_in_playlist_counts_as_done_and_cant_rate_is_remembered(env, monkeypatch):
    db, relay, ytm, _ = env
    monkeypatch.setattr(relay, "URL", "")
    with db.db() as con:
        y = ytm.YTM(con)

        def call(method, path, *a, **kw):
            if path == "playlistItems":
                raise ytm.YTMError("YouTube API 409 alreadyExists: Requested entity already exists")
            raise ytm.YTMError("YouTube API 403 videoRatingDisabled: ratings disabled")
        monkeypatch.setattr(y.api, "call", call)
        y.add_one("PL1", "v1")                      # no error: it is already there
        with pytest.raises(ytm.YTMError):
            y.like("v9")
        assert db.get(con, "ytm_no_rate") == ["v9"]


def test_sync_skips_videos_already_in_the_playlist_and_unlikeable_ones(env, monkeypatch):
    db, relay, ytm, sync = env

    class RawYt(Yt):
        def present(self, pid):
            return {"v0"} if pid == "y1" else set()   # in the playlist, but deleted/private: no details
    ss = [T(f"s{i}", f"Song {i}") for i in range(2)]
    sp = Sp(liked=[T("s5", "Liked")], lists={"p1": {"name": "Mix", "items": list(ss)}}, catalog=ss)
    yt = RawYt(lists={"y1": {"name": "Mix", "items": []}}, catalog=[T(f"v{i}", f"Song {i}") for i in range(2)])
    with db.db() as con:
        me(db, con)
        link(con, "p1", "y1", "Mix")
        for i in range(2):
            cache(con, "spotify", f"s{i}", f"v{i}")
        cache(con, "spotify", "s5", "v5")
        db.put(con, "ytm_no_rate", ["v5"])
        one_pass(sync, con, sp, yt)
    assert yt.adds("y1") == ["v1"] and yt.likes_done() == []


def test_adapter_retries_a_slow_or_dropped_request(env, monkeypatch):
    """One YouTube timeout on the Mac must not send the whole run to the official API."""
    db, relay, _, _ = env
    real = httpx.Client
    monkeypatch.setattr(relay, "RETRY_WAITS", (0, 0, 0))
    calls = []

    def transport(req):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(200, json={"status": 0, "error": "TimeoutError"})
        if len(calls) == 2:
            raise httpx.ConnectError("dropped")
        return httpx.Response(200, json={"status": 200, "reason": "OK", "headers": [["Content-Type", "application/json"]],
                                         "body": base64.b64encode(b'{"ok": 1}').decode()})
    monkeypatch.setattr(relay, "_http", lambda: real(base_url="http://relay.test", transport=httpx.MockTransport(transport)))
    s = relay.session(signed_in=True)
    assert s.post("https://music.youtube.com/youtubei/v1/browse", json={}).json() == {"ok": 1}
    assert len(calls) == 3
    calls.clear()
    monkeypatch.setattr(relay, "_http", lambda: real(base_url="http://relay.test", transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"status": 0, "error": "TimeoutError"}))))
    with pytest.raises(relay.RelayError):
        relay.session(signed_in=True).post("https://music.youtube.com/youtubei/v1/browse", json={})


def test_run_goes_back_to_the_relay_after_it_was_offline(env, monkeypatch):
    db, relay, ytm, _ = env
    with db.db() as con:
        y = ytm.YTM.__new__(ytm.YTM)
        y.con, y.notes = con, []
        y._inner, y._hdr, y._retry_at = object(), object(), 0.0
        y._hdr_tried = y._inner_tried = True
        y._inner_failed(relay.RelayError("relay: TimeoutError"), "write")
        assert y._inner is None and y._retry_at > 0
        y._maybe_retry_relay()
        assert y._inner_tried                     # not yet: waits a few minutes
        y._retry_at = 1.0
        y._maybe_retry_relay()
        assert not y._inner_tried and not y._hdr_tried and y._retry_at == 0


def test_relay_recovers_a_jar_google_signed_out_from_its_profile(monkeypatch):
    m = _relay_module()
    calls = []
    monkeypatch.setattr(m, "rotate", lambda: m.state.update(signin="needs_signin", signin_error="signed out by Google"))

    def refresh(inject=True):
        calls.append(inject)
        m.state.update(signin="signed_in")
    monkeypatch.setattr(m, "refresh", refresh)
    monkeypatch.setattr(m, "probe", lambda: True)
    st = m.keepalive()
    assert calls == [False] and st["signin"] == "signed_in" and st["signin_error"] is None
    monkeypatch.setattr(m, "rotate", lambda: m.state.update(signin="needs_signin", signin_error="signed out by Google"))
    m.keepalive()
    assert calls == [False]          # not again within half an hour


def test_relay_notices_youtube_answering_signed_out_while_cookies_look_fine(monkeypatch):
    m = _relay_module()
    calls, answers = [], [False, True]      # the jar's session ended; the profile's own sign-in renews it
    monkeypatch.setattr(m, "rotate", lambda: m.state.update(signin="signed_in"))
    monkeypatch.setattr(m, "refresh", lambda inject=True: (calls.append(inject), m.state.update(signin="signed_in")))
    monkeypatch.setattr(m, "probe", lambda: answers.pop(0))
    st = m.keepalive()
    assert calls == [False] and st["signin"] == "signed_in" and st["signin_error"] is None


def test_relay_stays_signed_out_when_the_profile_cannot_renew(monkeypatch):
    m = _relay_module()
    monkeypatch.setattr(m, "rotate", lambda: m.state.update(signin="signed_in"))
    monkeypatch.setattr(m, "refresh", lambda inject=True: m.state.update(signin="signed_in"))
    monkeypatch.setattr(m, "probe", lambda: False)
    st = m.keepalive()
    assert st["signin"] == "needs_signin" and st["signin_error"] == "signed out by Google"


def test_relay_probe_reads_logged_in_from_the_page(monkeypatch):
    import base64
    m = _relay_module()
    for page, want in ((b'..."LOGGED_IN":true,...', True), (b'"LOGGED_IN":false,', False), (b"<html>", None)):
        monkeypatch.setattr(m, "forward", lambda req, page=page: {"status": 200, "body": base64.b64encode(page).decode()})
        assert m.probe() is want


def test_signed_out_answer_from_youtube_marks_the_relay_signed_out(env):
    db, relay, ytm, _ = env
    with db.db() as con:
        y = ytm.YTM.__new__(ytm.YTM)
        y.con, y.notes, y._inner = con, [], object()
        y._inner_failed(KeyError("... 'signInEndpoint': {'hack': True} ..."), "library read")
        assert "signing in again" in y.notes[0]
        assert db.get(con, "ytm_relay")["signin"] == "needs_signin"


def test_library_is_read_through_the_relay_when_signed_in(env, monkeypatch):
    db, relay, ytm, _ = env

    class Inner:
        def get_liked_songs(self, limit=None):
            return {"tracks": [{"videoId": "v1", "title": "Yellow", "artists": [{"name": "Coldplay"}], "duration_seconds": 266}]}

        def get_library_playlists(self, limit=None):
            return [{"playlistId": "LM"}, {"playlistId": "PLmine", "title": "Gym"}, {"playlistId": "PLtheirs"}]

        def get_playlist(self, pid, limit=None):
            tracks = [{"videoId": "v2", "title": "Clocks", "artists": [{"name": "Coldplay"}]}, {"videoId": "v2", "title": "Clocks"}]
            return {"owned": pid == "PLmine", "title": "Gym", "tracks": tracks}
    with db.db() as con:
        y = ytm.YTM.__new__(ytm.YTM)
        y.con, y.notes, y.preview = con, [], False
        y._inner, y._inner_tried, y._retry_at, y._hdr_tried = Inner(), True, 0.0, True
        y._items, y._lists, y._raw, y._index, y.stale_at = {}, None, {}, None, 123
        assert y._load_via_relay()
        assert [p["playlistId"] for p in y._lists] == ["PLmine"] and y.stale_at is None
        assert [t["id"] for t in y._items["PLmine"]] == ["v2"] and y._items[ytm.LIKED][0]["title"] == "Yellow"
        assert db.get(con, "ytm_library")["cost"] == 0


def _reader(ytm, con, liked, playlists):
    class Inner:
        def get_liked_songs(self, limit=None):
            return {"tracks": [{"videoId": f"v{i}", "title": f"S{i}", "artists": [{"name": "A"}]} for i in range(liked)]}

        def get_library_playlists(self, limit=None):
            return [{"playlistId": p, "title": p} for p in playlists]

        def get_playlist(self, pid, limit=None):
            return {"owned": True, "title": pid, "tracks": []}
    y = ytm.YTM.__new__(ytm.YTM)
    y.con, y.notes, y.preview, y._hdr = con, [], False, None
    y._inner, y._inner_tried, y._retry_at, y._hdr_tried = Inner(), True, 0.0, True
    y._items, y._lists, y._raw, y._index, y.stale_at = {}, None, {}, None, None
    return y


def test_one_odd_answer_does_not_end_the_library_read(env, monkeypatch):
    """Dec 24: a single KeyError in one read left 56 changes for the next day."""
    db, relay, ytm, _ = env
    monkeypatch.setattr(ytm.time, "sleep", lambda s: None)
    with db.db() as con:
        y = _reader(ytm, con, 3, ["PL1"])
        good, calls = y._inner.get_playlist, []

        def flaky(pid, limit=None):
            calls.append(pid)
            if len(calls) == 1:
                raise KeyError("contents")
            return good(pid)
        y._inner.get_playlist = flaky
        assert y._load_via_relay() and calls == ["PL1", "PL1"] and not y.notes


def test_half_a_library_from_the_relay_is_refused(env):
    """Dec 22: the sign-in dropped mid-read; 0 playlists and half the likes were taken as real."""
    db, relay, ytm, _ = env
    pls = [f"PL{i}" for i in range(10)]
    with db.db() as con:
        for p in pls:
            con.execute("INSERT INTO playlist_links (spotify_id, ytm_id, name, created) VALUES (?,?,?,0)", ("s" + p, p, p))
        saved = {"at": 1, "cost": 0, "lists": [], "items": {ytm.LIKED: [f"v{i}" for i in range(200)]}}
        db.put(con, "ytm_library", saved)
        for liked, lists in ((200, []), (200, pls[:4]), (100, pls)):
            y = _reader(ytm, con, liked, lists)
            assert not y._load_via_relay()
            assert "only part" in y.notes[0] and y._inner is None and y._lists is None
            assert db.get(con, "ytm_library") == saved      # the last good copy stays
        y = _reader(ytm, con, 190, pls[1:])                 # a few changes of your own are fine
        assert y._load_via_relay() and len(y._lists) == 9


def test_a_like_only_one_route_shows_is_not_an_unlike(env):
    """The official API lists plain videos the relay leaves out; switching routes is no un-like."""
    db, relay, ytm, sync = env
    from musicsync import sync
    with db.db() as con:
        def read(route, ids):
            y = _reader(ytm, con, 0, [])
            y._items = {ytm.LIKED: [{"id": i, "title": i, "artists": ["A"]} for i in ids]}
            y._note_likes(route)
            sync.record_likes(con, "ytm", y._items[ytm.LIKED], seen_before=y.liked_before)
            return {r[0] for r in con.execute("SELECT track_id FROM likes WHERE removed_at IS NOT NULL")}
        assert read("api", ["a", "b", "video"]) == set()
        assert read("relay", ["a", "b"]) == set()        # never shown by the relay
        assert read("relay", ["a"]) == {"b"}             # the relay had it, now it is gone: taken back
        assert read("api", ["a"]) == {"b", "video"}


def test_an_answer_to_a_stranger_counts_as_signed_out(env, monkeypatch):
    """Dec 23: the session ended halfway through a read; the last 22 playlists came back "not yours"."""
    import base64
    import httpx
    import requests
    db, relay, ytm, _ = env

    def answer(flag):
        body = '{"responseContext": {"serviceTrackingParams": [{"params": [{"key": "logged_in", "value": "%s"}]}]}}' % flag
        return httpx.Response(200, json={"status": 200, "body": base64.b64encode(body.encode()).decode()})
    req = requests.Request("POST", "https://music.youtube.com/youtubei/v1/browse", data=b"{}").prepare()
    for signed, flag, refused in ((True, "0", True), (True, "1", False), (False, "0", False)):
        a = relay.RelayAdapter(signed)
        monkeypatch.setattr(a.http, "post", lambda *x, flag=flag, **k: answer(flag))
        if refused:
            with pytest.raises(relay.SignedOut):
                a.send(req)
        else:
            assert a.send(req).status_code == 200
