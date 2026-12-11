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


def test_config_default_ohne_block():
    assert DashboardConfig().port == 8130
