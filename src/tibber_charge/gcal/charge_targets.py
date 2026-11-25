"""#charge-Events lesen und in ChargeTargets übersetzen.

Title-Spec: ein Hashtag `#charge` (exakt, case-insensitive) + irgendwo eine
Prozentzahl `XX%` (1–3 Ziffern, optional in Klammern, optional mit Leerzeichen)
oder eine Strecke `XXXkm`. Die Strecke rechnet `main` mit der Reichweite des
Autos in einen SoC um (plus Reserve). Fehlt beides, gilt der Ort des Termins:
`main` holt die Entfernung (routing.py) und plant sie wie eine km-Angabe.
Zusätzliche Hashtags (z.B. `#model3`) gelten als Car-ID. Zusatztext davor/danach
wird ignoriert.

Deadline = `event.start`. Das Auto muss zu Event-Beginn geladen sein.

`#nocharge`-Termine sind Sperrzonen: Das Auto hängt in dem Zeitraum nicht an
der Wallbox, der Planer legt dort keine Ladeblöcke hin. `#noauto`-Termine sperren
nur die Auto-Planung (z.B. Urlaub mit eingestecktem Auto), `#auto`-Termine
erlauben sie auch bei `auto_plan_enabled=false`.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time

from dateutil import parser as date_parser
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build

from tibber_charge.gcal.events import CALENDAR_ERRORS, NUM_RETRIES, CalendarUnavailable
from tibber_charge.localtime import local_tz


_HASHTAG_RE = re.compile(r"#(\w+)")
# Erlaubt optionale Klammern um die Zahl (Spec: "[X]% #charge")
_SOC_RE = re.compile(r"\[?\s*(\d{1,3})\s*\]?\s*%")
_KM_RE = re.compile(r"\b(\d{1,4})\s*km\b", re.IGNORECASE)


@dataclass(frozen=True)
class ChargeTarget:
    deadline: datetime
    target_soc: int
    car_id: str | None
    source_event_id: str
    source_event_summary: str
    parse_warnings: tuple[str, ...] = field(default_factory=tuple)
    calendar_id: str = ""   # Kalender, aus dem das Ziel stammt
    writable: bool = True    # Darf der Ladeplan in die Beschreibung geschrieben werden?
    # Strecke aus dem Titel ("150km"). target_soc ist dann bis zur Umrechnung
    # in main._resolve_km_targets nur ein Platzhalter (0).
    target_km: int | None = None
    # Ort des Termins, wenn weder % noch km im Titel stehen (Platzhalter wie oben).
    location: str | None = None


def parse_title(summary: str) -> tuple[int | None, str | None, list[str]]:
    """Parsed Titel eines möglichen #charge-Events.

    Liefert (target_soc, car_id, warnings). target_soc=None heißt "ablehnen".
    car_id ist None, wenn kein zweiter Hashtag vorhanden.
    """
    warnings: list[str] = []
    hashtags = _HASHTAG_RE.findall(summary)
    if not any(h.lower() == "charge" for h in hashtags):
        return None, None, ["kein_#charge_tag"]

    car_tags = [h for h in hashtags if h.lower() != "charge"]
    car_id = car_tags[0].lower() if car_tags else None
    if len(car_tags) > 1:
        warnings.append(f"mehrere_car_tags: {car_tags}")

    soc_matches = _SOC_RE.findall(summary)
    if not soc_matches:
        return None, car_id, warnings + ["keine_soc_gefunden"]
    if parse_km(summary) is not None:
        warnings.append("soc_und_km: nehme %")
    if len(soc_matches) > 1:
        warnings.append(f"mehrere_soc_werte: {soc_matches}, nehme ersten")

    target_soc = int(soc_matches[0])
    if not 1 <= target_soc <= 100:
        warnings.append(f"soc_außerhalb_1_100: {target_soc}")
        return None, car_id, warnings

    return target_soc, car_id, warnings


def parse_km(summary: str) -> int | None:
    """Strecke in km aus dem Titel ("150km", "150 km"), sonst None."""
    match = _KM_RE.search(summary)
    if not match or int(match.group(1)) <= 0:
        return None
    return int(match.group(1))


def _search_events(
    calendar_id: str,
    creds: Credentials,
    time_min: datetime,
    time_max: datetime,
    query: str,
) -> tuple[list[dict], str | None]:
    """Volltextsuche im Kalender, alle Seiten. Liefert (Termine, accessRole).

    Wirft CalendarUnavailable, wenn der Kalender nicht lesbar ist. Eine leere
    Liste hieße "keine Termine": Ein einzelner 503 ließ so für einen Lauf alle
    Ladeziele und #noauto-Termine verschwinden, die #charging-Termine wurden
    gelöscht und die Auto-Planung sprang ein.
    """
    items: list[dict] = []
    access_role: str | None = None
    page_token: str | None = None
    try:
        service = build("calendar", "v3", credentials=creds)
        while True:
            kwargs = {
                "calendarId": calendar_id,
                "timeMin": time_min.isoformat(),
                "timeMax": time_max.isoformat(),
                "singleEvents": True,
                "orderBy": "startTime",
                "q": query,
            }
            if page_token:
                kwargs["pageToken"] = page_token
            response = service.events().list(**kwargs).execute(num_retries=NUM_RETRIES)
            items.extend(response.get("items", []))
            access_role = access_role or response.get("accessRole")
            page_token = response.get("nextPageToken")
            if not page_token:
                break
    except CALENDAR_ERRORS as error:
        raise CalendarUnavailable(f"{query}-Termine nicht lesbar: {error}") from error
    return items, access_role


def load_charge_targets(
    calendar_id: str,
    creds: Credentials,
    time_min: datetime,
    time_max: datetime,
) -> list[ChargeTarget]:
    """Liest #charge-Events aus dem Kalender und parst sie zu ChargeTargets.

    All-Day-Events werden mit Warnung übersprungen (keine konkrete Deadline).
    Eigene #charging-Output-Events werden gar nicht erst gematcht.
    Wirft CalendarUnavailable, wenn der Kalender nicht lesbar ist.
    """
    targets: list[ChargeTarget] = []
    events, access_role = _search_events(calendar_id, creds, time_min, time_max, "#charge")

    # accessRole der Antwort: reader/freeBusyReader → Ladeplan nicht in die Beschreibung schreiben.
    writable = access_role in ("writer", "owner")

    for event in events:
        summary = event.get("summary", "")
        event_id = event.get("id", "")

        # Doppelt absichern: q-Parameter ist fuzzy
        if not any(h.lower() == "charge" for h in _HASHTAG_RE.findall(summary)):
            continue

        start = event.get("start", {})
        if "dateTime" not in start:
            logging.warning(f"⏭️ All-Day #charge-Event übersprungen: {summary!r}")
            continue

        try:
            deadline = date_parser.isoparse(start["dateTime"])
        except (ValueError, TypeError) as e:
            logging.warning(f"⏭️ Unparsbarer Start-Zeitpunkt in #charge-Event {summary!r}: {e}")
            continue

        target_soc, car_id, warnings = parse_title(summary)
        target_km = parse_km(summary) if "keine_soc_gefunden" in warnings else None
        location = (event.get("location") or "").strip() or None
        if target_km is None and "keine_soc_gefunden" in warnings and location:
            target_soc = 0
            warnings = [w for w in warnings if w != "keine_soc_gefunden"]
        else:
            location = None
        if target_km is not None:
            target_soc = 0
            warnings = [w for w in warnings if w != "keine_soc_gefunden"]
        if target_soc is None:
            logging.warning(f"⏭️ #charge ohne erkennbares Ziel: {summary!r} ({warnings})")
            continue

        targets.append(
            ChargeTarget(
                deadline=deadline,
                target_soc=target_soc,
                car_id=car_id,
                source_event_id=event_id,
                source_event_summary=summary,
                parse_warnings=tuple(warnings),
                calendar_id=calendar_id,
                writable=writable,
                target_km=target_km,
                location=location,
            )
        )

    return targets


@dataclass(frozen=True)
class BlockedPeriod:
    """Sperrzone aus einem #nocharge-Termin: [start, end)."""
    start: datetime
    end: datetime
    summary: str


def _event_time(value: dict) -> datetime:
    """Start/Ende eines Termins; ganztägige Termine beginnen um 00:00 lokal."""
    if "dateTime" in value:
        return date_parser.isoparse(value["dateTime"])
    return datetime.combine(date.fromisoformat(value["date"]), time(), tzinfo=local_tz())


def load_blocked_periods(
    calendar_id: str,
    creds: Credentials,
    time_min: datetime,
    time_max: datetime,
) -> list[BlockedPeriod]:
    """Liest #nocharge-Termine (auch ganztägige)."""
    return load_tagged_periods(calendar_id, creds, time_min, time_max, "nocharge")


def load_auto_periods(
    calendar_id: str,
    creds: Credentials,
    time_min: datetime,
    time_max: datetime,
) -> tuple[list[BlockedPeriod], list[BlockedPeriod]]:
    """Liest (#auto-, #noauto-)Termine: Zeiträume mit/ohne Auto-Planung."""
    return (
        load_tagged_periods(calendar_id, creds, time_min, time_max, "auto"),
        load_tagged_periods(calendar_id, creds, time_min, time_max, "noauto"),
    )


def load_tagged_periods(
    calendar_id: str,
    creds: Credentials,
    time_min: datetime,
    time_max: datetime,
    tag: str,
) -> list[BlockedPeriod]:
    """Liest Termine mit `#<tag>` (exaktes Hashtag-Wort, auch ganztägige).
    Laufende Termine zählen mit, die Google-API filtert `timeMin` gegen das Terminende.
    Wirft CalendarUnavailable, wenn der Kalender nicht lesbar ist."""
    events, _ = _search_events(calendar_id, creds, time_min, time_max, f"#{tag}")

    periods: list[BlockedPeriod] = []
    for event in events:
        summary = event.get("summary", "")
        if not any(h.lower() == tag for h in _HASHTAG_RE.findall(summary)):
            continue
        try:
            start = _event_time(event.get("start", {}))
            end = _event_time(event.get("end", {}))
        except (KeyError, ValueError, TypeError) as e:
            logging.warning(f"⏭️ Unparsbare Zeit in #{tag}-Termin {summary!r}: {e}")
            continue
        if end > start:
            periods.append(BlockedPeriod(start=start, end=end, summary=summary))
    return periods


def detect_conflicts(
    targets: list[ChargeTarget],
) -> list[tuple[ChargeTarget, ChargeTarget]]:
    """Findet Targets mit identischer Deadline (V1: ein Auto, daher jede Doppelbelegung).

    Echte Zeit-Range-Konflikte (Ladefenster überlappen) entstehen erst nach
    der Planung in Phase 5 — hier vergleichen wir nur die User-spezifizierten
    Deadlines auf 1-Auto-Doppelbuchung.
    """
    conflicts: list[tuple[ChargeTarget, ChargeTarget]] = []
    sorted_targets = sorted(targets, key=lambda t: t.deadline)
    for i, a in enumerate(sorted_targets):
        for b in sorted_targets[i + 1 :]:
            if a.deadline == b.deadline:
                conflicts.append((a, b))
    return conflicts
