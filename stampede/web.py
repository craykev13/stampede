"""The admin page's web server. Runs as the unprivileged 'stampede' user.

It serves three static files and a small JSON API, and passes every request on to the agent.
It has no way to touch the system itself.
"""

from __future__ import annotations

import hashlib
import hmac
import http.server
import json
import logging
import os
import secrets
import threading
import time
from http import HTTPStatus

from stampede import agent as agent_mod
from stampede import config

log = logging.getLogger("stampede.web")

WEB_DIR = os.path.join(os.path.dirname(__file__), "web")
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/logo.svg": ("logo.svg", "image/svg+xml"),
    "/logo.png": ("logo.png", "image/png"),
}
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
       "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
COOKIE = "stampede_session"
ITERATIONS = 240_000


# ---------------------------------------------------------------- passwords

def hash_password(pw: str, iterations: int = ITERATIONS) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${dk.hex()}"


def check_password(pw: str, stored: str) -> bool:
    try:
        algo, it, salt, want = stored.strip().split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), int(it))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(dk.hex(), want)


def read_password_hash() -> str | None:
    try:
        with open(config.PASSWORD_FILE) as f:
            return f.read().strip() or None
    except OSError:
        return None


# ---------------------------------------------------------------- sessions / rate limit

class Sessions:
    def __init__(self, hours: int):
        self.ttl = hours * 3600
        self._s: dict[str, float] = {}
        self._fails: dict[str, list[float]] = {}
        self.lock = threading.Lock()

    def new(self) -> str:
        tok = secrets.token_urlsafe(32)
        with self.lock:
            now = time.time()
            self._s = {k: v for k, v in self._s.items() if v > now}
            self._s[tok] = now + self.ttl
        return tok

    def valid(self, tok: str | None) -> bool:
        if not tok:
            return False
        with self.lock:
            exp = self._s.get(tok)
            return bool(exp and exp > time.time())

    def drop(self, tok: str | None) -> None:
        with self.lock:
            self._s.pop(tok or "", None)

    def too_many(self, addr: str) -> bool:
        with self.lock:
            now = time.time()
            recent = [t for t in self._fails.get(addr, []) if now - t < 60]
            self._fails[addr] = recent
            return len(recent) >= 5

    def failed(self, addr: str) -> None:
        with self.lock:
            self._fails.setdefault(addr, []).append(time.time())


# ---------------------------------------------------------------- HTTP

class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "stampede"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        log.debug("%s " + fmt, self.address_string(), *args)

    # -- helpers
    def _headers(self, code: int, ctype: str, length: int, extra: dict | None = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()

    def _json(self, code: int, obj, extra: dict | None = None):
        body = json.dumps(obj, default=str).encode()
        self._headers(code, "application/json", len(body), extra)
        self.wfile.write(body)

    def _token(self) -> str | None:
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == COOKIE:
                return v
        return None

    def _authed(self) -> bool:
        return self.server.sessions.valid(self._token())

    def _body(self) -> dict | None:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None
        if n > 16384:
            return None
        try:
            d = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return None
        return d if isinstance(d, dict) else None

    def _same_origin(self) -> bool:
        """POSTs must come from this page's own JavaScript."""
        if self.headers.get("X-Stampede") != "1":
            return False
        origin = self.headers.get("Origin")
        if origin and origin.split("://", 1)[-1] != self.headers.get("Host", ""):
            return False
        return True

    def _agent(self, req: dict, code_ok=HTTPStatus.OK):
        try:
            resp = agent_mod.ask(req)
        except (OSError, ValueError):
            return self._json(HTTPStatus.SERVICE_UNAVAILABLE,
                              {"ok": False, "error": "The Stampede agent isn't running"})
        self._json(code_ok if resp.get("ok") else HTTPStatus.BAD_REQUEST, resp)

    # -- routes
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        query = dict(p.partition("=")[::2] for p in self.path.partition("?")[2].split("&") if p)
        if path in STATIC:
            name, ctype = STATIC[path]
            try:
                with open(os.path.join(WEB_DIR, name), "rb") as f:
                    body = f.read()
            except OSError:
                return self._json(404, {"ok": False})
            self._headers(200, ctype, len(body))
            return self.wfile.write(body)
        if not path.startswith("/api/"):
            return self._json(404, {"ok": False, "error": "not found"})
        if path == "/api/session":
            return self._json(200, {"ok": True, "authed": self._authed(),
                                    "has_password": read_password_hash() is not None})
        if not self._authed():
            return self._json(401, {"ok": False, "error": "sign in first"})
        if path == "/api/status":
            return self._agent({"op": "status"})
        if path == "/api/history":
            return self._agent({"op": "history", "range": query.get("range", "6h")})
        if path == "/api/events":
            try:
                limit = int(query.get("limit", "200"))
            except ValueError:
                limit = 200
            return self._agent({"op": "events", "limit": limit})
        if path == "/api/containers":
            return self._agent({"op": "containers"})
        return self._json(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if not self._same_origin():
            return self._json(403, {"ok": False, "error": "blocked"})
        body = self._body()
        if body is None:
            return self._json(400, {"ok": False, "error": "bad request"})
        sessions: Sessions = self.server.sessions

        if path == "/api/login":
            addr = self.client_address[0]
            if sessions.too_many(addr):
                return self._json(429, {"ok": False, "error": "Too many tries. Wait a minute."})
            stored = read_password_hash()
            if not stored:
                return self._json(403, {"ok": False, "error":
                                        "No password set yet. Run: sudo stampede password"})
            if not check_password(str(body.get("password", "")), stored):
                sessions.failed(addr)
                return self._json(401, {"ok": False, "error": "Wrong password"})
            tok = sessions.new()
            cookie = (f"{COOKIE}={tok}; HttpOnly; SameSite=Strict; Path=/; "
                      f"Max-Age={sessions.ttl}")
            return self._json(200, {"ok": True}, {"Set-Cookie": cookie})

        if path == "/api/logout":
            sessions.drop(self._token())
            return self._json(200, {"ok": True},
                              {"Set-Cookie": f"{COOKIE}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"})

        if not self._authed():
            return self._json(401, {"ok": False, "error": "sign in first"})

        if path == "/api/action":
            req = {"op": "action", "action": body.get("action"), "target": body.get("target"),
                   "confirm": body.get("confirm"), "who": f"admin page, {self.client_address[0]}"}
            return self._agent(req)
        return self._json(404, {"ok": False, "error": "not found"})


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True


def serve(cfg: dict) -> None:
    w = cfg["web"]
    srv = Server((w["bind"], w["port"]), Handler)
    srv.sessions = Sessions(w["session_hours"])
    log.info("admin page on http://%s:%s", w["bind"], w["port"])
    srv.serve_forever()
