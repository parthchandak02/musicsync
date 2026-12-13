"""Optional home relay for YouTube Music's own web API (no daily cap).

YouTube blocks that API from data-center addresses, so a small relay (relay/relay.py) runs on a
computer at home and this server sends each ytmusicapi request through it. Set
MUSICSYNC_RELAY_URL and MUSICSYNC_RELAY_TOKEN to use it; without them nothing here is used.

The browser sign-in stays in this server's database. Each request carries the current cookie;
cookies YouTube refreshes (Set-Cookie) are merged back, so the sign-in keeps itself alive."""
from __future__ import annotations

import base64
import time
from http.cookies import SimpleCookie

import httpx
import requests
from requests.adapters import BaseAdapter
from requests.structures import CaseInsensitiveDict

from . import db
from .config import _env

URL = _env("MUSICSYNC_RELAY_URL").rstrip("/")
TOKEN = _env("MUSICSYNC_RELAY_TOKEN")
ROTATE_URL = "https://accounts.youtube.com/RotateCookies"
KEEPALIVE_EVERY = 600            # seconds; what an open YouTube tab does
LOGIN_COOKIES = ("__Secure-3PAPISID", "SAPISID", "LOGIN_INFO")


class RelayError(Exception):
    """The relay could not be reached or refused the request."""


class Blocked(RelayError):
    """YouTube answered with its 'unusual traffic' page: slow down, use the official API."""


class SignedOut(RelayError):
    """The browser sign-in expired: it has to be pasted again."""


def configured() -> bool:
    return bool(URL and TOKEN)


def _http() -> httpx.Client:
    return httpx.Client(base_url=URL, headers={"Authorization": f"Bearer {TOKEN}"}, timeout=90)


def health() -> dict:
    try:
        with httpx.Client(base_url=URL, headers={"Authorization": f"Bearer {TOKEN}"}, timeout=4) as c:
            r = c.get("/health")
        if r.status_code != 200:
            return {"ok": False, "error": f"relay answered {r.status_code}"}
        return r.json()
    except httpx.HTTPError as e:
        return {"ok": False, "error": f"relay offline ({type(e).__name__})"}


# --- cookies -----------------------------------------------------------------------------------
def _cookie_key(h: dict) -> str | None:
    return next((k for k in h if k.lower() == "cookie"), None)


def parse_cookie(s: str) -> dict[str, str]:
    out = {}
    for part in s.split(";"):
        name, eq, value = part.strip().partition("=")
        if eq and name:
            out[name] = value
    return out


def updates_from(set_cookies: list[str]) -> dict[str, str]:
    """Cookie values YouTube set for youtube.com. Deletions and empty values are ignored, so a
    signed-out answer can never wipe the stored sign-in."""
    out = {}
    for raw in set_cookies:
        c = SimpleCookie()
        try:
            c.load(raw)
        except Exception:  # noqa: BLE001 - odd cookie: skip it
            continue
        for name, m in c.items():
            if not m["domain"] and name.startswith("__Host-"):
                continue      # belongs to accounts.youtube.com only, not to YouTube Music
            domain = (m["domain"] or ".youtube.com").lstrip(".")
            if not domain.endswith("youtube.com") or not m.value or m.value == "EXPIRED":
                continue
            if m["max-age"] in ("0", "-1"):
                continue
            out[name] = m.value
    return out


def merge_cookies(con, set_cookies: list[str]) -> bool:
    """Merge refreshed cookies into the stored browser headers (read fresh, so the keepalive and
    a running sync never undo each other's updates). True when something changed."""
    upd = updates_from(set_cookies)
    if not upd:
        return False
    h = db.get(con, "ytm_headers")
    if not h:
        return False
    key = _cookie_key(h) or "cookie"
    cur = parse_cookie(h.get(key, ""))
    merged = cur | upd
    if merged == cur:
        return False
    h[key] = "; ".join(f"{k}={v}" for k, v in merged.items())
    db.put(con, "ytm_headers", h)
    con.commit()
    return True


def current_cookie(con) -> str | None:
    h = db.get(con, "ytm_headers")
    if not h:
        return None
    k = _cookie_key(h)
    return h.get(k) if k else None


# --- requests adapter --------------------------------------------------------------------------
class RelayAdapter(BaseAdapter):
    """Sends a requests.PreparedRequest through the relay. With signed_in, the stored (always
    current) cookie replaces whatever the client had, and refreshed cookies are saved back."""

    def __init__(self, con=None, signed_in=False):
        super().__init__()
        self.con, self.signed_in = con, signed_in
        self.http = _http()

    def send(self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None):
        headers = dict(request.headers)
        if self.signed_in and self.con is not None:
            cookie = current_cookie(self.con)
            for k in [k for k in headers if k.lower() == "cookie"]:
                del headers[k]
            if cookie:
                headers["Cookie"] = cookie + "; SOCS=CAI" if "SOCS=" not in cookie else cookie
        body = request.body
        if isinstance(body, str):
            body = body.encode()
        try:
            r = self.http.post("/forward", json={"method": request.method, "url": request.url, "headers": headers,
                                                 "body": base64.b64encode(body).decode() if body else None})
        except httpx.HTTPError as e:
            raise RelayError(f"relay offline ({type(e).__name__})") from None
        if r.status_code == 401:
            raise RelayError("relay refused the token")
        try:
            j = r.json()
        except ValueError:
            raise RelayError(f"relay answered {r.status_code}") from None
        if not j.get("status"):
            raise RelayError(f"relay: {j.get('error', 'failed')}")
        if j.get("blocked"):
            raise Blocked("YouTube asked to slow down (unusual traffic)")
        pairs = j.get("headers") or []
        set_cookies = [v for k, v in pairs if k.lower() == "set-cookie"]
        if self.signed_in and self.con is not None and set_cookies:
            merge_cookies(self.con, set_cookies)
        resp = requests.Response()
        resp.status_code = j["status"]
        resp.reason = j.get("reason", "")
        resp.headers = CaseInsensitiveDict({k: v for k, v in pairs if k.lower() != "set-cookie"})
        resp._content = base64.b64decode(j.get("body") or "")
        resp.encoding = "utf-8"
        resp.url = request.url
        resp.request = request
        if self.signed_in and resp.status_code == 401:
            raise SignedOut("YouTube Music sign-in expired")
        return resp

    def close(self):
        self.http.close()


def session(con=None, signed_in=False) -> requests.Session:
    s = requests.Session()
    s.mount("https://", RelayAdapter(con, signed_in))
    s.mount("http://", RelayAdapter(con, signed_in))
    return s


# --- keepalive ---------------------------------------------------------------------------------
def rotate(con) -> dict:
    """Refresh the sign-in's short-lived cookies through the relay (home address), like an open
    YouTube tab does every 10 minutes. Raises SignedOut when the sign-in expired."""
    cookie = current_cookie(con)
    if not cookie:
        return {"skipped": "no sign-in"}
    s = session(con, signed_in=True)
    try:
        r = s.post(ROTATE_URL, data='[000,"-0000000000000000000"]',
                   headers={"Content-Type": "application/json", "Origin": "https://accounts.youtube.com"})
    finally:
        s.close()
    if r.status_code >= 400:
        raise RelayError(f"RotateCookies answered {r.status_code}")
    return {"ok": True}


def keepalive(con) -> dict:
    """Every 10 minutes from the scheduler: relay health + cookie rotation. Saved as ytm_relay."""
    st = db.get(con, "ytm_relay") or {}
    h = health()
    st.update(at=time.time(), online=bool(h.get("ok")), error=h.get("error"),
              last_request=h.get("last"), blocked=h.get("blocked"))
    if st["online"] and current_cookie(con):
        try:
            rotate(con)
            st.update(keepalive_at=time.time(), keepalive_error=None)
        except SignedOut as e:
            st["keepalive_error"] = str(e)
            mark_signed_out(con, str(e))
        except RelayError as e:
            st["keepalive_error"] = str(e)
    db.put(con, "ytm_relay", st)
    con.commit()
    return st


def mark_signed_out(con, why: str) -> None:
    db.put(con, "ytm_headers_check", {"ok": False, "error": why, "at": time.time(), "expired": True})
    con.commit()
