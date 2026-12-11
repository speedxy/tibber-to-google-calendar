"""Kleiner Webserver für das Dashboard, nur Standardbibliothek.

Liefert die Seite (`static/index.html`) und `dashboard.json` unter
`/api/snapshot`. Liest nur, schreibt nichts und hält keinen Lock: Der
Cron-Lauf schreibt dashboard.json atomar.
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
from tibber_charge.dashboard.snapshot import SNAPSHOT_FILE
from tibber_charge.dashboard.stats import cached_stats
from tibber_charge.localtime import now_local

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

_STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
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


def make_handler(base_dir: str, password: str | None):
    class Handler(BaseHTTPRequestHandler):
        server_version = "TibberDashboard"
        sys_version = ""

        def log_message(self, fmt, *args):  # noqa: D401 — leise, nur bei DEBUG
            logging.debug("%s - %s", self.address_string(), fmt % args)

        def _send(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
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
            if not self._authorized():
                return
            path = self.path.split("?", 1)[0]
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
            else:
                self._send(HTTPStatus.NOT_FOUND, b"Nicht gefunden", "text/plain; charset=utf-8")

        do_HEAD = do_GET

    return Handler


def serve(base_dir: str, config: DashboardConfig) -> None:
    if not config.password and config.host not in ("127.0.0.1", "localhost", "::1"):
        logging.warning(
            "⚠️ Dashboard ohne Passwort im Netz erreichbar. DASHBOARD.password setzen, "
            "spätestens sobald es Aktionen gibt."
        )
    httpd = ThreadingHTTPServer((config.host, config.port), make_handler(base_dir, config.password))
    logging.warning(f"📊 Dashboard läuft auf http://{config.host}:{config.port}/")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
