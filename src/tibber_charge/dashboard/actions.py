"""Aktionen aus dem Dashboard: Termine anlegen statt eigener Steuerung.

Das Dashboard legt `#charge`-, `#nocharge`- und `#noauto`-Termine im
Kalender an. Damit gilt die ganze Planungslogik unverändert, man sieht die
Aktion auch im Kalender und kann sie dort ändern oder löschen. Gelöscht
werden aus dem Dashboard nur Termine, die es selbst angelegt hat (Liste in
`dashboard_actions.json`), nie andere Termine.

Nach einer Aktion startet ein Planungslauf im Hintergrund. Hält der Cron-Lauf
gerade den Lock, beendet sich der neue Lauf sofort; dann greift der nächste Cron.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from datetime import datetime, timedelta

from dateutil import parser as date_parser

from tibber_charge.localtime import timezone_name, to_local

ACTIONS_FILE = "dashboard_actions.json"
MAX_SPAN = timedelta(days=31)
MAX_AHEAD = timedelta(days=60)
# Angelegte Termine bleiben so lange nach ihrem Ende in der Liste.
KEEP_AFTER_END = timedelta(days=1)
DESCRIPTION = "Angelegt im Lade-Dashboard."

KINDS = {
    "charge": "Ladeziel",
    "nocharge": "Nicht laden",
    "noauto": "Auto-Planung aus",
}


class ActionError(ValueError):
    """Ungültige Eingabe; die Meldung geht an die Seite."""


def _parse_time(value, name: str) -> datetime:
    try:
        dt = date_parser.isoparse(str(value))
    except (ValueError, TypeError):
        raise ActionError(f"{name}: keine gültige Zeit") from None
    if dt.tzinfo is None:
        raise ActionError(f"{name}: Zeitzone fehlt")
    return dt


def build_event(payload: dict, now: datetime) -> tuple[str, datetime, datetime, str]:
    """Prüft die Eingabe und liefert (Art, Beginn, Ende, Titel)."""
    kind = payload.get("type")
    if kind not in KINDS:
        raise ActionError("Unbekannte Aktion")
    if kind == "charge":
        start = _parse_time(payload.get("deadline"), "Zeitpunkt")
        end = start + timedelta(minutes=15)
        try:
            soc = int(payload.get("soc"))
        except (ValueError, TypeError):
            raise ActionError("Akkustand fehlt") from None
        if not 1 <= soc <= 100:
            raise ActionError("Akkustand muss zwischen 1 und 100 % liegen")
        if start <= now:
            raise ActionError("Der Zeitpunkt liegt in der Vergangenheit")
        title = f"{soc}% #charge"
    else:
        start = _parse_time(payload.get("start"), "Beginn")
        end = _parse_time(payload.get("end"), "Ende")
        if end <= start:
            raise ActionError("Das Ende muss nach dem Beginn liegen")
        if end <= now:
            raise ActionError("Der Zeitraum liegt in der Vergangenheit")
        if end - start > MAX_SPAN:
            raise ActionError("Höchstens 31 Tage am Stück")
        title = "Nicht laden #nocharge" if kind == "nocharge" else "Auto-Planung aus #noauto"
    if start - now > MAX_AHEAD:
        raise ActionError("Höchstens 60 Tage im Voraus")
    return kind, start, end, title


def _path(base_dir: str) -> str:
    return os.path.join(base_dir, ACTIONS_FILE)


def load_actions(base_dir: str) -> list[dict]:
    try:
        with open(_path(base_dir), encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return []
    return data if isinstance(data, list) else []


def save_actions(base_dir: str, actions: list[dict]) -> None:
    path = _path(base_dir)
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(actions, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def current_actions(base_dir: str, now: datetime) -> list[dict]:
    """Angelegte Termine, die noch nicht (lange) vorbei sind; räumt alte aus der Datei."""
    actions = load_actions(base_dir)
    keep = []
    for a in actions:
        try:
            if date_parser.isoparse(a["end"]) + KEEP_AFTER_END > now:
                keep.append(a)
        except (KeyError, ValueError, TypeError):
            continue
    if len(keep) != len(actions):
        save_actions(base_dir, keep)
    return sorted(keep, key=lambda a: a["start"])


def create(base_dir: str, calendar_id: str, creds, payload: dict, now: datetime, create_event) -> dict:
    kind, start, end, title = build_event(payload, now)
    event_id = create_event(start, end, title, calendar_id, creds, description=DESCRIPTION)
    if not event_id:
        raise RuntimeError("Kalender hat den Termin nicht angelegt")
    entry = {
        "id": event_id, "calendar_id": calendar_id, "type": kind, "title": title,
        "start": to_local(start).isoformat(), "end": to_local(end).isoformat(),
        "created_at": now.isoformat(),
    }
    save_actions(base_dir, load_actions(base_dir) + [entry])
    logging.warning(f"📅 Dashboard: {title} {to_local(start):%d.%m. %H:%M}–{to_local(end):%H:%M} angelegt.")
    return entry


def delete(base_dir: str, creds, event_id: str, delete_event_by_id) -> None:
    actions = load_actions(base_dir)
    entry = next((a for a in actions if a.get("id") == event_id), None)
    if entry is None:
        raise ActionError("Nur im Dashboard angelegte Termine lassen sich hier löschen")
    if not delete_event_by_id(entry["calendar_id"], creds, event_id):
        raise RuntimeError("Kalender hat den Termin nicht gelöscht")
    save_actions(base_dir, [a for a in actions if a.get("id") != event_id])
    logging.warning(f"🗑️ Dashboard: {entry.get('title')} gelöscht.")


def trigger_run(base_dir: str) -> None:
    """Planungslauf im Hintergrund starten, Ausgabe ins cron.log wie beim Cron."""
    script = os.path.join(base_dir, "tibber-to-google-calendar.py")
    if not os.path.exists(script):
        return
    env = {**os.environ, "TZ": timezone_name(), "PYTHONWARNINGS": "ignore::FutureWarning"}
    with open(os.path.join(base_dir, "cron.log"), "a") as log:
        subprocess.Popen(
            [sys.executable, script], cwd=base_dir, env=env,
            stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
