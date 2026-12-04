"""Phase 6: synchronisiert berechnete Ladepläne mit dem Google Calendar.

Pro `#charge`-Ziel werden `#charging`-Sub-Events erstellt (eines pro
ChargeBlock) und die Description des `#charge`-Events selbst wird mit
einer Zusammenfassung des Plans aktualisiert. Hash-Diffing sorgt dafür,
dass unveränderte Pläne **null** Calendar-API-Calls erzeugen.

Mit Energiezähler (`HOMEASSISTANT.energy_entity_id`) bekommt jeder Termin nach
seinem Ende die gemessene Energie und die tatsächlichen Kosten in Titel und
Beschreibung (`finalize_charging_events`); vorher stehen dort die geschätzten.
"""
from __future__ import annotations

import logging
from dataclasses import replace
from datetime import datetime, timedelta

from google.oauth2.service_account import Credentials

from tibber_charge.gcal.events import (
    create_event,
    delete_event_by_id,
    list_events_matching,
    update_event,
    update_event_description,
)
from tibber_charge import metering
from tibber_charge.localtime import to_local
from tibber_charge.planning.types import AUTO_PLAN_TARGET_ID, ChargeBlock, ChargePlan
from tibber_charge.state import EnergyState, PlansCache


# Horizont für Orphan-Scan: muss mindestens so weit wie Tibber+Forecast reichen.
ORPHAN_SCAN_DAYS = 14

# Kalenderfarbe der #charging-Termine (9 = Heidelbeere), hebt sie von der Preis-Ampel ab.
CHARGING_COLOR_ID = "9"


def soc_after_blocks(plan: ChargePlan) -> list[int]:
    """Erwarteter SoC nach jedem Block, kumuliert in chronologischer Reihenfolge.

    `kwh_needed` enthält den Puffer, deshalb wird anteilig über die kWh
    gerechnet statt über die Akkukapazität. Der letzte Block eines
    machbaren Plans endet exakt auf `target_soc`.
    """
    delta = plan.target_soc - plan.current_soc
    if plan.kwh_needed <= 0 or delta <= 0:
        return [plan.target_soc for _ in plan.blocks]
    socs: list[int] = []
    cum_kwh = 0.0
    for b in plan.blocks:
        cum_kwh += b.expected_kwh
        share = min(cum_kwh / plan.kwh_needed, 1.0)
        socs.append(min(plan.target_soc, round(plan.current_soc + delta * share)))
    if plan.feasible and socs:
        socs[-1] = plan.target_soc
    return socs


def _is_estimate(source: str) -> bool:
    return source != "tibber"


def block_price_range(block: ChargeBlock) -> str:
    """Preisspanne des Blocks in ct wie bei #Tibber, Schätzungen mit "~"."""
    prices = block.slot_prices or ((block.start, block.price_eur_per_kwh, block.source),)
    values = [round(total * 100, 1) for _, total, _ in prices]
    lo, hi = min(values), max(values)
    text = f"{lo:.1f}ct" if lo == hi else f"{lo:.1f}-{hi:.1f}ct"
    return f"~{text}" if any(_is_estimate(src) for _, _, src in prices) else text


def build_charging_event_title(
    plan: ChargePlan, vehicle_name: str, soc: int | None = None, block: ChargeBlock | None = None,
) -> str:
    """`soc` = erwarteter SoC am Blockende; ohne Angabe der Ziel-SoC.
    Mit `block` stehen dessen Preisspanne und die geschätzten Kosten im Titel;
    nach dem Ladeblock ersetzt `build_charged_event_title` den Titel."""
    soc = plan.target_soc if soc is None else soc
    auto = ", Auto-Planung" if plan.target_event_id == AUTO_PLAN_TARGET_ID else ""
    price = (
        f": {block_price_range(block)}, ~{_euro(block.expected_cost_eur)}"
        if block is not None else ""
    )
    return f"🔋 Lade {vehicle_name} (⇒ {soc}%{auto}){price} #charging"


def build_charging_event_description(block: ChargeBlock, plan: ChargePlan, soc: int | None = None) -> str:
    start, end = to_local(block.start), to_local(block.end)
    date_str = start.strftime("%d.%m.%Y")
    start_str = start.strftime("%H:%M")
    end_str = end.strftime("%H:%M")
    forecast_note = ""
    if block.source != "tibber":
        forecast_note = f"\n⚠️ Preis ist Schätzung (Quelle: {block.source}, Konfidenz {block.confidence:.2f})"
    return (
        f"{date_str} {start_str}–{end_str}: "
        f"{block.expected_kwh:.1f} kWh auf {plan.target_soc if soc is None else soc}% "
        f"(geschätzt {_euro(block.expected_cost_eur)})"
        f"{forecast_note}"
        f"{_AUTO_PLAN_NOTE if plan.target_event_id == AUTO_PLAN_TARGET_ID else ''}"
        f"{_slot_lines(block)}"
    )


def _euro(value: float) -> str:
    return f"{value:.2f} €"


def _slot_lines(block: ChargeBlock) -> str:
    """Viertelstundenpreise wie in der #Tibber-Beschreibung, Schätzungen mit "~".
    Aufeinanderfolgende gleiche Preise (Stundenwerte der Prognose) in einer Zeile."""
    if not block.slot_prices:
        return ""
    runs: list[list] = []
    for ts, total, src in block.slot_prices:
        if runs and runs[-1][2] == total and runs[-1][3] == src:
            runs[-1][1] = ts
        else:
            runs.append([ts, ts, total, src])
    lines = []
    for first, last, total, src in runs:
        when = to_local(first).strftime("%H:%M")
        if last != first:
            when += f"–{to_local(last).strftime('%H:%M')}"
        lines.append(f"{when}: {'~' if _is_estimate(src) else ''}{total * 100:.1f}ct")
    return "\n\n" + "\n".join(lines)


def build_charged_event_title(vehicle_name: str, kwh: float, cost: float | None) -> str:
    """Titel nach dem Ladeblock: gemessene Energie und tatsächliche Kosten."""
    if kwh < 0.05:
        return f"🔋 {vehicle_name}: nicht geladen #charging"
    if cost is None:
        return f"🔋 {vehicle_name} geladen: {kwh:.1f} kWh #charging"
    return f"🔋 {vehicle_name} geladen: {kwh:.1f} kWh, {_euro(cost)} (Ø {cost / kwh * 100:.1f}ct) #charging"


def build_charged_event_description(
    entry: dict, slots: list[tuple[datetime, dict]], kwh: float, cost: float | None, unpriced: float,
) -> str:
    """Beschreibung nach dem Ladeblock: Ist-Werte, Schätzung vorab, je Viertelstunde."""
    start = to_local(datetime.fromisoformat(entry["start"]))
    end = to_local(datetime.fromisoformat(entry["end"]))
    lines = [f"{start.strftime('%d.%m.%Y %H:%M')}–{end.strftime('%H:%M')}"]
    if kwh < 0.05:
        lines.append("Tatsächlich: nicht geladen (Wallbox-Zähler unverändert).")
    elif cost is None:
        lines.append(f"Tatsächlich: {kwh:.2f} kWh, Kosten unbekannt (kein Tibber-Preis).")
    else:
        lines.append(f"Tatsächlich: {kwh:.2f} kWh für {_euro(cost)} (Ø {cost / kwh * 100:.1f} ct/kWh)")
        if unpriced >= 0.005:
            lines.append(f"⚠️ Ohne Tibber-Preis, nicht in den Kosten: {unpriced:.2f} kWh")
    if entry.get("planned_kwh") is not None:
        lines.append(
            f"Geschätzt vorab: {entry['planned_kwh']:.1f} kWh für ~{_euro(entry.get('planned_cost') or 0.0)}"
        )
    lines.append("Gemessen am Wallbox-Zähler, Tibber-Arbeitspreis je Viertelstunde, ohne Grundgebühr.")
    if slots:
        lines.append("")
        for ts, slot in slots:
            line = f"{to_local(ts).strftime('%H:%M')}: {slot['kwh']:.2f} kWh"
            if slot.get("unpriced_kwh", 0) < slot["kwh"] - 1e-9 and slot["kwh"] > 0:
                price = slot["cost"] / (slot["kwh"] - slot.get("unpriced_kwh", 0))
                line += f" × {price * 100:.1f}ct = {_euro(slot['cost'])}"
            lines.append(line)
    return "\n".join(lines)


_AUTO_PLAN_NOTE = (
    "\nℹ️ Auto-Planung: kein offenes #charge-Ladeziel im Preisfenster, "
    "es wird zu den günstigsten Preisen geladen."
)


def build_target_description(plan: ChargePlan, vehicle_name: str) -> str:
    """Beschreibung für das #charge-Event: alle Blöcke + Gesamtsumme + Warnungen."""
    km = f" (für {plan.target_km} km)" if plan.target_km else ""
    lines = [
        f"Ladeplan für {vehicle_name}: SoC {plan.current_soc}% → {plan.target_soc}%{km} "
        f"({plan.kwh_needed:.1f} kWh, {plan.net_kw:.1f} kW Wallbox-Netto)"
    ]
    if not plan.blocks:
        if not plan.feasible:
            lines.append("")
            lines.append("⚠️ Kein Ladeplan möglich — keine geeigneten Slots gefunden.")
    else:
        lines.append("")
        for b in plan.blocks:
            d = to_local(b.start).strftime("%d.%m.%Y")
            s = to_local(b.start).strftime("%H:%M")
            e = to_local(b.end).strftime("%H:%M")
            tag = "" if b.source == "tibber" else f" 🔮 {b.source}"
            lines.append(
                f"  {d} {s}–{e}: {b.expected_kwh:.1f} kWh "
                f"@ {b.price_eur_per_kwh*100:.1f}ct = {b.expected_cost_eur:.2f} €{tag}"
            )
        lines.append("")
        lines.append(f"Gesamt: {plan.total_cost_eur:.2f} €  ({plan.cycles} Block(s))")
        if not plan.feasible:
            lines.append("")
            lines.append("⚠️ Ziel-SoC wird mit den verfügbaren Slots NICHT erreicht.")

    if plan.warnings:
        lines.append("")
        lines.append("Hinweise:")
        for w in plan.warnings:
            lines.append(f"  • {w}")

    return "\n".join(lines)


def _children(entry: dict) -> list[dict]:
    """Termine eines Plans als `{id, start, end}` (ISO-Strings).

    Ältere States kennen nur `child_event_ids`; dann kommen die Zeiten aus dem
    Plan-Snapshot, sofern die Anzahl passt (sonst fehlte beim Anlegen ein
    Termin und die Zuordnung wäre geraten). Ohne Zeiten: start/end = None.
    """
    if "children" in entry:
        return list(entry["children"])
    ids = [cid for cid in entry.get("child_event_ids") or [] if cid]
    blocks = (entry.get("plan_snapshot") or {}).get("blocks") or []
    if len(blocks) == len(ids):
        return [{"id": cid, "start": b["start"], "end": b["end"]} for cid, b in zip(ids, blocks)]
    return [{"id": cid, "start": None, "end": None} for cid in ids]


def _continues_into(child: dict, block: ChargeBlock, now: datetime) -> bool:
    """Ob `block` nahtlos an den Termin anschließt: Termin hat begonnen und
    endet nicht vor Blockbeginn. Deckt auch den gerade abgelaufenen Termin ab
    (Ende 11:15, Lauf um 11:15:13, neuer Block ab 11:15), sonst entstünden
    zwei aneinandergrenzende Termine."""
    if not child.get("start") or not child.get("end"):
        return False
    return (
        datetime.fromisoformat(child["start"]) <= now
        and datetime.fromisoformat(child["end"]) >= block.start
    )


def _slot_floor(now: datetime, slot_minutes: int) -> datetime:
    return now.replace(minute=now.minute - now.minute % slot_minutes, second=0, microsecond=0)


def _retire_child(
    calendar_id: str, creds: Credentials, child: dict, now: datetime, slot_minutes: int = 15,
    ledger: dict | None = None,
) -> None:
    """Nimmt einen Termin aus dem Plan, ohne den Verlauf zu verlieren.

    Abgelaufene Termine bleiben stehen, ein laufender wird auf den Beginn des
    laufenden Slots gekürzt, künftige (und solche ohne bekannte Zeiten) werden
    gelöscht. Beginnt der Termin erst im laufenden Slot, wird er ebenfalls
    gelöscht: Der Planer hat diesen Slot verworfen (z.B. Auto nicht
    eingesteckt), geladen wurde darin also nichts. Danach ist der Termin nicht
    mehr im State; der Orphan-Scan sieht ihn nicht, weil er nur Termine mit
    Ende nach `now` listet.
    """
    ledger = {} if ledger is None else ledger
    if not child.get("start") or not child.get("end"):
        if delete_event_by_id(calendar_id, creds, child["id"]):
            metering.cut_event(ledger, child["id"], None)
        return
    start = datetime.fromisoformat(child["start"])
    end = datetime.fromisoformat(child["end"])
    if end <= now:
        return
    cut = _slot_floor(now, slot_minutes)
    if start < cut:
        if update_event(calendar_id, creds, child["id"], end_time=cut):
            metering.cut_event(ledger, child["id"], cut)
        return
    if delete_event_by_id(calendar_id, creds, child["id"]):
        metering.cut_event(ledger, child["id"], None)


def cleanup_untracked_charging_events(
    calendar_id: str,
    creds: Credentials,
    plans_cache: PlansCache,
    now: datetime,
    ledger: dict | None = None,
) -> int:
    """Löscht `#charging`-Events im Horizont, deren ID nicht im State getrackt ist.

    Schützt gegen Duplikate, wenn:
    - state.json verloren ging (manueller Reset oder Crash)
    - User hat Events manuell kopiert
    - Plan-Hash hat sich geändert UND alter delete fehlschlug

    Liefert die Anzahl gelöschter Events.
    """
    known_ids: set[str] = set()
    for entry in plans_cache.by_target.values():
        for cid in entry.get("child_event_ids") or []:
            if cid:
                known_ids.add(cid)

    end_time = now + timedelta(days=ORPHAN_SCAN_DAYS)
    candidates = list_events_matching(calendar_id, creds, now, end_time, "#charging")

    deleted = 0
    for evt in candidates:
        eid = evt.get("id")
        if not eid or eid in known_ids:
            continue
        if delete_event_by_id(calendar_id, creds, eid):
            deleted += 1
            if ledger is not None:
                metering.forget_event(ledger, eid)
    if deleted:
        logging.info(f"🧹 {deleted} untracked #charging-Event(s) aufgeräumt.")
    return deleted


def sync_charge_plans(
    calendar_id: str,
    creds: Credentials,
    plans_cache: PlansCache,
    plans: list[ChargePlan],
    vehicle_name: str,
    now: datetime,
    targets_by_id: dict | None = None,
    slot_minutes: int = 15,
    ledger: dict | None = None,
) -> dict[str, dict]:
    """Synchronisiert berechnete Pläne mit dem Calendar. Liefert das neue
    `by_target`-Dict für den State (mit aktuellen child_event_ids).

    `#charging`-Termine landen immer in `calendar_id`. Die Plan-Beschreibung
    kommt in den Kalender, aus dem das Ladeziel stammt (`targets_by_id`),
    und nur, wenn dort Schreibzugriff besteht. Ohne `targets_by_id` wird
    `calendar_id` angenommen (alte Aufrufer, Tests).

    Hash-Diffing: bei unverändertem Hash werden keine Calendar-API-Calls
    abgesetzt — abgesehen vom einmaligen Orphan-Scan vor der Iteration.

    `ledger` (state.energy.events, nur mit Energiezähler): geplante Energie und
    Kosten je Termin, für den Vergleich nach dem Ladeblock.
    """
    # Erst Orphans aufräumen — wenn state.json verloren ging, gibt es sonst Duplikate.
    cleanup_untracked_charging_events(calendar_id, creds, plans_cache, now, ledger)
    ledger = {} if ledger is None else ledger

    new_state: dict[str, dict] = {}
    seen_targets = {plan.target_event_id for plan in plans}

    for plan in plans:
        target_id = plan.target_event_id
        existing = plans_cache.by_target.get(target_id, {})
        old_hash = existing.get("plan_hash")

        if old_hash == plan.plan_hash:
            logging.info(
                f"📋 Plan für Target {target_id[:12]}... unverändert "
                f"(hash={plan.plan_hash[:8]}); skip Calendar-Sync."
            )
            new_state[target_id] = existing
            continue

        logging.info(
            f"📋 Plan-Hash für Target {target_id[:12]}... geändert "
            f"({(old_hash or 'neu')[:8]} → {plan.plan_hash[:8]}); synchronisiere."
        )
        # Läuft gerade ein Termin (oder ist eben erst abgelaufen) und der neue Plan
        # lädt nahtlos weiter, wird dieser Termin verlängert/gekürzt statt gelöscht
        # und neu angelegt. So bleibt sichtbar, seit wann tatsächlich geladen wird.
        old_children = _children(existing)
        first = plan.blocks[0] if plan.blocks else None
        running = None
        if first is not None and first.start <= now < first.end:
            running = next((c for c in old_children if _continues_into(c, first, now)), None)
        for child in old_children:
            if child is not running:
                _retire_child(calendar_id, creds, child, now, slot_minutes, ledger)

        # Neue #charging-Events erstellen
        new_children: list[dict] = []
        for block, soc in zip(plan.blocks, soc_after_blocks(plan)):
            if running is not None and block is first:
                block = replace(block, start=datetime.fromisoformat(running["start"]))
                title = build_charging_event_title(plan, vehicle_name, soc, block)
                description = build_charging_event_description(block, plan, soc)
                if update_event(
                    calendar_id, creds, running["id"],
                    end_time=block.end, summary=title, description=description,
                ):
                    metering.extend_event(
                        ledger, running["id"], calendar_id, block.start, block.end,
                        block.expected_kwh, block.expected_cost_eur, now,
                    )
                    new_children.append(
                        {"id": running["id"], "start": running["start"], "end": block.end.isoformat()}
                    )
                    continue
                # Patch fehlgeschlagen: neu anlegen. Den alten Termin räumt der
                # Orphan-Scan im nächsten Lauf weg, er ist nicht mehr getrackt.
            title = build_charging_event_title(plan, vehicle_name, soc, block)
            description = build_charging_event_description(block, plan, soc)
            event_id = create_event(
                start_time=block.start,
                end_time=block.end,
                summary=title,
                calendar_id=calendar_id,
                creds=creds,
                description=description,
                reminders_minutes=None,
                color_id=CHARGING_COLOR_ID,
            )
            if event_id:
                metering.note_event(
                    ledger, event_id, calendar_id, block.start, block.end,
                    block.expected_kwh, block.expected_cost_eur,
                )
                new_children.append(
                    {"id": event_id, "start": block.start.isoformat(), "end": block.end.isoformat()}
                )

        # Description des #charge-Targets patchen
        target_description = build_target_description(plan, vehicle_name)
        target = (targets_by_id or {}).get(target_id)
        if target_id == AUTO_PLAN_TARGET_ID:
            pass  # kein #charge-Termin, dessen Beschreibung man patchen könnte
        elif target is None:
            update_event_description(calendar_id, creds, target_id, target_description)
        elif target.writable:
            update_event_description(target.calendar_id or calendar_id, creds, target_id, target_description)
        else:
            logging.info(
                f"ℹ️ Ladeziel {target_id[:12]}... liegt in einem nur lesbaren Kalender; "
                "Plan wird nicht in die Terminbeschreibung geschrieben."
            )

        new_state[target_id] = {
            "plan_hash": plan.plan_hash,
            "child_event_ids": [c["id"] for c in new_children],
            "children": new_children,
            "plan_snapshot": plan.to_dict(),
        }

    # Orphan-Cleanup: Targets, die im State sind aber nicht mehr in den aktuellen Plänen
    # (z.B. weil das #charge-Event vom User gelöscht wurde).
    for orphan_id, orphan_state in plans_cache.by_target.items():
        if orphan_id in seen_targets:
            continue
        old_children = _children(orphan_state)
        if old_children:
            logging.info(
                f"🗑️ Orphan-Target {orphan_id[:12]}... weg — räume "
                f"{len(old_children)} hängende #charging-Events auf."
            )
            for child in old_children:
                _retire_child(calendar_id, creds, child, now, slot_minutes, ledger)

    return new_state


def discard_charging_events_for_targets(
    calendar_id: str,
    creds: Credentials,
    plans_cache: PlansCache,
    now: datetime,
    slot_minutes: int = 15,
    ledger: dict | None = None,
) -> dict[str, dict]:
    """Nimmt alle bekannten #charging-Children aus dem Plan (abgelaufene bleiben,
    laufende werden gekürzt, künftige gelöscht). Genutzt wenn keine Pläne mehr
    existieren (z.B. weil SoC fehlt und Planung übersprungen wurde, oder alle
    Targets weg sind).

    Liefert ein leeres dict — Caller setzt damit den State zurück.
    """
    for target_state in plans_cache.by_target.values():
        for child in _children(target_state):
            _retire_child(calendar_id, creds, child, now, slot_minutes, ledger)
    return {}


def finalize_charging_events(
    creds: Credentials, energy: EnergyState, vehicle_name: str, now: datetime,
) -> int:
    """Schreibt nach Ende eines #charging-Termins die gemessene Energie und die
    tatsächlichen Kosten in Titel und Beschreibung. Liefert die Anzahl.

    Abgeschlossen wird erst, wenn der Zähler bis zum Terminende ausgewertet ist.
    Verlängert ein späterer Plan den Termin (`extend_event`), wird er danach
    erneut abgeschlossen. Fehlgeschlagene Patches wiederholt der nächste Lauf,
    bis der Termin aus `state.energy.events` fällt (KEEP_EVENTS).
    """
    ledger = energy.events
    metering.prune_events(ledger, now)
    covered = metering.covered_until(energy)
    if covered is None:
        return 0
    done = 0
    for event_id, entry in ledger.items():
        end = datetime.fromisoformat(entry["end"])
        if end > covered or entry.get("finalized_end") == entry["end"]:
            continue
        start = datetime.fromisoformat(entry["start"])
        slots = metering.measured(energy, start, end)
        kwh = sum(s["kwh"] for _, s in slots)
        unpriced = sum(s.get("unpriced_kwh", 0.0) for _, s in slots)
        priced = kwh - unpriced
        cost = sum(s["cost"] for _, s in slots) if priced >= 0.005 or kwh < 0.05 else None
        if update_event(
            entry["calendar_id"], creds, event_id, end_time=None,
            summary=build_charged_event_title(vehicle_name, kwh, cost),
            description=build_charged_event_description(entry, slots, kwh, cost, unpriced),
        ):
            entry["finalized_end"] = entry["end"]
            done += 1
            logging.info(
                f"🧾 Ladeblock {to_local(start).strftime('%d.%m. %H:%M')}–{to_local(end).strftime('%H:%M')}: "
                f"{kwh:.2f} kWh" + (f", {_euro(cost)}" if cost is not None else "")
                + (f" (geschätzt {entry['planned_kwh']:.1f} kWh, ~{_euro(entry.get('planned_cost') or 0.0)})"
                   if entry.get("planned_kwh") is not None else "")
            )
    return done
