"""Kleiner Webserver für das Dashboard, nur Standardbibliothek.

Liefert die Seite (`static/index.html`), `dashboard.json` unter
`/api/snapshot`, die Statistik unter `/api/stats` und die Aktionen unter
`/api/actions` (siehe actions.py). Hält keinen Lock: Der Cron-Lauf schreibt
dashboard.json atomar, Aktionen gehen nur an den Kalender.

Aktionen (POST) nur mit Passwort, nur als JSON und nur von der eigenen Seite
(Origin-Prüfung): Ein Formular einer fremden Seite kann so keine Termine anlegen.
"""
from __future__ import annotations

import base64
import hmac
import json
import logging
import os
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


def _creds(base_dir: str):
    return authenticate(os.path.join(base_dir, "service_account.json"))


def make_handler(base_dir: str, password: str | None, calendar_id: str | None = None):
    class Handler(BaseHTTPRequestHandler):
        server_version = "TibberDashboard"
        sys_version = ""

        def log_message(self, fmt, *args):  # noqa: D401 — leise, nur bei DEBUG
            logging.debug("%s - %s", self.address_string(), fmt % args)

        def _send(self, status: int, body: bytes, content_type: str, cache: str = "no-store") -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                "script-src 'self' 'unsafe-inline'; img-src 'self' data:",
            )
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _authorized(self) -> bool:
            if not password or _password_ok(self.headers.get("Authorization"), password):
                return True
            self.send_response(HTTPStatus.UNAUTHORIZED)
            self.send_header("WWW-Authenticate", 'Basic realm="Laden", charset="UTF-8"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return False

        def do_GET(self):  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path in _PUBLIC:
                name, content_type = _PUBLIC[path]
                with open(os.path.join(STATIC_DIR, name), "rb") as f:
                    self._send(HTTPStatus.OK, f.read(), content_type, cache="max-age=86400")
                return
            if not self._authorized():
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
            if not self._authorized():
                return
            path = self.path.split("?", 1)[0]
            if path not in ("/api/actions", "/api/actions/delete"):
                self._send(HTTPStatus.NOT_FOUND, b"Nicht gefunden", "text/plain; charset=utf-8")
                return
            if not password or not calendar_id:
                self._json(HTTPStatus.FORBIDDEN, {"error": "Aktionen nur mit DASHBOARD.password"})
                return
            if not self._same_origin() or not (self.headers.get("Content-Type") or "").startswith("application/json"):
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
