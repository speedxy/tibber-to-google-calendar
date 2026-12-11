"""Kleiner Webserver für das Dashboard, nur Standardbibliothek.

Liefert die Seite (`static/index.html`), `dashboard.json` unter
`/api/snapshot`, die Statistik unter `/api/stats` und die Aktionen unter
`/api/actions` (siehe actions.py). Hält keinen Lock: Der Cron-Lauf schreibt
dashboard.json atomar, Aktionen gehen nur an den Kalender.

Anmeldung über `/login`: Passwort einmal eingeben, dann gilt ein Cookie
ein Jahr lang (Basic Auth vergaß iOS bei jedem Neustart der Web-App). Das Cookie
ist `<Ausstellzeit>.<HMAC>` mit einem Geheimnis aus `dashboard_secret`; wer das
Passwort ändert oder die Datei löscht, meldet alle Geräte ab. Basic Auth gilt
weiter (Skripte, Tests). Nach `MAX_FAILURES` Fehlversuchen von einer Adresse
ist `BLOCK_SECONDS` Pause.

Aktionen (POST) nur mit Passwort, nur als JSON und nur von der eigenen Seite
(Origin-Prüfung): Ein Formular einer fremden Seite kann so keine Termine anlegen.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import threading
import time
from http.cookies import SimpleCookie
from urllib.parse import parse_qs
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from tibber_charge.config import DashboardConfig
from tibber_charge.dashboard import actions
from tibber_charge.gcal.auth import authenticate
from tibber_charge.gcal.events import create_event, delete_event_by_id
from tibber_charge.dashboard.snapshot import SNAPSHOT_FILE
from tibber_charge.dashboard.stats import cached_stats
from tibber_charge.localtime import now_local

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

_STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
}

# Icons und Manifest ohne Passwort: Browser holen sie teils ohne Anmeldedaten
# (Manifest, apple-touch-icon), und sie verraten nichts.
_PUBLIC = {
    "/icon.svg": ("icon.svg", "image/svg+xml"),
    "/favicon.ico": ("icon-192.png", "image/png"),
    "/icon-192.png": ("icon-192.png", "image/png"),
    "/icon-512.png": ("icon-512.png", "image/png"),
    "/apple-touch-icon.png": ("icon-180.png", "image/png"),
    "/apple-touch-icon-precomposed.png": ("icon-180.png", "image/png"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
}


def _password_ok(header: str | None, password: str) -> bool:
    """Basic Auth: Benutzername egal, nur das Passwort zählt."""
    if not header or not header.startswith("Basic "):
        return False
    try:
        decoded = base64.b64decode(header[6:], validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return False
    _, _, given = decoded.partition(":")
    return hmac.compare_digest(given.encode(), password.encode())


MAX_BODY = 4096

COOKIE = "laden_session"
SESSION_DAYS = 365
SECRET_FILE = "dashboard_secret"
MAX_FAILURES = 5
BLOCK_SECONDS = 60


def _secret(base_dir: str) -> bytes:
    """Geheimnis für die Cookies, beim ersten Start angelegt (0600)."""
    path = os.path.join(base_dir, SECRET_FILE)
    try:
        with open(path, "rb") as f:
            value = f.read().strip()
        if len(value) >= 32:
            return value
    except FileNotFoundError:
        pass
    value = secrets.token_hex(32).encode()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(value)
    return value


def _sign(secret: bytes, password: str, issued: int) -> str:
    return hmac.new(secret, f"{issued}|{password}".encode(), hashlib.sha256).hexdigest()


def make_session(secret: bytes, password: str, now: float) -> str:
    issued = int(now)
    return f"{issued}.{_sign(secret, password, issued)}"


def session_ok(token: str | None, secret: bytes, password: str, now: float) -> bool:
    if not token:
        return False
    issued_s, _, sig = token.partition(".")
    try:
        issued = int(issued_s)
    except ValueError:
        return False
    if not (now - SESSION_DAYS * 86400 <= issued <= now + 60):
        return False
    return hmac.compare_digest(sig, _sign(secret, password, issued))


class _Limiter:
    """Bremse gegen Durchprobieren: nach MAX_FAILURES Fehlern BLOCK_SECONDS Pause."""

    def __init__(self):
        self._lock = threading.Lock()
        self._fails: dict[str, tuple[int, float]] = {}

    def blocked(self, ip: str, now: float) -> bool:
        with self._lock:
            count, until = self._fails.get(ip, (0, 0.0))
            return count >= MAX_FAILURES and now < until

    def fail(self, ip: str, now: float) -> None:
        with self._lock:
            count, until = self._fails.get(ip, (0, 0.0))
            if count >= MAX_FAILURES and now >= until:
                count = 0
            count += 1
            self._fails[ip] = (count, now + BLOCK_SECONDS)

    def ok(self, ip: str) -> None:
        with self._lock:
            self._fails.pop(ip, None)


def _creds(base_dir: str):
    return authenticate(os.path.join(base_dir, "service_account.json"))


def make_handler(base_dir: str, password: str | None, calendar_id: str | None = None):
    secret = _secret(base_dir) if password else b""
    limiter = _Limiter()

    class Handler(BaseHTTPRequestHandler):
        server_version = "TibberDashboard"
        sys_version = ""

        def log_message(self, fmt, *args):  # noqa: D401 — leise, nur bei DEBUG
            logging.debug("%s - %s", self.address_string(), fmt % args)

        def _send(self, status: int, body: bytes, content_type: str, cache: str = "no-store",
                  headers: dict | None = None) -> None:
            self.send_response(status)
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache)
            self.send_header("X-Content-Type-Options", "nosniff")
            # same-origin statt no-referrer: Bei no-referrer schicken Browser in
            # Formularen „Origin: null“, die Anmeldung scheiterte daran (iPhone).
            self.send_header("Referrer-Policy", "same-origin")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                "script-src 'self' 'unsafe-inline'; img-src 'self' data:",
            )
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _ip(self) -> str:
            return self.client_address[0]

        def _cookie(self) -> str | None:
            jar = SimpleCookie()
            try:
                jar.load(self.headers.get("Cookie") or "")
            except Exception:  # noqa: BLE001 — kaputtes Cookie = keins
                return None
            return jar[COOKIE].value if COOKIE in jar else None

        def _redirect(self, location: str, headers: dict | None = None) -> None:
            self._send(HTTPStatus.SEE_OTHER, b"", "text/plain; charset=utf-8",
                       headers={"Location": location, **(headers or {})})

        def _authorized(self, path: str) -> bool:
            if not password or session_ok(self._cookie(), secret, password, time.time()):
                return True
            header = self.headers.get("Authorization")
            if header and not limiter.blocked(self._ip(), time.time()):
                if _password_ok(header, password):
                    return True
                limiter.fail(self._ip(), time.time())
            # Kein WWW-Authenticate: sonst zeigt der Browser wieder sein Passwortfenster
            if path.startswith("/api/"):
                self._json(HTTPStatus.UNAUTHORIZED, {"error": "Nicht angemeldet", "login": "/login"})
            else:
                self._redirect("/login")
            return False

        def _login_page(self, error: str = "", status: int = HTTPStatus.OK) -> None:
            with open(os.path.join(STATIC_DIR, "login.html"), encoding="utf-8") as f:
                page = f.read()
            msg = f'<p class="error" role="alert">{html.escape(error)}</p>' if error else ""
            self._send(status, page.replace("<!--FEHLER-->", msg).encode(), "text/html; charset=utf-8")

        def _login(self) -> None:
            now = time.time()
            if limiter.blocked(self._ip(), now):
                self._login_page(f"Zu viele Fehlversuche. Bitte {BLOCK_SECONDS} Sekunden warten.",
                                 HTTPStatus.TOO_MANY_REQUESTS)
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = MAX_BODY + 1
            # Keine Origin-Prüfung: ein fremdes Formular kann höchstens mit dem
            # richtigen Passwort anmelden, und das kennt es nicht.
            if length > MAX_BODY:
                self._login_page("Ungültige Anfrage.", HTTPStatus.BAD_REQUEST)
                return
            form = parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
            given = (form.get("password") or [""])[0]
            if not hmac.compare_digest(given.encode(), password.encode()):
                limiter.fail(self._ip(), now)
                self._login_page("Passwort falsch.", HTTPStatus.UNAUTHORIZED)
                return
            limiter.ok(self._ip())
            token = make_session(secret, password, now)
            self._redirect("/", {"Set-Cookie": (
                f"{COOKIE}={token}; Max-Age={SESSION_DAYS * 86400}; Path=/; HttpOnly; SameSite=Lax")})

        def do_GET(self):  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path in _PUBLIC:
                name, content_type = _PUBLIC[path]
                with open(os.path.join(STATIC_DIR, name), "rb") as f:
                    self._send(HTTPStatus.OK, f.read(), content_type, cache="max-age=86400")
                return
            if path == "/login":
                if not password:
                    self._redirect("/")
                else:
                    self._login_page()
                return
            if path == "/logout":
                self._redirect("/login", {"Set-Cookie": f"{COOKIE}=; Max-Age=0; Path=/; HttpOnly; SameSite=Lax"})
                return
            if not self._authorized(path):
                return
            if path in _STATIC:
                name, content_type = _STATIC[path]
                with open(os.path.join(STATIC_DIR, name), "rb") as f:
                    self._send(HTTPStatus.OK, f.read(), content_type)
            elif path == "/api/snapshot":
                try:
                    with open(os.path.join(base_dir, SNAPSHOT_FILE), "rb") as f:
                        body = f.read()
                except FileNotFoundError:
                    self._send(
                        HTTPStatus.SERVICE_UNAVAILABLE,
                        b'{"error": "dashboard.json fehlt noch, erst nach dem naechsten Lauf da."}',
                        "application/json",
                    )
                    return
                self._send(HTTPStatus.OK, body, "application/json")
            elif path == "/api/stats":
                try:
                    stats = cached_stats(base_dir, now_local())
                except Exception as e:  # noqa: BLE001 — Seite soll trotzdem laden
                    logging.exception("Statistik fehlgeschlagen")
                    self._send(HTTPStatus.INTERNAL_SERVER_ERROR,
                               json.dumps({"error": str(e)}).encode(), "application/json")
                    return
                self._send(HTTPStatus.OK, json.dumps(stats).encode(), "application/json")
            elif path == "/api/actions":
                self._json(HTTPStatus.OK, {
                    "enabled": bool(password and calendar_id),
                    "actions": actions.current_actions(base_dir, now_local()),
                })
            else:
                self._send(HTTPStatus.NOT_FOUND, b"Nicht gefunden", "text/plain; charset=utf-8")

        do_HEAD = do_GET

        def _json(self, status, payload) -> None:
            self._send(status, json.dumps(payload, ensure_ascii=False).encode(), "application/json")

        def _same_origin(self) -> bool:
            origin = self.headers.get("Origin")
            if origin is None:
                return True   # kein Browser-Formular einer fremden Seite
            host = self.headers.get("Host", "")
            return origin in (f"http://{host}", f"https://{host}")

        def do_POST(self):  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path == "/login" and password:
                self._login()
                return
            if not self._authorized(path):
                return
            if path not in ("/api/actions", "/api/actions/delete"):
                self._send(HTTPStatus.NOT_FOUND, b"Nicht gefunden", "text/plain; charset=utf-8")
                return
            if not password or not calendar_id:
                self._json(HTTPStatus.FORBIDDEN, {"error": "Aktionen nur mit DASHBOARD.password"})
                return
            if not self._same_origin() or not (self.headers.get("Content-Type") or "").startswith("application/json"):
                logging.warning("Aktion abgelehnt: Origin=%r Host=%r Content-Type=%r", self.headers.get("Origin"),
                                self.headers.get("Host"), self.headers.get("Content-Type"))
                self._json(HTTPStatus.FORBIDDEN, {"error": "Nur von der Dashboard-Seite"})
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = MAX_BODY + 1
            if length > MAX_BODY:
                self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "Anfrage zu groß"})
                return
            try:
                payload = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(payload, dict):
                    raise ValueError
            except ValueError:
                self._json(HTTPStatus.BAD_REQUEST, {"error": "Ungültige Anfrage"})
                return
            creds = _creds(base_dir)
            if creds is None:
                self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "Keine Kalender-Anmeldung (service_account.json)"})
                return
            try:
                if path == "/api/actions":
                    result = actions.create(base_dir, calendar_id, creds, payload, now_local(), create_event)
                else:
                    actions.delete(base_dir, creds, str(payload.get("id", "")), delete_event_by_id)
                    result = {"deleted": payload.get("id")}
            except actions.ActionError as e:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
                return
            except RuntimeError as e:
                self._json(HTTPStatus.BAD_GATEWAY, {"error": str(e)})
                return
            actions.trigger_run(base_dir)
            self._json(HTTPStatus.OK, result)

    return Handler


def serve(base_dir: str, config: DashboardConfig, calendar_id: str | None = None) -> None:
    if not config.password and config.host not in ("127.0.0.1", "localhost", "::1"):
        logging.warning(
            "⚠️ Dashboard ohne Passwort im Netz erreichbar. DASHBOARD.password setzen, "
            "spätestens sobald es Aktionen gibt."
        )
    httpd = ThreadingHTTPServer(
        (config.host, config.port), make_handler(base_dir, config.password, calendar_id),
    )
    logging.warning(f"📊 Dashboard läuft auf http://{config.host}:{config.port}/")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
