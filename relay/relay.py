#!/usr/bin/env python3
"""musicsync relay: YouTube Music from a home connection, signed in on this computer.

YouTube blocks its internal (no daily cap) API from data-center addresses. Run this on a
computer at home that is always on; the musicsync server sends each request here over a private
link (an SSH tunnel or Tailscale) and gets the response back.

The YouTube Music sign-in lives only here, in a Chrome profile of its own:
- POST /signin opens a Chrome window on this computer's screen at Google's sign-in page. Sign in
  by hand; the relay sees the sign-in, keeps its cookies and closes the window.
- Requests marked "auth" get those cookies and the SAPISIDHASH header added here, so the
  server never holds the sign-in.
- POST /keepalive (every 10 minutes from the server) refreshes the cookies the way an open
  YouTube tab does (RotateCookies), and every few hours loads YouTube Music in the profile
  (headless) so Google renews them. A signed-out answer turns the state to "needs_signin".

Standard library only. Only YouTube hosts are allowed, requests are paced like a person using
the site, nothing is logged, and the sign-in files are readable only by this user.

    MUSICSYNC_RELAY_TOKEN_FILE=~/apps/musicsync-relay/token python3 relay.py --host 127.0.0.1 --port 8833
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import http.client
import json
import os
import random
import socket
import struct
import subprocess
import sys
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import urlopen

ALLOWED = {"music.youtube.com", "www.youtube.com", "accounts.youtube.com"}
PACED = {"music.youtube.com", "www.youtube.com"}
GAP = (0.8, 1.4)            # seconds between YouTube Music requests (random in this range)
MAX_BODY = 8 * 1024 * 1024
HOME = Path(os.environ.get("MUSICSYNC_RELAY_HOME", Path(__file__).resolve().parent))
PROFILE = HOME / "profile"          # the relay's own Chrome profile (never your everyday one)
SESSION = HOME / "session.json"     # the sign-in's cookies (0600)
CHROME_APP = os.environ.get("MUSICSYNC_CHROME_APP", "Google Chrome")
CHROME_BIN = os.environ.get("MUSICSYNC_CHROME_BIN", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
SIGNIN_PORT, REFRESH_PORT = 9333, 9335
SIGNIN_URL = "https://accounts.google.com/ServiceLogin?service=youtube&continue=https%3A%2F%2Fmusic.youtube.com%2F"
SIGNIN_WAIT = 12 * 3600             # the window waits this long for you
REFRESH_EVERY = 6 * 3600
ROTATE_URL = "https://accounts.youtube.com/RotateCookies"
LOGIN = ("LOGIN_INFO",)
SAPISID = ("__Secure-3PAPISID", "SAPISID")
TOKEN = os.environ.get("MUSICSYNC_RELAY_TOKEN", "")
TOKEN_FILE = os.environ.get("MUSICSYNC_RELAY_TOKEN_FILE", "")

_lock = threading.Lock()
_jar_lock = threading.RLock()
_chrome_lock = threading.Lock()
_next = 0.0
state = {"started": time.time(), "last": None, "last_status": None, "requests": 0, "blocked": None,
         "signin": "needs_signin", "signin_at": None, "rotated_at": None, "refreshed_at": None, "signin_error": None}


# --- pacing and blocks -------------------------------------------------------------------------
def _pace(host: str) -> None:
    global _next
    if host not in PACED:
        return
    with _lock:
        wait = _next - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _next = time.monotonic() + random.uniform(*GAP)


def blocked(status: int, headers: list, body: bytes) -> bool:
    """Google's 'unusual traffic' page or a captcha instead of an answer."""
    loc = next((v for k, v in headers if k.lower() == "location"), "")
    return status == 429 or "/sorry/" in loc or (status in (403, 429) and b"unusual traffic" in body[:20000]) \
        or (status == 403 and b"automated queries" in body[:20000])


# --- the sign-in's cookies ---------------------------------------------------------------------
def _write_private(path: Path, data: str) -> None:
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(data)
    os.replace(tmp, path)


def load_jar() -> list[dict]:
    try:
        return json.loads(SESSION.read_text()).get("cookies", [])
    except (OSError, ValueError):
        return []


def save_jar(cookies: list[dict]) -> None:
    with _jar_lock:
        _write_private(SESSION, json.dumps({"at": time.time(), "cookies": cookies}))


def youtube_cookies(cookies: list[dict]) -> list[dict]:
    return [c for c in cookies if c.get("domain", "").lstrip(".").endswith("youtube.com") and c.get("value")]


def signed_in(cookies: list[dict]) -> bool:
    names = {c["name"] for c in youtube_cookies(cookies)}
    return any(n in names for n in LOGIN) and any(n in names for n in SAPISID)


def cookie_header(cookies: list[dict], host: str) -> str:
    pairs = {}
    for c in youtube_cookies(cookies):
        d = c["domain"].lstrip(".")
        if host == d or host.endswith("." + d):
            pairs[c["name"]] = c["value"]
    pairs.setdefault("SOCS", "CAI")
    return "; ".join(f"{k}={v}" for k, v in pairs.items())


def sapisidhash(cookies: list[dict], origin: str) -> str | None:
    vals = {c["name"]: c["value"] for c in youtube_cookies(cookies)}
    sid = next((vals[n] for n in SAPISID if vals.get(n)), None)
    if not sid:
        return None
    ts = int(time.time())
    return f"SAPISIDHASH {ts}_{hashlib.sha1(f'{ts} {sid} {origin}'.encode()).hexdigest()}"


def merge_set_cookies(set_cookies: list[str]) -> bool:
    """Apply refreshed values YouTube sent. Deletions and empty values never wipe the sign-in."""
    upd = {}
    for raw in set_cookies:
        c = SimpleCookie()
        try:
            c.load(raw)
        except Exception:  # noqa: BLE001
            continue
        for name, m in c.items():
            domain = (m["domain"] or "").lstrip(".")
            if (domain and not domain.endswith("youtube.com")) or not m.value or m["max-age"] in ("0", "-1"):
                continue
            upd[name] = m.value
    if not upd:
        return False
    with _jar_lock:
        jar = load_jar()
        changed = False
        for c in jar:
            if c["name"] in upd and c.get("domain", "").lstrip(".").endswith("youtube.com") and c["value"] != upd[c["name"]]:
                c["value"] = upd[c["name"]]
                changed = True
        known = {c["name"] for c in jar}
        for name, value in upd.items():
            if name not in known:
                jar.append({"name": name, "value": value, "domain": ".youtube.com", "path": "/", "secure": True})
                changed = True
        if changed:
            save_jar(jar)
        return changed


# --- a tiny Chrome DevTools client (websocket, standard library) ------------------------------
class CDP:
    def __init__(self, port: int):
        info = json.load(urlopen(f"http://127.0.0.1:{port}/json/version", timeout=5))
        u = urlsplit(info["webSocketDebuggerUrl"])
        self.sock = socket.create_connection((u.hostname, u.port), timeout=30)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET {u.path} HTTP/1.1\r\nHost: {u.hostname}:{u.port}\r\nUpgrade: websocket\r\n"
                           f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise OSError("devtools closed")
            head += chunk
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise OSError("devtools refused the connection")
        self._buf = head.split(b"\r\n\r\n", 1)[1]
        self._id = 0

    def _recv(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise OSError("devtools closed")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _frame(self) -> tuple[int, bytes]:
        b1, b2 = self._recv(2)
        n = b2 & 0x7F
        if n == 126:
            n = struct.unpack(">H", self._recv(2))[0]
        elif n == 127:
            n = struct.unpack(">Q", self._recv(8))[0]
        mask = self._recv(4) if b2 & 0x80 else None
        data = self._recv(n)
        if mask:
            data = bytes(c ^ mask[i % 4] for i, c in enumerate(data))
        return b1 & 0x0F, data

    def call(self, method: str, params: dict | None = None) -> dict:
        self._id += 1
        msg = json.dumps({"id": self._id, "method": method, "params": params or {}}).encode()
        n = len(msg)
        head = bytes([0x81]) + (bytes([0x80 | n]) if n < 126 else bytes([0x80 | 126]) + struct.pack(">H", n)
                                if n < 65536 else bytes([0x80 | 127]) + struct.pack(">Q", n))
        mask = os.urandom(4)
        self.sock.sendall(head + mask + bytes(c ^ mask[i % 4] for i, c in enumerate(msg)))
        parts = b""
        while True:
            op, data = self._frame()
            if op in (0x1, 0x0):
                parts += data
                try:
                    j = json.loads(parts)
                except ValueError:
                    continue      # a fragmented message: keep reading
                parts = b""
                if j.get("id") == self._id:
                    if "error" in j:
                        raise OSError(f"devtools: {j['error'].get('message')}")
                    return j.get("result", {})
            elif op == 0x8:
                raise OSError("devtools closed")

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


def _devtools_up(port: int, wait: float) -> bool:
    end = time.time() + wait
    while time.time() < end:
        try:
            urlopen(f"http://127.0.0.1:{port}/json/version", timeout=2)
            return True
        except OSError:
            time.sleep(0.5)
    return False


def _chrome_args(port: int) -> list[str]:
    PROFILE.mkdir(mode=0o700, exist_ok=True)
    os.chmod(PROFILE, 0o700)
    return [f"--user-data-dir={PROFILE}", "--use-mock-keychain", "--no-first-run", "--no-default-browser-check",
            f"--remote-debugging-port={port}", "--remote-allow-origins=http://127.0.0.1"]


def _full_cookies(cookies: list[dict]) -> list[dict]:
    keep = ("name", "value", "domain", "path", "secure", "httpOnly", "sameSite", "expires")
    return [{k: c[k] for k in keep if k in c} for c in youtube_cookies(cookies)]


# --- sign-in (a window on this computer's screen) ---------------------------------------------
def signin() -> dict:
    """Open the relay's Chrome profile at Google's sign-in page, on the logged-in screen."""
    if state["signin"] == "signing_in" and _devtools_up(SIGNIN_PORT, 1):
        return {"ok": True, "signin": "signing_in"}
    if not _chrome_lock.acquire(blocking=False):
        return {"ok": False, "error": "Chrome is busy refreshing; try again in a minute"}
    try:
        subprocess.run(["open", "-na", CHROME_APP, "--args", *_chrome_args(SIGNIN_PORT), "--new-window", SIGNIN_URL],
                       check=True, timeout=30, capture_output=True)
    except (subprocess.SubprocessError, OSError) as e:
        _chrome_lock.release()
        state["signin_error"] = f"could not open Chrome ({type(e).__name__})"
        return {"ok": False, "error": state["signin_error"]}
    state.update(signin="signing_in", signin_error=None)
    threading.Thread(target=_watch_signin, daemon=True).start()
    return {"ok": True, "signin": "signing_in"}


def _watch_signin() -> None:
    try:
        if not _devtools_up(SIGNIN_PORT, 30):
            state.update(signin="needs_signin", signin_error="the Chrome window did not start")
            return
        end = time.time() + SIGNIN_WAIT
        while time.time() < end:
            time.sleep(3)
            try:
                cdp = CDP(SIGNIN_PORT)
            except OSError:
                state.update(signin="signed_in" if signed_in(load_jar()) else "needs_signin",
                             signin_error=None if signed_in(load_jar()) else "the window was closed before signing in")
                return
            try:
                cookies = cdp.call("Storage.getCookies").get("cookies", [])
                if signed_in(cookies):
                    time.sleep(3)        # let YouTube Music finish setting its cookies
                    save_jar(_full_cookies(cdp.call("Storage.getCookies").get("cookies", [])))
                    state.update(signin="signed_in", signin_at=time.time(), refreshed_at=time.time(), signin_error=None)
                    try:
                        cdp.call("Browser.close")
                    except OSError:
                        pass
                    return
            finally:
                cdp.close()
        state.update(signin="needs_signin", signin_error="nobody signed in; the window was left open")
    finally:
        _chrome_lock.release()


# --- keeping the sign-in fresh -----------------------------------------------------------------
def rotate() -> None:
    """What an open YouTube tab does every 10 minutes: Google renews the short-lived cookies."""
    jar = load_jar()
    if not signed_in(jar):
        if state["signin"] != "signing_in":     # a sign-in window may be open right now
            state["signin"] = "needs_signin"
        return
    res = forward({"method": "POST", "url": ROTATE_URL, "auth": True,
                   "headers": {"Content-Type": "application/json", "Origin": "https://accounts.youtube.com"},
                   "body": base64.b64encode(b'[000,"-0000000000000000000"]').decode()})
    if res.get("status") == 401:
        state.update(signin="needs_signin", signin_error="signed out by Google")
    elif res.get("status") == 200:
        state.update(signin="signed_in", rotated_at=time.time())


def refresh(inject: bool = True) -> None:
    """Load YouTube Music headless in the relay's profile so Google renews the sign-in. Without
    inject, the profile's own Google sign-in mints fresh YouTube cookies (how a signed-out jar
    recovers by itself, e.g. after the computer was offline and missed a renewal)."""
    if not _chrome_lock.acquire(blocking=False):
        return
    proc = None
    try:
        proc = subprocess.Popen([CHROME_BIN, "--headless=new", *_chrome_args(REFRESH_PORT), "about:blank"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if not _devtools_up(REFRESH_PORT, 30):
            return
        cdp = CDP(REFRESH_PORT)
        try:
            jar = load_jar() if inject else None
            if jar:
                cdp.call("Storage.setCookies", {"cookies": _full_cookies(jar)})
            cdp.call("Target.createTarget", {"url": "https://music.youtube.com/"})
            time.sleep(12)
            cookies = cdp.call("Storage.getCookies").get("cookies", [])
            if signed_in(cookies):
                save_jar(_full_cookies(cookies))
                state.update(signin="signed_in", refreshed_at=time.time())
            else:
                state.update(signin="needs_signin", signin_error="signed out by Google")
            try:
                cdp.call("Browser.close")
            except OSError:
                pass
        finally:
            cdp.close()
    except OSError as e:
        state["signin_error"] = f"refresh failed ({type(e).__name__})"
    finally:
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()
        _chrome_lock.release()


RECOVER_EVERY = 1800   # seconds between tries to recover a signed-out jar from the profile


PROBE_EVERY = 1800   # seconds between checks that YouTube really treats the jar as signed in
PROBE_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"


def probe() -> bool | None:
    """Ask YouTube Music itself: the cookies can all be there while Google has ended the session
    (Dec 14: rotation kept answering 200, but every read came back signed out)."""
    try:
        res = forward({"method": "GET", "url": "https://music.youtube.com/", "auth": True,
                       "headers": {"User-Agent": PROBE_UA}})
    except OSError:
        return None
    if res.get("status") != 200:
        return None
    page = base64.b64decode(res.get("body") or "")
    state["probed_at"] = time.time()
    if b'"LOGGED_IN":true' in page:
        return True
    if b'"LOGGED_IN":false' in page:
        return False
    return None


def keepalive() -> dict:
    rotate()
    if state["signin"] == "signed_in" and time.time() - state.get("probed_at", 0) > PROBE_EVERY:
        if probe() is False:
            state.update(signin="needs_signin", signin_error="signed out by Google")
    if state["signin"] == "signed_in" and time.time() - (state["refreshed_at"] or 0) > REFRESH_EVERY:
        refresh()
    elif (state["signin"] == "needs_signin" and state.get("signin_error") == "signed out by Google"
          and time.time() - state.get("recover_at", 0) > RECOVER_EVERY):
        state["recover_at"] = time.time()
        refresh(inject=False)
        if state["signin"] == "signed_in" and probe() is False:
            state.update(signin="needs_signin", signin_error="signed out by Google")
        elif state["signin"] == "signed_in":
            state["signin_error"] = None
    return {"ok": True, **state}


# --- forwarding --------------------------------------------------------------------------------
def forward(req: dict) -> dict:
    u = urlsplit(req["url"])
    if u.scheme != "https" or u.hostname not in ALLOWED:
        return {"error": "host not allowed", "status": 0}
    headers = {k: v for k, v in (req.get("headers") or {}).items()
               if k.lower() not in ("host", "content-length", "accept-encoding", "connection")}
    if req.get("auth"):
        jar = load_jar()
        if not signed_in(jar):
            return {"error": "needs_signin", "status": 0}
        headers = {k: v for k, v in headers.items() if k.lower() not in ("cookie", "authorization")}
        headers["Cookie"] = cookie_header(jar, u.hostname)
        origin = next((v for k, v in headers.items() if k.lower() in ("origin", "x-origin")), "https://music.youtube.com")
        auth = sapisidhash(jar, origin)
        if auth and u.hostname != "accounts.youtube.com":
            headers["Authorization"] = auth
            headers.setdefault("X-Goog-AuthUser", "0")
    body = base64.b64decode(req["body"]) if req.get("body") else None
    _pace(u.hostname)
    conn = http.client.HTTPSConnection(u.hostname, timeout=30)
    try:
        path = u.path + ("?" + u.query if u.query else "")
        conn.request(req.get("method", "GET"), path or "/", body=body, headers=headers)
        r = conn.getresponse()
        data = r.read(MAX_BODY)
        out_headers = r.getheaders()      # keeps every Set-Cookie
    finally:
        conn.close()
    is_blocked = blocked(r.status, out_headers, data)
    state.update(last=time.time(), last_status=r.status, requests=state["requests"] + 1)
    if is_blocked:
        state["blocked"] = time.time()
    if req.get("auth"):
        sc = [v for k, v in out_headers if k.lower() == "set-cookie"]
        if sc:
            merge_set_cookies(sc)
        if r.status == 401:
            state.update(signin="needs_signin", signin_error="signed out by Google")
        out_headers = [(k, v) for k, v in out_headers if k.lower() != "set-cookie"]   # stays here
    return {"status": r.status, "reason": r.reason, "headers": out_headers,
            "body": base64.b64encode(data).decode(), "blocked": is_blocked}


class Handler(BaseHTTPRequestHandler):
    server_version = "musicsync-relay"

    def log_message(self, fmt, *args):   # never log requests
        pass

    def _send(self, code: int, obj: dict) -> None:
        raw = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _authed(self) -> bool:
        got = self.headers.get("Authorization", "").removeprefix("Bearer ")
        return bool(TOKEN) and hmac.compare_digest(got.encode(), TOKEN.encode())

    def do_GET(self):
        if self.path != "/health":
            return self._send(404, {"error": "not found"})
        if not self._authed():
            return self._send(401, {"error": "token"})
        self._send(200, {"ok": True, **state})

    def do_POST(self):
        if not self._authed():
            return self._send(401, {"error": "token"})
        if self.path == "/signin":
            return self._send(200, signin())
        if self.path == "/keepalive":
            return self._send(200, keepalive())
        if self.path != "/forward":
            return self._send(404, {"error": "not found"})
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > MAX_BODY:
            return self._send(400, {"error": "body"})
        try:
            res = forward(json.loads(self.rfile.read(n)))
        except Exception as e:  # noqa: BLE001 - reported to the server, never with request contents
            return self._send(502, {"error": type(e).__name__, "status": 0})
        self._send(200 if res.get("status") else 400, res)


def main() -> None:
    global TOKEN
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8833)
    ap.add_argument("--signin", action="store_true", help="open the sign-in window now and wait for it")
    a = ap.parse_args()
    os.umask(0o077)
    if signed_in(load_jar()):
        state.update(signin="signed_in")
    if a.signin:     # by hand: python3 relay.py --signin
        print(signin())
        while state["signin"] == "signing_in":
            time.sleep(2)
        print("signed in" if state["signin"] == "signed_in" else f"not signed in: {state['signin_error']}")
        return
    if TOKEN_FILE and not TOKEN:
        with open(TOKEN_FILE) as f:
            TOKEN = f.read().strip()
    if len(TOKEN) < 24:
        sys.exit("set MUSICSYNC_RELAY_TOKEN (or _FILE) to a random value of 24+ characters")
    ThreadingHTTPServer((a.host, a.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
