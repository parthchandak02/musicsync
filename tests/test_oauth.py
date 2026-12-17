"""The Claude connector's sign-in: discovery, registration (DCR and CIMD), consent, PKCE, tokens, /mcp."""
import base64
import hashlib
import importlib
import json
import re
import secrets
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

BASE = "https://music.example.com"
MCP = BASE + "/mcp"
CB = "https://claude.ai/api/mcp/auth_callback"
# Made up on every run, so no sign-in value is ever written into the repo.
TEST_LOGIN = secrets.token_urlsafe(18)
OTHER_LOGIN = secrets.token_urlsafe(18)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("MUSICSYNC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MUSICSYNC_AUTH", "password")
    monkeypatch.setenv("MUSICSYNC_PASSWORD", TEST_LOGIN)
    monkeypatch.setenv("MUSICSYNC_SCHEDULER", "0")
    monkeypatch.setenv("MUSICSYNC_BASE_URL", BASE)
    monkeypatch.delenv("MUSICSYNC_MCP", raising=False)
    monkeypatch.delenv("MUSICSYNC_SECRET_KEY", raising=False)
    from musicsync import config, db, jobs, matching, mcp_server, oauth, spotify, sync, web, ytm
    for m in (db, config, matching, spotify, ytm, sync, jobs, oauth, mcp_server, web):
        importlib.reload(m)
    with TestClient(web.app, base_url=BASE) as c:
        yield c, oauth, db


def pkce():
    v = "v" * 20 + "erifier-0123456789-abcdefghij"
    return v, base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b"=").decode()


def register(c, uris=(CB,)):
    r = c.post("/oauth/register", json={"client_name": "Claude", "redirect_uris": list(uris)})
    assert r.status_code == 201, r.text
    return r.json()["client_id"]


def login(c):
    r = c.post("/login", data={"password": TEST_LOGIN, "next": "/"}, follow_redirects=False)
    assert r.status_code == 303


def authorize(c, client_id, challenge, redirect=CB, state="st8", allow=True, **extra):
    params = {"response_type": "code", "client_id": client_id, "redirect_uri": redirect, "code_challenge": challenge,
              "code_challenge_method": "S256", "state": state, "resource": MCP, **extra}
    r = c.get("/oauth/authorize", params=params, follow_redirects=False)
    assert r.status_code == 200, r.text
    rid = re.search(r'name="rid" value="([^"]+)"', r.text).group(1)
    r = c.post("/oauth/authorize", data={"rid": rid, "decision": "allow" if allow else "deny"}, follow_redirects=False)
    assert r.status_code == 303
    return r.headers["location"]


def full_flow(c):
    cid = register(c)
    login(c)
    v, ch = pkce()
    loc = authorize(c, cid, ch)
    q = parse_qs(urlsplit(loc).query)
    r = c.post("/oauth/token", data={"grant_type": "authorization_code", "code": q["code"][0], "redirect_uri": CB,
                                     "client_id": cid, "code_verifier": v, "resource": MCP})
    assert r.status_code == 200, r.text
    return cid, r.json()


def mcp_call(c, token, method, params=None, id=1, version="2025-06-18"):
    return c.post("/mcp", headers={"authorization": f"Bearer {token}", "accept": "application/json, text/event-stream",
                                   "mcp-protocol-version": version, "content-type": "application/json"},
                  json={"jsonrpc": "2.0", "id": id, "method": method, "params": params or {}})


# --- discovery ----------------------------------------------------------------------------------
def test_discovery_documents(env):
    c, *_ = env
    for path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"):
        d = c.get(path).json()
        assert d["resource"] == MCP and d["authorization_servers"] == [BASE]
    a = c.get("/.well-known/oauth-authorization-server").json()
    assert a["issuer"] == BASE and a["code_challenge_methods_supported"] == ["S256"]
    assert a["client_id_metadata_document_supported"] is True and "none" in a["token_endpoint_auth_methods_supported"]
    assert a["token_endpoint"] == BASE + "/oauth/token" and a["registration_endpoint"] == BASE + "/oauth/register"


def test_mcp_without_token_is_401_with_resource_metadata(env):
    c, *_ = env
    r = c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 401
    assert f'resource_metadata="{BASE}/.well-known/oauth-protected-resource"' in r.headers["www-authenticate"]
    r = c.post("/mcp", headers={"authorization": "Bearer nope"}, json={})
    assert r.status_code == 401 and 'error="invalid_token"' in r.headers["www-authenticate"]


def test_connector_paths_skip_cookie_and_origin_checks(env):
    c, *_ = env
    r = c.post("/oauth/register", json={"redirect_uris": [CB]}, headers={"origin": "https://claude.ai"})
    assert r.status_code == 201
    r = c.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": "x"}, headers={"origin": "https://claude.ai"})
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"


# --- registration -------------------------------------------------------------------------------
def test_dcr_refuses_foreign_redirects(env):
    c, *_ = env
    for bad in ("https://evil.example/cb", "http://localhost:3000/other", "http://10.0.0.1/callback"):
        r = c.post("/oauth/register", json={"redirect_uris": [bad]})
        assert r.status_code == 400 and r.json()["error"] == "invalid_redirect_uri"
    assert register(c, ["http://localhost:5555/callback", "http://127.0.0.1/callback"])


def test_cimd_client(env, monkeypatch):
    c, oauth, db = env
    url = "https://claude.ai/oauth/claude-code-client-metadata"
    monkeypatch.setattr(oauth, "fetch_cimd", lambda u: {"client_id": u, "client_name": "Claude Code",
                                                         "redirect_uris": ["http://localhost/callback", "http://127.0.0.1/callback"]})
    login(c)
    v, ch = pkce()
    r = c.get("/oauth/authorize", params={"response_type": "code", "client_id": url, "redirect_uri": "http://localhost:43123/callback",
                                          "code_challenge": ch, "code_challenge_method": "S256", "state": "s"})
    assert r.status_code == 200 and "claude.ai" in r.text      # the host is shown, not the claimed name
    assert "form-action 'self' http://localhost:43123" in r.headers["content-security-policy"]
    loc = authorize(c, url, ch, redirect="http://localhost:43123/callback")
    assert loc.startswith("http://localhost:43123/callback?code=")
    # a redirect the document does not list
    r = c.get("/oauth/authorize", params={"response_type": "code", "client_id": url, "redirect_uri": CB,
                                          "code_challenge": ch, "code_challenge_method": "S256"})
    assert r.status_code == 400


def test_cimd_document_checks(env, monkeypatch):
    _, oauth, _ = env
    with pytest.raises(oauth.ClientError):
        oauth.fetch_cimd("http://claude.ai/x")          # https only
    with pytest.raises(oauth.ClientError):
        oauth.fetch_cimd("https://localhost/meta")      # SSRF: not a public address


# --- authorize, tokens --------------------------------------------------------------------------
def test_authorize_needs_sign_in_and_keeps_the_query(env):
    c, *_ = env
    cid = register(c)
    _, ch = pkce()
    r = c.get("/oauth/authorize", params={"response_type": "code", "client_id": cid, "redirect_uri": CB,
                                          "code_challenge": ch, "code_challenge_method": "S256", "state": "x"},
              follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login?next=/oauth/authorize%3F")
    nxt = parse_qs(urlsplit(r.headers["location"]).query)["next"][0]
    r = c.post("/login", data={"password": TEST_LOGIN, "next": nxt}, follow_redirects=False)
    assert r.headers["location"] == nxt


def test_authorize_rejects_plain_pkce_and_bad_resource(env):
    c, *_ = env
    cid = register(c)
    login(c)
    r = c.get("/oauth/authorize", params={"response_type": "code", "client_id": cid, "redirect_uri": CB,
                                          "code_challenge": "abc", "code_challenge_method": "plain", "state": "s"},
              follow_redirects=False)
    assert "error=invalid_request" in r.headers["location"] and "state=s" in r.headers["location"]
    _, ch = pkce()
    r = c.get("/oauth/authorize", params={"response_type": "code", "client_id": cid, "redirect_uri": CB, "code_challenge": ch,
                                          "code_challenge_method": "S256", "resource": "https://other.example/mcp"},
              follow_redirects=False)
    assert "error=invalid_target" in r.headers["location"]


def test_deny(env):
    c, *_ = env
    cid = register(c)
    login(c)
    _, ch = pkce()
    assert "error=access_denied" in authorize(c, cid, ch, allow=False)


def test_full_flow_tools_list_and_refresh_rotation(env):
    c, oauth, db = env
    cid, tok = full_flow(c)
    assert tok["token_type"] == "Bearer" and tok["expires_in"] == 3600 and tok["refresh_token"]
    r = mcp_call(c, tok["access_token"], "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                                        "clientInfo": {"name": "t", "version": "1"}})
    assert r.status_code == 200, r.text
    assert "Music sync" in json.dumps(r.json())
    r = mcp_call(c, tok["access_token"], "tools/list", id=2)
    names = {t["name"] for t in r.json()["result"]["tools"]}
    assert {"search_music", "like_everywhere", "sync_status", "spotify_play", "ytm_remove_from_playlist"} <= names
    by = {t["name"]: t for t in r.json()["result"]["tools"]}
    assert by["sync_status"]["annotations"]["readOnlyHint"] is True
    assert by["unlike_everywhere"]["annotations"]["destructiveHint"] is True
    assert by["like_everywhere"]["annotations"]["destructiveHint"] is False
    # refresh rotates: the new one works, the old one is spent
    r = c.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"], "client_id": cid})
    new = r.json()
    assert r.status_code == 200 and new["refresh_token"] != tok["refresh_token"]
    r = c.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"], "client_id": cid})
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"
    assert mcp_call(c, new["access_token"], "tools/list").status_code == 200
    # only hashes are stored
    with db.db() as con:
        stored = {r[0] for r in con.execute("SELECT token_hash FROM oauth_tokens")}
    assert new["access_token"] not in stored and oauth._hash(new["access_token"]) in stored


def test_modern_protocol_request(env):
    c, *_ = env
    _, tok = full_flow(c)
    r = c.post("/mcp", headers={"authorization": f"Bearer {tok['access_token']}", "accept": "application/json, text/event-stream",
                                "mcp-protocol-version": "2026-07-28", "mcp-method": "tools/list", "content-type": "application/json"},
               json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {
                   "_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
                             "io.modelcontextprotocol/clientInfo": {"name": "t", "version": "1"},
                             "io.modelcontextprotocol/clientCapabilities": {}}}})
    assert r.status_code == 200, r.text
    assert "search_music" in r.text


def test_code_is_single_use_and_needs_the_verifier(env):
    c, *_ = env
    cid = register(c)
    login(c)
    v, ch = pkce()
    code = parse_qs(urlsplit(authorize(c, cid, ch)).query)["code"][0]
    bad = c.post("/oauth/token", data={"grant_type": "authorization_code", "code": code, "redirect_uri": CB,
                                       "client_id": cid, "code_verifier": "w" * 50})
    assert bad.json()["error"] == "invalid_grant"
    again = c.post("/oauth/token", data={"grant_type": "authorization_code", "code": code, "redirect_uri": CB,
                                         "client_id": cid, "code_verifier": v})
    assert again.json()["error"] == "invalid_grant"      # a failed try spends the code too


def test_disconnect_all_and_password_change_end_tokens(env, monkeypatch):
    c, oauth, db = env
    _, tok = full_flow(c)
    page = c.get("/setup").text
    assert "Claude" in page and "claude.ai" in page and "Disconnect all" in page
    r = c.post("/setup/claude-disconnect", data={}, headers={"origin": BASE}, follow_redirects=False)
    assert r.status_code == 303
    assert mcp_call(c, tok["access_token"], "tools/list").status_code == 401
    assert c.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"]}).status_code == 400
    _, tok2 = full_flow(c)
    from musicsync import config
    monkeypatch.setattr(config, "PASSWORD", secrets.token_urlsafe(16))
    assert mcp_call(c, tok2["access_token"], "tools/list").status_code == 401


def test_mcp_can_be_turned_off(tmp_path, monkeypatch):
    monkeypatch.setenv("MUSICSYNC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MUSICSYNC_AUTH", "password")
    monkeypatch.setenv("MUSICSYNC_PASSWORD", OTHER_LOGIN)
    monkeypatch.setenv("MUSICSYNC_SCHEDULER", "0")
    monkeypatch.setenv("MUSICSYNC_MCP", "0")
    from musicsync import config, db, web
    for m in (db, config, web):
        importlib.reload(m)
    with TestClient(web.app, base_url=BASE) as c:
        assert c.post("/mcp", json={}, follow_redirects=False).status_code == 401   # the cookie guard, no MCP
        assert c.get("/.well-known/oauth-authorization-server", follow_redirects=False).status_code == 303
    monkeypatch.delenv("MUSICSYNC_MCP")
    importlib.reload(config)
    importlib.reload(web)


# --- hardening (Dec 16) -------------------------------------------------------------------------
def test_only_claude_hosts_as_client_metadata(env, monkeypatch):
    c, oauth, _ = env
    fetched = []
    monkeypatch.setattr(oauth.httpx, "Client", lambda *a, **k: fetched.append(1))
    login(c)
    _, ch = pkce()
    r = c.get("/oauth/authorize", params={"response_type": "code", "client_id": "https://evil.example/meta", "redirect_uri": CB,
                                          "code_challenge": ch, "code_challenge_method": "S256"})
    assert r.status_code == 400 and "claude.ai" in r.text and not fetched     # refused before any fetch
    with pytest.raises(oauth.ClientError):
        oauth.fetch_cimd("https://claude.ai.evil.example/meta")


def test_allow_needs_the_consent_cookie(env):
    """A form posted from somewhere else (no cookie from the consent page) approves nothing."""
    c, *_ = env
    cid = register(c)
    login(c)
    _, ch = pkce()
    r = c.get("/oauth/authorize", params={"response_type": "code", "client_id": cid, "redirect_uri": CB, "code_challenge": ch,
                                          "code_challenge_method": "S256", "state": "s"})
    rid = re.search(r'name="rid" value="([^"]+)"', r.text).group(1)
    assert "strict" in r.headers["set-cookie"].lower()
    c.cookies.delete("musicsync_consent", path="/oauth/authorize")
    r = c.post("/oauth/authorize", data={"rid": rid, "decision": "allow"}, follow_redirects=False)
    assert r.status_code == 403 and "location" not in r.headers
    r = c.post("/oauth/authorize", data={"rid": rid, "decision": "allow"}, headers={"origin": "https://evil.example"},
               follow_redirects=False)
    assert r.status_code == 403


def test_reused_refresh_token_ends_the_sign_in(env, monkeypatch):
    c, oauth, db = env
    cid, tok = full_flow(c)
    new = c.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"]}).json()
    # a quick retry of the old one: refused, the new pair still works
    assert c.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"]}).status_code == 400
    assert mcp_call(c, new["access_token"], "tools/list").status_code == 200
    # later, the old one again: someone else has a copy, so everything from that sign-in ends
    monkeypatch.setattr(oauth, "REUSE_GRACE", -1)
    assert c.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"]}).status_code == 400
    assert mcp_call(c, new["access_token"], "tools/list").status_code == 401
    assert c.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": new["refresh_token"]}).status_code == 400
    with db.db() as con:
        assert oauth.connected_apps(con) == []


def test_refresh_tokens_last_30_days(env):
    c, oauth, db = env
    full_flow(c)
    with db.db() as con:
        r = con.execute("SELECT created, expires FROM oauth_tokens WHERE kind='refresh'").fetchone()
    assert r["expires"] - r["created"] == 30 * 86400


def test_token_endpoint_pauses_after_many_failures(env):
    c, *_ = env
    for _ in range(20):
        assert c.post("/oauth/token", data={"grant_type": "authorization_code", "code": "x"}).status_code == 400
    assert c.post("/oauth/token", data={"grant_type": "authorization_code", "code": "x"}).status_code == 429


def test_unused_registrations_expire(env, monkeypatch):
    c, oauth, db = env
    old = register(c)
    cid, _ = full_flow(c)
    with db.db() as con:
        con.execute("UPDATE oauth_clients SET created=created-90000")
        con.commit()
        oauth.forget_unused_clients(con)
        left = {r[0] for r in con.execute("SELECT client_id FROM oauth_clients")}
    assert old not in left and cid in left


def test_setup_lists_each_approval_with_where_from(env):
    c, *_ = env
    full_flow(c)
    page = c.get("/setup", headers={"cf-connecting-ip": "203.0.113.7"}).text
    assert "Connected apps" in page and "claude.ai" in page and "Disconnect all" in page
    assert page.index("Connected apps") < page.index("Spotify")
