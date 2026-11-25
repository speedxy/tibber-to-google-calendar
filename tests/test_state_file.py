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
