#!/usr/bin/env python3
"""musicsync relay: sends YouTube Music requests from a home connection.

YouTube blocks its internal (no daily cap) API from data-center addresses. Run this on a
computer at home, reachable only over a private network (for example Tailscale); the
musicsync server sends each request here and gets the response back.

- Standard library only; no secrets are stored here. The server sends the sign-in with each
  request, it is used for that request and never written to disk or logged.
- Only YouTube hosts are allowed, so this is not an open proxy.
- Requests to YouTube Music are paced (about one a second) like a person using the site.

    MUSICSYNC_RELAY_TOKEN=<random> python3 relay.py --host 100.x.y.z --port 8833
"""
from __future__ import annotations

import argparse
import base64
import hmac
import http.client
import json
import os
import random
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

ALLOWED = {"music.youtube.com", "www.youtube.com", "accounts.youtube.com"}
PACED = {"music.youtube.com", "www.youtube.com"}
GAP = (0.8, 1.4)            # seconds between YouTube Music requests (random in this range)
MAX_BODY = 8 * 1024 * 1024
TOKEN = os.environ.get("MUSICSYNC_RELAY_TOKEN", "")
TOKEN_FILE = os.environ.get("MUSICSYNC_RELAY_TOKEN_FILE", "")

_lock = threading.Lock()
_next = 0.0
state = {"started": time.time(), "last": None, "last_status": None, "requests": 0, "blocked": None}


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


def forward(req: dict) -> dict:
    u = urlsplit(req["url"])
    if u.scheme != "https" or u.hostname not in ALLOWED:
        return {"error": "host not allowed", "status": 0}
    headers = {k: v for k, v in (req.get("headers") or {}).items()
               if k.lower() not in ("host", "content-length", "accept-encoding", "connection")}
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
    return {"status": r.status, "reason": r.reason, "headers": out_headers,
            "body": base64.b64encode(data).decode(), "blocked": is_blocked}


class Handler(BaseHTTPRequestHandler):
    server_version = "musicsync-relay"

    def log_message(self, fmt, *args):   # never log requests: they carry the sign-in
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
        if self.path != "/forward":
            return self._send(404, {"error": "not found"})
        if not self._authed():
            return self._send(401, {"error": "token"})
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > MAX_BODY:
            return self._send(400, {"error": "body"})
        try:
            req = json.loads(self.rfile.read(n))
            res = forward(req)
        except Exception as e:  # noqa: BLE001 - reported to the server, never with request contents
            return self._send(502, {"error": type(e).__name__, "status": 0})
        self._send(200 if res.get("status") else 400, res)


def main() -> None:
    global TOKEN
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8833)
    a = ap.parse_args()
    if TOKEN_FILE and not TOKEN:
        with open(TOKEN_FILE) as f:
            TOKEN = f.read().strip()
    if len(TOKEN) < 24:
        sys.exit("set MUSICSYNC_RELAY_TOKEN (or _FILE) to a random value of 24+ characters")
    ThreadingHTTPServer((a.host, a.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
