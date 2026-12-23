"""Optional home relay for YouTube Music's own web API (no daily cap).

YouTube blocks that API from data-center addresses, so a small relay (relay/relay.py) runs on a
computer at home and this server sends each ytmusicapi request through it. Set
MUSICSYNC_RELAY_URL and MUSICSYNC_RELAY_TOKEN to use it; without them nothing here is used.

The YouTube Music sign-in lives only on the relay's computer (its own Chrome profile); this
server never holds it. Signed-in requests are marked, and the relay signs them."""
from __future__ import annotations

import base64
import re
import time

import httpx
import requests
from requests.adapters import BaseAdapter
from requests.structures import CaseInsensitiveDict

from . import db
from .config import _env

URL = _env("MUSICSYNC_RELAY_URL").rstrip("/")
TOKEN = _env("MUSICSYNC_RELAY_TOKEN")
KEEPALIVE_EVERY = 600            # seconds; what an open YouTube tab does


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


# --- the sign-in (kept on the relay's computer, never here) ------------------------------------
# ytmusicapi only formats signed-in requests when it has browser headers; these placeholders make
# it do so, and the relay swaps in the real cookies and SAPISIDHASH before sending.
RELAY_AUTH = {"authorization": "SAPISIDHASH relay", "cookie": "__Secure-3PAPISID=relay; SAPISID=relay",
              "x-goog-authuser": "0", "origin": "https://music.youtube.com", "x-origin": "https://music.youtube.com",
              "accept": "*/*", "content-type": "application/json",
              "user-agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/158.0.0.0 Safari/537.36"}


def signed_in(con) -> bool:
    """The relay's last reported sign-in state (refreshed every 10 minutes and after sign-in)."""
    return (db.get(con, "ytm_relay") or {}).get("signin") == "signed_in"


def _post(path: str, timeout=30) -> dict:
    try:
        with _http() as c:
            r = c.post(path, timeout=timeout)
        if r.status_code != 200:
            return {"ok": False, "error": f"relay answered {r.status_code}"}
        return r.json()
    except httpx.HTTPError as e:
        return {"ok": False, "error": f"relay offline ({type(e).__name__})"}


def start_signin(con) -> dict:
    """Open the sign-in window on the relay computer's screen."""
    res = _post("/signin")
    st = db.get(con, "ytm_relay") or {}
    if res.get("ok"):
        st.update(signin="signing_in", signin_error=None, signin_started=time.time())
    else:
        st["signin_error"] = res.get("error")
    db.put(con, "ytm_relay", st)
    con.commit()
    return res


# --- requests adapter --------------------------------------------------------------------------
# Google can end the session at any moment, also halfway through a library read. YouTube then keeps
# answering 200 as if to a stranger (no playlists, your own ones "not yours"), but says so here.
_STRANGER = re.compile(rb'"key"\s*:\s*"logged_in"\s*,\s*"value"\s*:\s*"0"')
RETRY_WAITS = (3, 10, 30)   # seconds between tries of one request


class RelayAdapter(BaseAdapter):
    """Sends a requests.PreparedRequest through the relay. With signed_in, the relay adds the
    sign-in it keeps (cookies + SAPISIDHASH); refreshed cookies stay on the relay."""

    def __init__(self, signed_in=False):
        super().__init__()
        self.signed_in = signed_in
        self.http = _http()

    def send(self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None):
        headers = dict(request.headers)
        body = request.body
        if isinstance(body, str):
            body = body.encode()
        req = {"method": request.method, "url": request.url, "headers": headers, "auth": self.signed_in,
               "body": base64.b64encode(body).decode() if body else None}
        for wait in RETRY_WAITS + (None,):   # a slow answer or a dropped connection: try again, don't give up the run
            try:
                r = self.http.post("/forward", json=req)
            except httpx.HTTPError as e:
                err = RelayError(f"relay offline ({type(e).__name__})")
            else:
                if r.status_code == 401:
                    raise RelayError("relay refused the token")
                try:
                    j = r.json()
                except ValueError:
                    err = RelayError(f"relay answered {r.status_code}")
                else:
                    if j.get("error") == "needs_signin":
                        raise SignedOut("YouTube Music needs signing in again on the home relay")
                    if j.get("status"):
                        break
                    err = RelayError(f"relay: {j.get('error', 'failed')}")
            if wait is None:
                raise err
            time.sleep(wait)
        if j.get("blocked"):
            raise Blocked("YouTube asked to slow down (unusual traffic)")
        pairs = j.get("headers") or []
        resp = requests.Response()
        resp.status_code = j["status"]
        resp.reason = j.get("reason", "")
        resp.headers = CaseInsensitiveDict({k: v for k, v in pairs if k.lower() != "set-cookie"})
        resp._content = base64.b64decode(j.get("body") or "")
        resp.encoding = "utf-8"
        resp.url = request.url
        resp.request = request
        if self.signed_in and resp.status_code == 401:
            raise SignedOut("YouTube Music sign-in expired on the home relay")
        if self.signed_in and _STRANGER.search(resp.content):
            raise SignedOut("YouTube answered as signed out")
        return resp

    def close(self):
        self.http.close()


def session(signed_in=False) -> requests.Session:
    s = requests.Session()
    s.mount("https://", RelayAdapter(signed_in))
    s.mount("http://", RelayAdapter(signed_in))
    return s


# --- keepalive ---------------------------------------------------------------------------------
def keepalive(con) -> dict:
    """Every 10 minutes: the relay refreshes its sign-in (RotateCookies, and a headless reload of
    YouTube Music every few hours) and reports its state. Saved as ytm_relay."""
    st = db.get(con, "ytm_relay") or {}
    r = _post("/keepalive", timeout=90)
    st.update(at=time.time(), online=bool(r.get("ok")), error=r.get("error"))
    if r.get("ok"):
        st.update(last_request=r.get("last"), blocked=r.get("blocked"), signin=r.get("signin"),
                  signin_at=r.get("signin_at"), keepalive_at=r.get("rotated_at"), refreshed_at=r.get("refreshed_at"),
                  signin_error=r.get("signin_error"), keepalive_error=None)
    db.put(con, "ytm_relay", st)
    con.commit()
    return st


def mark_signed_out(con, why: str) -> None:
    st = db.get(con, "ytm_relay") or {}
    st.update(signin="needs_signin", signin_error=why)
    db.put(con, "ytm_relay", st)
    con.commit()
