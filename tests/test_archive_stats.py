"""Preisarchiv (price_archive.csv) und Dashboard-Statistik."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from tibber_charge.dashboard.stats import build_stats, sessions
from tibber_charge.metering import LOG_FILENAME, LOG_HEADER
from tibber_charge.prices.archive import last_start, load_archive, needs_history, update_archive

TZ = timezone(timedelta(hours=1))
DAY = datetime(2026, 12, 10, 0, 0, tzinfo=TZ)


def _tibber(start, totals):
    return [
        {"startsAt": (start + timedelta(minutes=15 * i)).isoformat(), "total": t, "level": "NORMAL"}
        for i, t in enumerate(totals)
    ]


def test_archiv_wird_angelegt_und_nur_ergaenzt(tmp_path):
    base = str(tmp_path)
    assert needs_history(base, []) is True
    history = [(DAY - timedelta(hours=2), 0.5), (DAY - timedelta(hours=1), 0.4), (DAY, 0.99)]
    assert update_archive(base, _tibber(DAY, [0.3] * 4), history) == 6   # 2 h Verlauf + 4 Viertelstunden
    rows = load_archive(base)
    assert [r[2] for r in rows] == [60, 60, 15, 15, 15, 15]
    assert rows[2][1] == pytest.approx(0.3)   # Tibber schlägt den Stundenwert derselben Zeit
    # Zweiter Lauf mit denselben plus neuen Preisen: nur die neuen kommen dazu.
    assert update_archive(base, _tibber(DAY, [0.3] * 4 + [0.2] * 2), []) == 2
    assert last_start(base) == DAY + timedelta(minutes=75)
    assert update_archive(base, _tibber(DAY, [0.3] * 4), []) == 0


def test_luecke_nach_pause_braucht_verlauf(tmp_path):
    base = str(tmp_path)
    update_archive(base, _tibber(DAY, [0.3] * 4), [])
    assert needs_history(base, _tibber(DAY + timedelta(minutes=60), [0.3])) is False
    assert needs_history(base, _tibber(DAY + timedelta(days=3), [0.3])) is True


def _log(tmp_path, rows):
    lines = [",".join(LOG_HEADER)]
    for start, kwh, price in rows:
        cost = "" if price is None else f"{kwh * price:.4f}"
        lines.append(f"{start.isoformat()},{kwh},{'' if price is None else price},{cost},x,y")
    (tmp_path / LOG_FILENAME).write_text("\n".join(lines) + "\n")


def test_ladevorgaenge_werden_getrennt_und_summiert(tmp_path):
    t = DAY + timedelta(hours=2)
    _log(tmp_path, [
        (t, 2.0, 0.30), (t, 0.5, 0.30),                  # zwei Messintervalle, gleiche Viertelstunde
        (t + timedelta(minutes=15), 2.5, 0.40),
        (t + timedelta(hours=5), 2.5, None),             # neuer Vorgang, ohne Preis
        (t + timedelta(hours=8), 0.01, 0.30),            # Rauschen
    ])
    stats = build_stats(str(tmp_path), DAY + timedelta(days=1))
    s = stats["sessions"]
    assert len(s) == 2
    newest, first = s
    assert first["kwh"] == pytest.approx(5.0)
    assert first["cost"] == pytest.approx(0.75 + 1.0)
    assert first["avg"] == pytest.approx(0.35)
    assert newest["avg"] is None and newest["unpriced_kwh"] == pytest.approx(2.5)


def test_ersparnis_gegen_strompreis_gleicher_tage(tmp_path):
    base = str(tmp_path)
    # Vortag sehr teuer (liegt vor dem Ladeprotokoll und darf nicht zählen), Ladetag 0,30/0,50.
    update_archive(base, _tibber(DAY - timedelta(days=1), [2.0] * 96) + _tibber(DAY, [0.30] * 48 + [0.50] * 48), [])
    _log(tmp_path, [(DAY + timedelta(hours=1), 10.0, 0.30)])
    stats = build_stats(base, DAY + timedelta(days=1))
    total = stats["total"]
    assert total["market_avg"] == pytest.approx(0.40)
    assert total["savings"] == pytest.approx((0.40 - 0.30) * 10)
    month = stats["months"][0]
    assert month["savings"] == pytest.approx(1.0)
    assert month["market_avg"] > 0.40          # ganzer Monat inkl. teurem Vortag
    assert len(stats["profile"]) == 24


def test_ohne_dateien_leere_statistik(tmp_path):
    stats = build_stats(str(tmp_path), DAY)
    assert stats["total"] is None and stats["sessions"] == [] and stats["months"] == []


def test_sessions_leer():
    assert sessions([]) == []
