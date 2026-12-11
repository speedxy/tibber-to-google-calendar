"""Dashboard: Momentaufnahme (günstige Phasen, dashboard.json) und Webserver."""
from __future__ import annotations

import base64
import json
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

import pytest

from tibber_charge.config import DashboardConfig
from tibber_charge.dashboard import server
from tibber_charge.dashboard.snapshot import build_snapshot, cheap_phases, write_snapshot
from tibber_charge.prices.types import UnifiedPrice
from tibber_charge.state import State

TZ = timezone(timedelta(hours=1))
NOW = datetime(2026, 12, 11, 20, 0, tzinfo=TZ)


def _prices(totals, start=NOW, source="tibber"):
    return [
        UnifiedPrice(
            startsAt=(start + timedelta(minutes=15 * i)).isoformat(),
            total=t, level="NORMAL", source=source,
            confidence=1.0 if source == "tibber" else 0.8,
        )
        for i, t in enumerate(totals)
    ]


def test_guenstige_phase_wird_gefunden_und_markiert():
    totals = [0.40] * 8 + [0.20] * 4 + [0.40] * 8
    phases = cheap_phases(_prices(totals), NOW)
    assert len(phases) == 1
    ph = phases[0]
    assert ph["start"] == (NOW + timedelta(hours=2)).isoformat()
    assert ph["end"] == (NOW + timedelta(hours=3)).isoformat()
    assert ph["avg"] == pytest.approx(0.20)
    assert ph["best"] is True


def test_kurze_teure_luecke_unterbricht_die_phase_nicht():
    totals = [0.40] * 8 + [0.20, 0.20, 0.35, 0.20, 0.20] + [0.40] * 8
    phases = cheap_phases(_prices(totals), NOW)
    assert len(phases) == 1
    assert phases[0]["max"] == pytest.approx(0.35)


def test_einzelne_viertelstunde_ist_keine_phase():
    totals = [0.40] * 8 + [0.10] + [0.40] * 8
    assert cheap_phases(_prices(totals), NOW) == []


def test_vergangene_preise_zaehlen_nicht():
    past = _prices([0.05] * 8, start=NOW - timedelta(hours=3))
    future = _prices([0.40] * 4 + [0.30] * 4 + [0.40] * 4)
    phases = cheap_phases(past + future, NOW)
    assert [p["avg"] for p in phases] == [pytest.approx(0.30)]


def test_phase_traegt_die_unsicherste_quelle():
    tibber = _prices([0.40] * 4 + [0.20] * 2)
    forecast = _prices([0.20] * 2 + [0.40] * 6, start=NOW + timedelta(minutes=90), source="epex_predictor")
    phases = cheap_phases(tibber + forecast, NOW)
    assert phases[0]["source"] == "epex_predictor"
    assert phases[0]["confidence"] == pytest.approx(0.8)


def test_snapshot_wird_atomar_geschrieben(tmp_path):
    snap = build_snapshot(
        now=NOW, prices=_prices([0.3] * 8), plans=[], targets_by_id={},
        vehicle_status=None, state=State(), replanned=True,
        context={"window_end": NOW + timedelta(hours=2), "blocked": [(NOW, NOW + timedelta(hours=1))]},
    )
    write_snapshot(str(tmp_path), snap)
    data = json.loads((tmp_path / "dashboard.json").read_text())
    assert data["periods"]["nocharge"] == [[NOW.isoformat(), (NOW + timedelta(hours=1)).isoformat()]]
    assert len(data["prices"]) == 8
    assert [p.name for p in tmp_path.iterdir()] == ["dashboard.json"]


@pytest.fixture
def dashboard(tmp_path):
    def start(password=None):
        handler = server.make_handler(str(tmp_path), password)
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        started.append(httpd)
        return f"http://127.0.0.1:{httpd.server_address[1]}"

    started = []
    yield start, tmp_path
    for httpd in started:
        httpd.shutdown()
        httpd.server_close()


def _get(url, password=None):
    req = urllib.request.Request(url)
    if password:
        req.add_header("Authorization", "Basic " + base64.b64encode(f"x:{password}".encode()).decode())
    with urllib.request.urlopen(req, timeout=5) as res:
        return res.status, res.read()


def test_server_liefert_seite_und_snapshot(dashboard):
    start, base = dashboard
    url = start()
    (base / "dashboard.json").write_text('{"version": 1}')
    status, body = _get(url + "/")
    assert status == 200 and b"<html" in body
    assert _get(url + "/api/snapshot") == (200, b'{"version": 1}')


def test_server_ohne_snapshot_meldet_503(dashboard):
    start, _ = dashboard
    with pytest.raises(urllib.error.HTTPError) as err:
        _get(start() + "/api/snapshot")
    assert err.value.code == 503


def test_server_liefert_keine_anderen_dateien(dashboard):
    start, base = dashboard
    (base / "config.json").write_text("{}")
    url = start()
    for path in ("/config.json", "/../config.json", "/static/../../config.json"):
        with pytest.raises(urllib.error.HTTPError) as err:
            _get(url + path)
        assert err.value.code == 404


def test_passwortschutz(dashboard):
    start, base = dashboard
    (base / "dashboard.json").write_text("{}")
    url = start(password="geheim")
    with pytest.raises(urllib.error.HTTPError) as err:
        _get(url + "/api/snapshot")
    assert err.value.code == 401
    with pytest.raises(urllib.error.HTTPError):
        _get(url + "/api/snapshot", password="falsch")
    assert _get(url + "/api/snapshot", password="geheim")[0] == 200


def test_icons_und_manifest_ohne_passwort(dashboard):
    start, _ = dashboard
    url = start(password="geheim")
    for path in ("/apple-touch-icon.png", "/icon-192.png", "/icon-512.png", "/icon.svg",
                 "/favicon.ico", "/manifest.webmanifest"):
        status, body = _get(url + path)
        assert status == 200 and body
    manifest = json.loads(_get(url + "/manifest.webmanifest")[1])
    for icon in manifest["icons"]:
        assert _get(url + icon["src"])[0] == 200
    status, _, headers = _raw(url, "GET", "/")
    assert status == 303 and headers["Location"] == "/login"


def _raw(url, method, path, body=None, headers=None):
    """Anfrage ohne Weiterleitung, liefert (Status, Body, Header)."""
    import http.client
    host, port = url.removeprefix("http://").split(":")
    conn = http.client.HTTPConnection(host, int(port), timeout=5)
    conn.request(method, path, body=body, headers=headers or {})
    res = conn.getresponse()
    data = res.read()
    conn.close()
    return res.status, data, res.headers


def _login(url, password):
    return _raw(url, "POST", "/login", body=f"password={password}",
                headers={"Content-Type": "application/x-www-form-urlencoded"})


def test_anmeldung_setzt_cookie_fuer_ein_jahr(dashboard):
    start, base = dashboard
    (base / "dashboard.json").write_text('{"version": 1}')
    url = start(password="geheim")
    status, body, _ = _raw(url, "GET", "/login")
    assert status == 200 and b'type="password"' in body

    status, _, headers = _login(url, "geheim")
    assert status == 303 and headers["Location"] == "/"
    cookie = headers["Set-Cookie"]
    assert "HttpOnly" in cookie and f"Max-Age={365 * 86400}" in cookie
    token = cookie.split(";")[0]
    status, body, _ = _raw(url, "GET", "/api/snapshot", headers={"Cookie": token})
    assert (status, body) == (200, b'{"version": 1}')
    assert _raw(url, "GET", "/", headers={"Cookie": token})[0] == 200
    # Geheimnis liegt nur für den Besitzer lesbar im base_dir
    assert (base / "dashboard_secret").stat().st_mode & 0o077 == 0


def test_anmeldung_mit_origin_null(dashboard):
    """iPhone-Formular schickte „Origin: null“ und bekam „Ungültige Anfrage“."""
    start, _ = dashboard
    url = start(password="geheim")
    status, _, headers = _raw(url, "POST", "/login", body="password=geheim", headers={
        "Content-Type": "application/x-www-form-urlencoded", "Origin": "null"})
    assert status == 303 and "laden_session=" in headers["Set-Cookie"]
    assert _raw(url, "GET", "/login")[2]["Referrer-Policy"] == "same-origin"


def test_anmeldung_falsches_passwort_und_bremse(dashboard):
    start, _ = dashboard
    url = start(password="geheim")
    status, body, headers = _login(url, "falsch")
    assert status == 401 and "Passwort falsch".encode() in body and "Set-Cookie" not in headers
    for _ in range(server.MAX_FAILURES - 1):
        _login(url, "falsch")
    # gesperrt, auch mit richtigem Passwort
    status, body, _ = _login(url, "geheim")
    assert status == 429 and b"warten" in body


def test_session_cookie_pruefung():
    secret = b"x" * 64
    now = 1_800_000_000
    token = server.make_session(secret, "geheim", now)
    assert server.session_ok(token, secret, "geheim", now + 300 * 86400)
    assert not server.session_ok(token, secret, "geheim", now + 366 * 86400)   # abgelaufen
    assert not server.session_ok(token, secret, "neu", now)                    # Passwort geändert
    assert not server.session_ok(token, b"y" * 64, "geheim", now)              # Geheimnis neu
    assert not server.session_ok(token[:-1] + "0", secret, "geheim", now)
    assert not server.session_ok("kaputt", secret, "geheim", now)
    assert not server.session_ok(None, secret, "geheim", now)


def test_ohne_anmeldung_api_401_ohne_browserfenster(dashboard):
    start, _ = dashboard
    url = start(password="geheim")
    status, body, headers = _raw(url, "GET", "/api/snapshot")
    assert status == 401 and "WWW-Authenticate" not in headers
    assert json.loads(body)["login"] == "/login"


def test_abmelden_loescht_cookie(dashboard):
    start, _ = dashboard
    url = start(password="geheim")
    status, _, headers = _raw(url, "GET", "/logout")
    assert status == 303 and headers["Location"] == "/login"
    assert "Max-Age=0" in headers["Set-Cookie"]


def test_ohne_passwort_keine_anmeldeseite(dashboard):
    start, _ = dashboard
    url = start()
    status, _, headers = _raw(url, "GET", "/login")
    assert status == 303 and headers["Location"] == "/"


def test_config_default_ohne_block():
    assert DashboardConfig().port == 8130


# --- Aktionen ---------------------------------------------------------------

from tibber_charge.dashboard import actions  # noqa: E402


def test_aktion_ladeziel_wird_geprueft():
    kind, start, end, title = actions.build_event(
        {"type": "charge", "soc": "80", "deadline": (NOW + timedelta(hours=5)).isoformat()}, NOW)
    assert (kind, title) == ("charge", "80% #charge")
    assert end - start == timedelta(minutes=15)
    for bad in (
        {"type": "charge", "soc": 0, "deadline": (NOW + timedelta(hours=5)).isoformat()},
        {"type": "charge", "soc": 80, "deadline": (NOW - timedelta(hours=1)).isoformat()},
        {"type": "charge", "soc": 80, "deadline": "2026-12-12T10:00"},   # ohne Zeitzone
        {"type": "nocharge", "start": NOW.isoformat(), "end": NOW.isoformat()},
        {"type": "noauto", "start": NOW.isoformat(), "end": (NOW + timedelta(days=40)).isoformat()},
        {"type": "nocharge", "start": (NOW + timedelta(days=70)).isoformat(),
         "end": (NOW + timedelta(days=71)).isoformat()},
        {"type": "loeschen"},
    ):
        with pytest.raises(actions.ActionError):
            actions.build_event(bad, NOW)


def test_aktion_anlegen_und_nur_eigene_loeschen(tmp_path):
    base = str(tmp_path)
    created = []

    def fake_create(start, end, title, calendar_id, creds, description=""):
        created.append((title, calendar_id))
        return "evt-1"

    entry = actions.create(base, "kal", object(), {
        "type": "nocharge", "start": (NOW + timedelta(hours=1)).isoformat(),
        "end": (NOW + timedelta(hours=3)).isoformat(),
    }, NOW, fake_create)
    assert created == [("Nicht laden #nocharge", "kal")]
    assert [a["id"] for a in actions.current_actions(base, NOW)] == ["evt-1"]

    deleted = []
    with pytest.raises(actions.ActionError):
        actions.delete(base, object(), "fremder-termin", lambda *a: deleted.append(a) or True)
    assert deleted == []
    actions.delete(base, object(), entry["id"], lambda cal, creds, eid: deleted.append((cal, eid)) or True)
    assert deleted == [("kal", "evt-1")]
    assert actions.current_actions(base, NOW) == []


def test_alte_aktionen_fallen_aus_der_liste(tmp_path):
    base = str(tmp_path)
    actions.save_actions(base, [
        {"id": "alt", "start": (NOW - timedelta(days=3)).isoformat(), "end": (NOW - timedelta(days=2)).isoformat()},
        {"id": "neu", "start": (NOW + timedelta(days=1)).isoformat(), "end": (NOW + timedelta(days=2)).isoformat()},
    ])
    assert [a["id"] for a in actions.current_actions(base, NOW)] == ["neu"]
    assert [a["id"] for a in actions.load_actions(base)] == ["neu"]


def _post(url, payload, password="geheim", origin=None, content_type="application/json"):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST")
    req.add_header("Content-Type", content_type)
    if password:
        req.add_header("Authorization", "Basic " + base64.b64encode(f"x:{password}".encode()).decode())
    if origin:
        req.add_header("Origin", origin)
    with urllib.request.urlopen(req, timeout=5) as res:
        return res.status, json.loads(res.read())


@pytest.fixture
def action_server(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "_creds", lambda base_dir: object())
    monkeypatch.setattr(server, "create_event", lambda *a, **kw: "evt-9")
    monkeypatch.setattr(server, "delete_event_by_id", lambda *a: True)
    runs = []
    monkeypatch.setattr(actions, "trigger_run", lambda base_dir: runs.append(base_dir))
    httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(str(tmp_path), "geheim", "kal"))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}"
    yield url, runs
    httpd.shutdown()
    httpd.server_close()


def _future_payload():
    start = datetime.now(timezone.utc) + timedelta(hours=2)
    return {"type": "noauto", "start": start.isoformat(), "end": (start + timedelta(hours=4)).isoformat()}


def test_post_legt_an_und_startet_planung(action_server):
    url, runs = action_server
    status, body = _post(url + "/api/actions", _future_payload(), origin=url)
    assert status == 200 and body["id"] == "evt-9" and body["title"] == "Auto-Planung aus #noauto"
    assert len(runs) == 1
    status, body = _post(url + "/api/actions/delete", {"id": "evt-9"}, origin=url)
    assert status == 200 and len(runs) == 2


@pytest.mark.parametrize("kwargs,code", [
    ({"password": None}, 401),
    ({"origin": "http://boese.example"}, 403),
    ({"content_type": "text/plain"}, 403),
])
def test_post_schutz(action_server, kwargs, code):
    url, runs = action_server
    with pytest.raises(urllib.error.HTTPError) as err:
        _post(url + "/api/actions", _future_payload(), **kwargs)
    assert err.value.code == code
    assert runs == []


def test_post_ohne_passwort_konfiguriert_verboten(dashboard):
    start, _ = dashboard
    url = start(password=None)
    with pytest.raises(urllib.error.HTTPError) as err:
        _post(url + "/api/actions", _future_payload(), password=None)
    assert err.value.code == 403


def test_post_ungueltige_eingabe_400(action_server):
    url, runs = action_server
    with pytest.raises(urllib.error.HTTPError) as err:
        _post(url + "/api/actions", {"type": "charge", "soc": 500, "deadline": "x"})
    assert err.value.code == 400
    assert runs == []
