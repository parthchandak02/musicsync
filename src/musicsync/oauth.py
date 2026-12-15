"""OAuth 2.1 for the Claude connector at /mcp: one person, signed in with the app's own password.

Claude (claude.ai, Desktop, mobile, Claude Code) finds this server through the protected-resource
and authorization-server metadata, identifies itself with a client metadata URL (CIMD) or by
registering (DCR), sends the person here to sign in and allow it (PKCE S256), and then uses a
1-hour access token with a rotating refresh token. Only SHA-256 hashes of codes and tokens are
stored. Changing the password, or "Disconnect all" on Setup, ends every token at once."""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import secrets
import socket
import time
from urllib.parse import quote, urlencode, urlsplit

import anyio
import httpx
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from . import config, db

ACCESS_TTL = 3600
REFRESH_TTL = 90 * 86400
CODE_TTL = 300
CIMD_TTL = 86400
SCOPE = "musicsync"
CLAUDE_CALLBACK = "https://claude.ai/api/mcp/auth_callback"
LOOPBACK = ("localhost", "127.0.0.1", "::1")
MAX_DCR_CLIENTS = 50

router = APIRouter()
_pending: dict[str, dict] = {}            # consent screens waiting for an answer (rid -> request)
_registrations: dict[str, list[float]] = {}


def _hash(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def _canon(url: str) -> str:
    """Lowercase scheme and host, no default port, no trailing slash, query or fragment."""
    p = urlsplit((url or "").strip())
    host = (p.hostname or "").lower()
    port = f":{p.port}" if p.port and not ((p.scheme == "https" and p.port == 443) or (p.scheme == "http" and p.port == 80)) else ""
    return f"{p.scheme.lower()}://{host}{port}{p.path.rstrip('/')}"


def resource() -> str:
    return _canon(config.MCP_URL)


def resource_ok(value: str | None) -> bool:
    return not value or _canon(value) in (resource(), _canon(config.BASE_URL))


def generation(con) -> str:
    """Every token carries this; a new password or Disconnect all changes it."""
    key = config.secret_key() + config.PASSWORD.encode()
    return hmac.new(key, f"mcp:{db.get(con, 'mcp_epoch') or 0}".encode(), hashlib.sha256).hexdigest()[:32]


# --- redirect addresses -------------------------------------------------------------------------
def redirect_allowed(uri: str) -> bool:
    """claude.ai's callback, or Claude Code's loopback callback on any port."""
    if uri == CLAUDE_CALLBACK:
        return True
    try:
        p = urlsplit(uri)
        p.port   # noqa: B018 - raises on a bad port
    except ValueError:
        return False
    return p.scheme == "http" and p.hostname in LOOPBACK and p.path == "/callback" and not p.query and not p.fragment \
        and not p.username


def _same_redirect(asked: str, registered: str) -> bool:
    if asked == registered:
        return True
    a, r = urlsplit(asked), urlsplit(registered)
    return (a.scheme == r.scheme == "http" and a.hostname == r.hostname and a.hostname in LOOPBACK
            and a.path == r.path and not a.query and not r.query)   # loopback: any port (RFC 8252 7.3)


# --- clients ------------------------------------------------------------------------------------
class ClientError(Exception):
    pass


def _public_host(host: str, port: int) -> None:
    """Refuse metadata URLs that point inside this network (SSRF)."""
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except OSError as e:
        raise ClientError(f"cannot resolve {host}") from e
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise ClientError(f"{host} is not a public address")


def fetch_cimd(url: str) -> dict:
    p = urlsplit(url)
    if p.scheme != "https" or not p.hostname or p.path in ("", "/") or p.fragment or p.username or p.password:
        raise ClientError("client_id must be an https URL with a path")
    _public_host(p.hostname, p.port or 443)
    with httpx.Client(timeout=5, follow_redirects=False) as c, c.stream("GET", url, headers={"accept": "application/json"}) as r:
        if r.status_code != 200:
            raise ClientError(f"client metadata answered {r.status_code}")
        body = b""
        for chunk in r.iter_bytes():
            body += chunk
            if len(body) > 64 * 1024:
                raise ClientError("client metadata too large")
    try:
        doc = json.loads(body)
    except ValueError as e:
        raise ClientError("client metadata is not JSON") from e
    uris = doc.get("redirect_uris") if isinstance(doc, dict) else None
    if doc.get("client_id") != url or not isinstance(uris, list) or not all(isinstance(u, str) for u in uris):
        raise ClientError("client metadata does not match its URL or has no redirect_uris")
    if doc.get("token_endpoint_auth_method", "none") != "none":
        raise ClientError("only public clients (token_endpoint_auth_method none) are supported")
    return doc


def get_client(con, client_id: str) -> dict | None:
    row = con.execute("SELECT * FROM oauth_clients WHERE client_id=?", (client_id,)).fetchone()
    row = dict(row) if row else None
    if client_id.startswith("https://"):
        if row and time.time() - (row["fetched"] or 0) < CIMD_TTL:
            pass
        else:
            try:
                doc = fetch_cimd(client_id)
            except (ClientError, httpx.HTTPError):
                if not row:
                    raise
            else:
                name = str(doc.get("client_name") or "")[:80]
                con.execute("""INSERT INTO oauth_clients (client_id, kind, name, redirect_uris, created, fetched) VALUES (?, 'cimd', ?,?,?,?)
                               ON CONFLICT(client_id) DO UPDATE SET name=excluded.name, redirect_uris=excluded.redirect_uris,
                               fetched=excluded.fetched""", (client_id, name, json.dumps(doc["redirect_uris"]), time.time(), time.time()))
                con.commit()
                row = dict(con.execute("SELECT * FROM oauth_clients WHERE client_id=?", (client_id,)).fetchone())
    if row:
        row["redirect_uris"] = json.loads(row["redirect_uris"])
    return row


def client_label(row: dict | None, client_id: str = "") -> str:
    """Who is asking, as shown on the consent page and on Setup. For a metadata URL its host (the
    name inside the document is the client's own claim)."""
    cid = (row or {}).get("client_id") or client_id
    if cid.startswith("https://"):
        return urlsplit(cid).hostname or cid
    uris = (row or {}).get("redirect_uris") or []
    if uris and all(u == CLAUDE_CALLBACK for u in uris):
        return "claude.ai"
    name = (row or {}).get("name") or "An app"
    return f"{name} (on this computer)" if uris and all(urlsplit(u).hostname in LOOPBACK for u in uris) else name


# --- metadata -----------------------------------------------------------------------------------
def protected_resource_doc() -> dict:
    return {"resource": config.MCP_URL, "authorization_servers": [config.BASE_URL], "bearer_methods_supported": ["header"],
            "scopes_supported": [SCOPE], "resource_name": "Music sync"}


@router.get("/.well-known/oauth-protected-resource")
@router.get("/.well-known/oauth-protected-resource/mcp")
def protected_resource():
    return JSONResponse(protected_resource_doc())


@router.get("/.well-known/oauth-authorization-server")
@router.get("/.well-known/oauth-authorization-server/mcp")
@router.get("/.well-known/openid-configuration")
def authorization_server():
    b = config.BASE_URL
    return JSONResponse({
        "issuer": b, "authorization_endpoint": f"{b}/oauth/authorize", "token_endpoint": f"{b}/oauth/token",
        "registration_endpoint": f"{b}/oauth/register", "revocation_endpoint": f"{b}/oauth/revoke",
        "response_types_supported": ["code"], "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"], "token_endpoint_auth_methods_supported": ["none"],
        "revocation_endpoint_auth_methods_supported": ["none"],
        "client_id_metadata_document_supported": True, "scopes_supported": [SCOPE, "offline_access"],
        "authorization_response_iss_parameter_supported": True,
    })


# --- registration (DCR) -------------------------------------------------------------------------
def _oauth_error(error: str, desc: str, status=400) -> JSONResponse:
    return JSONResponse({"error": error, "error_description": desc}, status_code=status,
                        headers={"cache-control": "no-store"})


@router.post("/oauth/register")
async def register(request: Request):
    ip, now = (request.client.host if request.client else "?"), time.time()
    recent = [t for t in _registrations.get(ip, []) if now - t < 3600]
    if len(recent) >= 20:
        return _oauth_error("invalid_request", "too many registrations; try again later", 429)
    _registrations[ip] = recent + [now]
    try:
        body = await request.json()
    except ValueError:
        return _oauth_error("invalid_client_metadata", "send JSON")
    uris = body.get("redirect_uris") if isinstance(body, dict) else None
    if not isinstance(uris, list) or not uris or not all(isinstance(u, str) and redirect_allowed(u) for u in uris):
        return _oauth_error("invalid_redirect_uri",
                            f"redirect_uris must be {CLAUDE_CALLBACK} or http://localhost/callback (any port)")
    name = str(body.get("client_name") or "")[:80]
    cid = "ms_" + secrets.token_urlsafe(18)
    with db.db() as con:
        con.execute("INSERT INTO oauth_clients (client_id, kind, name, redirect_uris, created) VALUES (?, 'dcr', ?,?,?)",
                    (cid, name, json.dumps(uris), now))
        # keep the table small: registrations that never got a token go first
        con.execute("""DELETE FROM oauth_clients WHERE kind='dcr' AND client_id NOT IN (SELECT DISTINCT client_id FROM oauth_tokens)
                       AND client_id NOT IN (SELECT client_id FROM oauth_clients WHERE kind='dcr' ORDER BY created DESC LIMIT ?)""",
                    (MAX_DCR_CLIENTS,))
    return JSONResponse({"client_id": cid, "client_id_issued_at": int(now), "client_name": name, "redirect_uris": uris,
                         "token_endpoint_auth_method": "none", "grant_types": ["authorization_code", "refresh_token"],
                         "response_types": ["code"]}, status_code=201, headers={"cache-control": "no-store"})


# --- authorize ----------------------------------------------------------------------------------
def _back(redirect_uri: str, **params) -> RedirectResponse:
    sep = "&" if "?" in redirect_uri else "?"
    return RedirectResponse(redirect_uri + sep + urlencode({k: v for k, v in params.items() if v is not None}), status_code=303)


def _error_page(msg: str, status=400) -> HTMLResponse:
    from . import web
    r = web.page("consent.html", error=msg)
    r.status_code = status
    return r


@router.get("/oauth/authorize")
def authorize(request: Request):
    from . import web
    q = request.query_params
    client_id, redirect_uri, state = q.get("client_id", ""), q.get("redirect_uri", ""), q.get("state")
    if not client_id or not redirect_uri:
        return _error_page("This sign-in link is missing its app or return address.")
    with db.db() as con:
        try:
            client = get_client(con, client_id)
        except (ClientError, httpx.HTTPError) as e:
            return _error_page(f"The app could not be checked: {str(e)[:120]}")
    if not client:
        return _error_page("This app is not registered here. Remove the connector in Claude and add it again.")
    if not redirect_allowed(redirect_uri) or not any(_same_redirect(redirect_uri, u) for u in client["redirect_uris"]):
        return _error_page("This app asked to return somewhere it is not allowed to.")
    if q.get("response_type") != "code":
        return _back(redirect_uri, error="unsupported_response_type", state=state, iss=config.BASE_URL)
    if not q.get("code_challenge") or q.get("code_challenge_method") != "S256":
        return _back(redirect_uri, error="invalid_request", error_description="PKCE with S256 is required", state=state,
                     iss=config.BASE_URL)
    if not resource_ok(q.get("resource")):
        return _back(redirect_uri, error="invalid_target", error_description=f"resource must be {config.MCP_URL}",
                     state=state, iss=config.BASE_URL)
    if not web.signed_in(request):
        return RedirectResponse("/login?next=" + quote(f"{request.url.path}?{request.url.query}"), status_code=303)
    now = time.time()
    for k in [k for k, v in _pending.items() if v["at"] < now - 900]:
        del _pending[k]
    rid = secrets.token_urlsafe(24)
    _pending[rid] = {"at": now, "client_id": client_id, "redirect_uri": redirect_uri, "state": state,
                     "challenge": q["code_challenge"], "scope": q.get("scope") or SCOPE}
    resp = web.page("consent.html", rid=rid, who=client_label(client, client_id), error=None)
    p = urlsplit(redirect_uri)
    origin = f"{p.scheme}://{p.netloc}"
    # the Allow button's redirect goes to the app: let this one form send it there
    resp.headers["content-security-policy"] = ("default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
                                               f"frame-ancestors 'none'; form-action 'self' {origin}")
    resp.headers["cache-control"] = "no-store"
    return resp


@router.post("/oauth/authorize")
async def authorize_decide(request: Request):
    from . import web
    form = await request.form()
    req = _pending.pop(str(form.get("rid", "")), None)
    if not req or time.time() - req["at"] > 900:
        return _error_page("This page expired. Start again from Claude.")
    if not web.signed_in(request):
        return _error_page("Sign in first, then start again from Claude.", 401)
    if form.get("decision") != "allow":
        return _back(req["redirect_uri"], error="access_denied", state=req["state"], iss=config.BASE_URL)
    code = secrets.token_urlsafe(32)
    with db.db() as con:
        con.execute("DELETE FROM oauth_codes WHERE expires < ?", (time.time(),))
        con.execute("INSERT INTO oauth_codes (code_hash, client_id, redirect_uri, challenge, scope, resource, expires) VALUES (?,?,?,?,?,?,?)",
                    (_hash(code), req["client_id"], req["redirect_uri"], req["challenge"], req["scope"], resource(),
                     time.time() + CODE_TTL))
    return _back(req["redirect_uri"], code=code, state=req["state"], iss=config.BASE_URL)


# --- tokens -------------------------------------------------------------------------------------
def _issue(con, client_id: str, scope: str, grant_id: str | None = None) -> dict:
    now, gen = time.time(), generation(con)
    grant_id = grant_id or secrets.token_urlsafe(12)
    access, refresh = "msa_" + secrets.token_urlsafe(32), "msr_" + secrets.token_urlsafe(32)
    for tok, kind, ttl in ((access, "access", ACCESS_TTL), (refresh, "refresh", REFRESH_TTL)):
        con.execute("""INSERT INTO oauth_tokens (token_hash, kind, grant_id, client_id, scope, resource, generation, created, expires)
                       VALUES (?,?,?,?,?,?,?,?,?)""", (_hash(tok), kind, grant_id, client_id, scope, resource(), gen, now, now + ttl))
    con.execute("DELETE FROM oauth_tokens WHERE expires < ?", (now - 86400,))
    con.execute("UPDATE oauth_clients SET last_used=? WHERE client_id=?", (now, client_id))
    con.commit()
    return {"access_token": access, "token_type": "Bearer", "expires_in": ACCESS_TTL, "refresh_token": refresh, "scope": scope}


def _pkce_ok(verifier: str, challenge: str) -> bool:
    if not verifier or not 43 <= len(verifier) <= 128:
        return False
    calc = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return hmac.compare_digest(calc, challenge)


@router.post("/oauth/token")
async def token(request: Request):
    if request.headers.get("content-type", "").startswith("application/json"):
        try:
            f = dict(await request.json())
        except ValueError:
            return _oauth_error("invalid_request", "bad body")
    else:
        f = {k: str(v) for k, v in (await request.form()).items()}
    grant = f.get("grant_type")
    if not resource_ok(f.get("resource")):
        return _oauth_error("invalid_target", f"resource must be {config.MCP_URL}")
    with db.db() as con:
        if grant == "authorization_code":
            code = con.execute("SELECT * FROM oauth_codes WHERE code_hash=?", (_hash(f.get("code", "")),)).fetchone()
            if code:
                con.execute("DELETE FROM oauth_codes WHERE code_hash=?", (code["code_hash"],))   # once only
                con.commit()
            if not code or code["expires"] < time.time():
                return _oauth_error("invalid_grant", "code is unknown, used or expired")
            if f.get("client_id") and f["client_id"] != code["client_id"]:
                return _oauth_error("invalid_grant", "code was issued to another client")
            if f.get("redirect_uri", code["redirect_uri"]) != code["redirect_uri"]:
                return _oauth_error("invalid_grant", "redirect_uri does not match")
            if not _pkce_ok(f.get("code_verifier", ""), code["challenge"]):
                return _oauth_error("invalid_grant", "code_verifier does not match")
            out = _issue(con, code["client_id"], code["scope"] or SCOPE)
        elif grant == "refresh_token":
            row = con.execute("SELECT * FROM oauth_tokens WHERE token_hash=? AND kind='refresh'",
                              (_hash(f.get("refresh_token", "")),)).fetchone()
            if not row or row["expires"] < time.time() or row["generation"] != generation(con) \
                    or (f.get("client_id") and f["client_id"] != row["client_id"]):
                return _oauth_error("invalid_grant", "refresh token is unknown, used, revoked or expired")
            con.execute("DELETE FROM oauth_tokens WHERE token_hash=?", (row["token_hash"],))   # rotates: used once
            out = _issue(con, row["client_id"], row["scope"] or SCOPE, row["grant_id"])
        else:
            return _oauth_error("unsupported_grant_type", "use authorization_code or refresh_token")
    return JSONResponse(out, headers={"cache-control": "no-store", "pragma": "no-cache"})


@router.post("/oauth/revoke")
async def revoke(request: Request):
    f = await request.form()
    with db.db() as con:
        row = con.execute("SELECT grant_id FROM oauth_tokens WHERE token_hash=?", (_hash(str(f.get("token", ""))),)).fetchone()
        if row:
            con.execute("DELETE FROM oauth_tokens WHERE grant_id=?", (row["grant_id"],))
    return JSONResponse({})


# --- checking a token on /mcp -------------------------------------------------------------------
def check_access(token: str) -> bool:
    if not token:
        return False
    with db.db() as con:
        row = con.execute("SELECT * FROM oauth_tokens WHERE token_hash=? AND kind='access'", (_hash(token),)).fetchone()
        if not row or row["expires"] < time.time() or row["generation"] != generation(con) or row["resource"] != resource():
            return False
        if time.time() - (row["last_used"] or 0) > 60:
            con.execute("UPDATE oauth_tokens SET last_used=? WHERE token_hash=?", (time.time(), row["token_hash"]))
    return True


class BearerGuard:
    """ASGI wrapper for /mcp: no valid token, a 401 that tells Claude where to sign in."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        auth = dict(scope.get("headers") or []).get(b"authorization", b"").decode("latin-1")
        tok = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
        if not await anyio.to_thread.run_sync(check_access, tok):
            meta = f"{config.BASE_URL}/.well-known/oauth-protected-resource"
            www = f'Bearer resource_metadata="{meta}", scope="{SCOPE}"'
            if tok:
                www = f'Bearer error="invalid_token", error_description="token expired or revoked", resource_metadata="{meta}", scope="{SCOPE}"'
            body = json.dumps({"error": "invalid_token" if tok else "unauthorized", "resource_metadata": meta}).encode()
            await send({"type": "http.response.start", "status": 401, "headers": [
                (b"content-type", b"application/json"), (b"www-authenticate", www.encode()), (b"cache-control", b"no-store")]})
            await send({"type": "http.response.body", "body": body})
            return
        await self.app(scope, receive, send)


# --- Setup page: connected apps -----------------------------------------------------------------
def connected_apps(con) -> list[dict]:
    gen = generation(con)
    out = []
    for r in con.execute("""SELECT t.grant_id, t.client_id, MIN(t.created) created, MAX(t.last_used) last_used
                            FROM oauth_tokens t WHERE t.generation=? AND t.expires > ? GROUP BY t.grant_id
                            ORDER BY created DESC""", (gen, time.time())):
        c = con.execute("SELECT * FROM oauth_clients WHERE client_id=?", (r["client_id"],)).fetchone()
        c = dict(c) if c else None
        if c:
            c["redirect_uris"] = json.loads(c["redirect_uris"])
        out.append({"grant_id": r["grant_id"], "who": client_label(c, r["client_id"]), "created": r["created"],
                    "last_used": r["last_used"]})
    return out


def disconnect(con, grant_id: str | None = None) -> None:
    """One app (grant_id), or every app: the counter moves on, so no older token works."""
    if grant_id:
        con.execute("DELETE FROM oauth_tokens WHERE grant_id=?", (grant_id,))
        con.commit()
        return
    db.put(con, "mcp_epoch", (db.get(con, "mcp_epoch") or 0) + 1)
    con.execute("DELETE FROM oauth_tokens")
    con.execute("DELETE FROM oauth_codes")
    con.commit()
