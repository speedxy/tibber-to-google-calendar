"""Tests für die state.json-Datei selbst (Rechte, atomarer Ersatz)."""
from __future__ import annotations

import os
import stat

from tibber_charge.state import State, load_state, save_state


def test_state_datei_ist_nur_fuer_den_besitzer_lesbar(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("{}")
    os.chmod(path, 0o664)  # alte, weltlesbare Datei

    state = State()
    state.calendar_id = "cal"
    save_state(str(tmp_path), state)

    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert load_state(str(tmp_path)).calendar_id == "cal"
    assert os.listdir(tmp_path) == ["state.json"]  # keine tmp-Datei übrig


def test_alte_state_datei_mit_event_ids_behaelt_den_hash(tmp_path):
    """event_ids wurde entfernt; alte Dateien dürfen den Hash nicht verlieren,
    sonst würden alle Preis-Termine einmal gelöscht und neu angelegt."""
    import json

    (tmp_path / "state.json").write_text(json.dumps({
        "schema_version": 1,
        "tibber_events": {"events_hash": "abc", "event_ids": ["x"], "confirmed_empty": False},
        "forecast_events": {"events_hash": "def", "event_ids": []},
    }))
    state = load_state(str(tmp_path))
    assert state.tibber_events.events_hash == "abc"
    assert state.forecast_events.events_hash == "def"
