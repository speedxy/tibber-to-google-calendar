from __future__ import annotations

import logging
from datetime import datetime

import httplib2
from google.auth.exceptions import GoogleAuthError
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from tibber_charge.localtime import timezone_name, to_local


# HTTP-Status für "Termin gibt es nicht mehr": 404 nie da gewesen, 410 schon gelöscht.
_GONE = (404, 410)

# Alles, was ein Kalender-Aufruf werfen kann: HTTP-Fehler von Google, aber auch
# DNS-/Verbindungsfehler (httplib2, OSError) und ein gescheiterter Token-Abruf
# (google.auth). Früher wurde nur HttpError gefangen, ein Netzausfall brach den
# Lauf mit Traceback ab, noch vor Wallbox-Schaltung und Heartbeat.
CALENDAR_ERRORS = (HttpError, httplib2.HttpLib2Error, GoogleAuthError, OSError)

# Wiederholungen bei 5xx/429/Verbindungsfehler (googleapiclient, mit Backoff).
# Nicht für insert: Ein Timeout nach erfolgreichem Anlegen ergäbe ein Duplikat.
NUM_RETRIES = 2


class CalendarUnavailable(Exception):
    """Der Kalender ließ sich nicht lesen. Bewusst kein "keine Termine":
    Der Aufrufer darf daraus nicht schließen, dass Ladeziele oder Sperrzonen
    gelöscht wurden."""


# (creds, service) des laufenden Prozesses.
_service_cache: tuple | None = None


def calendar_service(creds: Credentials):
    """Calendar-Client, einmal pro Lauf gebaut und wiederverwendet.

    Vorher baute jeder einzelne API-Aufruf einen neuen Client samt neuer
    TLS-Verbindung (bei Preiswechsel 20 bis 40 pro Lauf).
    """
    global _service_cache
    if _service_cache is None or _service_cache[0] is not creds:
        _service_cache = (creds, build("calendar", "v3", credentials=creds))
    return _service_cache[1]


def reset_service_cache() -> None:
    """Für Tests: Jeder Test bringt seinen eigenen Client-Mock mit."""
    global _service_cache
    _service_cache = None


def _status(error: Exception) -> int | None:
    """HTTP-Status eines HttpError, sonst None (Netzfehler)."""
    return getattr(getattr(error, "resp", None), "status", None)


def create_event(
    start_time: datetime,
    end_time: datetime,
    summary: str,
    calendar_id: str,
    creds: Credentials,
    description: str = "",
    reminders_minutes: list[int] | None = None,
    color_id: str | None = None,
) -> str | None:
    """Erstellt einen Google-Kalendereintrag und gibt die Event-ID zurück.

    Standardmäßig werden keine Erinnerungen gesetzt (auch keine Kalender-
    Defaults). Über `reminders_minutes` können Popup-Erinnerungen in
    Minuten vor dem Start angegeben werden. `color_id` setzt die
    Google-Kalenderfarbe des Termins (Ampel, siehe `price_events_sync`).

    Start und Ende werden in die lokale Zeitzone (`localtime`) umgerechnet,
    damit der Termin nicht in GMT angelegt wird.

    Returnt die Event-ID bei Erfolg, sonst None.
    """
    start_time = to_local(start_time)
    end_time = to_local(end_time)
    tz_name = timezone_name()
    try:
        service = calendar_service(creds)
        overrides = [
            {"method": "popup", "minutes": minutes}
            for minutes in (reminders_minutes or [])
        ]
        event = {
            "summary": summary,
            "description": description,
            "start": {"dateTime": start_time.isoformat(), "timeZone": tz_name},
            "end": {"dateTime": end_time.isoformat(), "timeZone": tz_name},
            "reminders": {"useDefault": False, "overrides": overrides},
        }
        if color_id:
            event["colorId"] = color_id
        result = service.events().insert(calendarId=calendar_id, body=event).execute()

        start_str = start_time.strftime("%d.%m. %H:%M")
        end_str = end_time.strftime("%d.%m. %H:%M")
        logging.info(f"✅ Erstellt: {summary} ({start_str} - {end_str})")
        return result.get("id")

    except CALENDAR_ERRORS as error:
        logging.error(f"❌ Fehler beim Erstellen von Events: {error}")
        return None


def _list_all_events(
    service,
    calendar_id: str,
    start_time: datetime,
    end_time: datetime,
) -> list[dict]:
    """Listet ALLE Events im Zeitraum, mit Pagination via nextPageToken.

    Google-API liefert default 250 Items/Page. Bei mehr Events ohne Pagination
    werden Folgeseiten ignoriert → Duplikate akkumulieren über Zeit.
    """
    items: list[dict] = []
    page_token: str | None = None
    while True:
        request_kwargs = {
            "calendarId": calendar_id,
            "timeMin": start_time.isoformat(),
            "timeMax": end_time.isoformat(),
            "singleEvents": True,
            "maxResults": 2500,  # API-Maximum
        }
        if page_token:
            request_kwargs["pageToken"] = page_token
        response = service.events().list(**request_kwargs).execute(num_retries=NUM_RETRIES)
        items.extend(response.get("items", []))
        page_token = response.get("nextPageToken")
        if not page_token:
            break
    return items


def delete_events_matching(
    calendar_id: str,
    creds: Credentials,
    start_time: datetime,
    end_time: datetime,
    search_string: str,
) -> int:
    """Löscht alle Events im Zeitraum, deren Summary `search_string` enthält.

    Liefert die Anzahl erfolgreicher Deletes. Per-Event try/except sorgt
    dafür, dass ein einzelner fehlgeschlagener Delete den restlichen Loop
    NICHT abbricht — vorher führte ein HttpError beim ersten Event dazu,
    dass alle nachfolgenden Duplikate stehen blieben.
    """
    try:
        service = calendar_service(creds)
        items = _list_all_events(service, calendar_id, start_time, end_time)
    except CALENDAR_ERRORS as error:
        logging.error(f"❌ Fehler beim Listen für Delete-by-Hashtag: {error}")
        return 0

    deleted = 0
    for event in items:
        if search_string not in event.get("summary", ""):
            continue
        eid = event.get("id")
        if not eid:
            continue
        try:
            service.events().delete(calendarId=calendar_id, eventId=eid).execute(num_retries=NUM_RETRIES)
            logging.info(f"🗑️ Gelöscht: {event.get('summary', eid)}")
            deleted += 1
        except CALENDAR_ERRORS as error:
            if _status(error) in _GONE:
                logging.info(f"ℹ️ Event {eid} bereits weg ({_status(error)}).")
                deleted += 1
            else:
                logging.error(f"❌ Delete fehlgeschlagen für {eid}: {error}")
    return deleted


def list_events_matching(
    calendar_id: str,
    creds: Credentials,
    start_time: datetime,
    end_time: datetime,
    search_string: str,
) -> list[dict]:
    """Listet Events im Zeitraum, deren Summary `search_string` enthält.

    Liefert eine Liste von `{id, summary}`-Dicts. Bei API-Fehler leere Liste.
    Paginiert intern, damit auch >250 Events sauber abgefragt werden.
    """
    try:
        service = calendar_service(creds)
        items = _list_all_events(service, calendar_id, start_time, end_time)
    except CALENDAR_ERRORS as error:
        logging.error(f"❌ Fehler beim Listen von Events: {error}")
        return []
    return [
        {"id": e.get("id", ""), "summary": e.get("summary", "")}
        for e in items
        if search_string in e.get("summary", "")
    ]


def delete_event_by_id(
    calendar_id: str,
    creds: Credentials,
    event_id: str,
) -> bool:
    """Löscht ein einzelnes Event per ID. Liefert True bei Erfolg, False sonst.

    404/410-Fehler (Event existiert nicht mehr bzw. wurde schon gelöscht)
    gelten als Erfolg — der Endzustand ist erreicht.
    """
    try:
        service = calendar_service(creds)
        service.events().delete(calendarId=calendar_id, eventId=event_id).execute(num_retries=NUM_RETRIES)
        logging.info(f"🗑️ Gelöscht: {event_id}")
        return True
    except CALENDAR_ERRORS as error:
        if _status(error) in _GONE:
            logging.info(f"ℹ️ Event {event_id} existiert nicht mehr ({_status(error)}) — überspringe.")
            return True
        logging.error(f"❌ Fehler beim Löschen Event {event_id}: {error}")
        return False


def update_event(
    calendar_id: str,
    creds: Credentials,
    event_id: str,
    end_time: datetime | None,
    summary: str | None = None,
    description: str | None = None,
) -> bool:
    """Patcht Ende (None = unverändert) und optional Titel/Beschreibung eines
    Events. Start, Farbe und Erinnerungen bleiben unverändert.

    Liefert True bei Erfolg.
    """
    body: dict = {}
    if end_time is not None:
        body["end"] = {"dateTime": to_local(end_time).isoformat(), "timeZone": timezone_name()}
    if summary is not None:
        body["summary"] = summary
    if description is not None:
        body["description"] = description
    try:
        service = calendar_service(creds)
        service.events().patch(calendarId=calendar_id, eventId=event_id, body=body).execute(num_retries=NUM_RETRIES)
        detail = f" (Ende {to_local(end_time).strftime('%d.%m. %H:%M')})" if end_time is not None else ""
        logging.info(f"✏️ Event angepasst: {event_id}{detail}")
        return True
    except CALENDAR_ERRORS as error:
        logging.error(f"❌ Fehler beim Patchen Event {event_id}: {error}")
        return False


def update_event_description(
    calendar_id: str,
    creds: Credentials,
    event_id: str,
    description: str,
) -> bool:
    """Patcht nur die description eines Events. Andere Felder bleiben unverändert.

    Liefert True bei Erfolg.
    """
    try:
        service = calendar_service(creds)
        service.events().patch(
            calendarId=calendar_id,
            eventId=event_id,
            body={"description": description},
        ).execute(num_retries=NUM_RETRIES)
        logging.info(f"✏️ Description aktualisiert: {event_id}")
        return True
    except CALENDAR_ERRORS as error:
        logging.error(f"❌ Fehler beim Patchen Event {event_id}: {error}")
        return False
