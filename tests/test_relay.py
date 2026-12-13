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
    db.put(con, "ytm_headers", {"cookie": COOKIE, "x-goog-authuser": "0", "origin": "https://music.youtube.com"})
    db.put(con, "ytm_headers_check", {"ok": ok, "error": None, "at": time.time()})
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


# --- cookies -----------------------------------------------------------------------------------
def test_refreshed_cookies_are_merged_and_deletions_ignored(env):
    db, relay, _, _ = env
    with db.db() as con:
        headers(db, con)
        assert relay.merge_cookies(con, ["SIDCC=new; Domain=.youtube.com; Path=/; Secure",
                                         "__Secure-1PSIDTS=ts1; Domain=.youtube.com; Path=/",
                                         "LOGIN_INFO=; Domain=.youtube.com; Max-Age=0",
                                         "NID=g; Domain=.google.com",
                                         "__Host-GAPS=x; Path=/; Secure"])
        c = relay.parse_cookie(db.get(con, "ytm_headers")["cookie"])
    assert c["SIDCC"] == "new" and c["__Secure-1PSIDTS"] == "ts1"
    assert c["LOGIN_INFO"] == "li"             # a deletion never wipes the sign-in
    assert "NID" not in c and "__Host-GAPS" not in c


def test_adapter_sends_the_current_stored_cookie_and_saves_new_ones(env, monkeypatch):
    db, relay, _, _ = env
    seen = fake_relay(monkeypatch, relay, lambda f: (200, [["Set-Cookie", "SIDCC=fresh; Domain=.youtube.com"],
                                                           ["Content-Type", "application/json"]], b'{"ok": 1}'))
    with db.db() as con:
        headers(db, con)
        s = relay.session(con, signed_in=True)
        r = s.post("https://music.youtube.com/youtubei/v1/browse", json={"a": 1}, headers={"Cookie": "stale=1"})
        assert r.json() == {"ok": 1}
        sent = seen[0]["headers"]
        assert "stale=1" not in json.dumps(sent) and "LOGIN_INFO=li" in sent["Cookie"]
        assert relay.parse_cookie(db.get(con, "ytm_headers")["cookie"])["SIDCC"] == "fresh"
        s.post("https://music.youtube.com/youtubei/v1/browse", json={})
        assert "SIDCC=fresh" in seen[1]["headers"]["Cookie"]


def test_adapter_raises_blocked_and_signed_out(env, monkeypatch):
    db, relay, _, _ = env
    answers = [(403, [], b"unusual traffic", True), (401, [], b"{}")]
    fake_relay(monkeypatch, relay, lambda f: answers.pop(0))
    with db.db() as con:
        headers(db, con)
        s = relay.session(con, signed_in=True)
        with pytest.raises(relay.Blocked):
            s.post("https://music.youtube.com/youtubei/v1/search", json={})
        with pytest.raises(relay.SignedOut):
            s.post("https://music.youtube.com/youtubei/v1/browse", json={})


def test_keepalive_rotates_and_flags_an_expired_sign_in(env, monkeypatch):
    db, relay, ytm, _ = env
    answers = [(200, [["Set-Cookie", "__Secure-3PSIDTS=r1; Domain=.youtube.com"]], b""), (401, [], b"")]
    seen = fake_relay(monkeypatch, relay, lambda f: answers.pop(0))
    with db.db() as con:
        headers(db, con)
        st = relay.keepalive(con)
        assert st["online"] and st["keepalive_at"] and not st["keepalive_error"]
        assert seen[0]["url"] == relay.ROTATE_URL and seen[0]["method"] == "POST"
        assert relay.parse_cookie(db.get(con, "ytm_headers")["cookie"])["__Secure-3PSIDTS"] == "r1"
        st = relay.keepalive(con)
        assert "expired" in st["keepalive_error"]
        assert db.get(con, "ytm_headers_check")["expired"] and not ytm.headers_ok(con)


def test_keepalive_without_sign_in_only_checks_health(env, monkeypatch):
    db, relay, _, _ = env
    seen = fake_relay(monkeypatch, relay, lambda f: (200, [], b""))
    with db.db() as con:
        st = relay.keepalive(con)
    assert st["online"] and seen == []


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
        assert y.add_many("PL1", [f"v{i}" for i in range(250)])
        assert y.create_playlist("Road trip") == "PLnew"
    assert api == []
    adds = [c for c in inner.calls if c[0] == "add"]
    assert [len(c[2]) for c in adds] == [100, 100, 50] and all(c[3] is False for c in adds)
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
        assert db.get(con, "ytm_headers_check")["expired"]
        assert "paste it again" in y.notes[0]


def test_no_free_writes_without_relay_or_with_a_failed_check(env, monkeypatch):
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
