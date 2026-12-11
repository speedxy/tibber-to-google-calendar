from __future__ import annotations

import hashlib
import logging
import math
import os
from dataclasses import replace
from datetime import datetime, timedelta

from dateutil import parser

from tibber_charge.config import load_config
from tibber_charge.gcal.auth import authenticate
from tibber_charge.gcal.charge_targets import (
    ChargeTarget,
    detect_conflicts,
    load_auto_periods,
    load_blocked_periods,
    load_charge_targets,
)
from tibber_charge.gcal.charging_sync import (
    discard_charging_events_for_targets,
    finalize_charging_events,
    sync_charge_plans,
)
from tibber_charge.gcal.events import CalendarUnavailable
from tibber_charge.gcal.price_events_sync import sync_forecast_events, sync_tibber_events
from tibber_charge.hardware.homeassistant import HomeAssistantClient
from tibber_charge.metering import parse_meter, record_reading
from tibber_charge.planning.linear import LinearStrategy
from tibber_charge.localtime import now_local, set_timezone, to_local
from tibber_charge.planning.types import AUTO_PLAN_TARGET_ID, ChargePlan
from tibber_charge.prices.forecast.cache import fetch_forecast_with_cache
from tibber_charge.prices.forecast.calibration import match_observations, record_predictions
from tibber_charge.prices.forecast.epex_predictor import EpexPredictorForecastProvider
from tibber_charge.prices.mapping import (
    PriceMapping,
    apply_mapping,
    fit_mapping,
    log_mapping,
    resolve_mapping,
)
from tibber_charge.prices.estimate import REPLAY_DAYS, estimate_prices
from tibber_charge.prices.merger import unified_prices
from tibber_charge.prices.slots import durations, tibber_slot_prices
from tibber_charge.prices.types import UnifiedPrice
from tibber_charge.routing import distance_km, prune_cache
from tibber_charge.vehicle.base import VehicleStatus
from tibber_charge.vehicle.cache import fetch_status_with_cache
from tibber_charge.prices.archive import needs_history, update_archive
from tibber_charge.dashboard.snapshot import build_snapshot, write_snapshot
from tibber_charge.state import CalendarEventsCache, load_state, save_state, state_lock
from tibber_charge.tibber.cache import fetch_with_cache
from tibber_charge.tibber.history import cheap_threshold, recent_prices


# Standard-Level für Cron-Läufe (keine Mails). Kann per CLI überschrieben werden.
DEFAULT_LOG_LEVEL = logging.WARNING


def _configure_logging(level: int | str | None = None) -> None:
    logging.basicConfig(
        level=level if level is not None else DEFAULT_LOG_LEVEL,
        format="%(asctime)s - %(levelname)s - %(message)s",
    )
    logging.getLogger("googleapiclient.discovery_cache").setLevel(logging.ERROR)


def run(base_dir: str, log_level: int | str | None = None) -> None:
    """Hauptlauf: Tibber-Preise abrufen (mit Cache) und als #Tibber-Events im Kalender ablegen."""
    _configure_logging(log_level)
    config = load_config(base_dir)
    set_timezone(config.timezone)

    try:
        with state_lock(base_dir):
            _run_locked(base_dir, config)
    except BlockingIOError:
        logging.warning("⚠️ Anderer Lauf hält den Lock — Skript beendet ohne Aktion.")


def _plan_charge_targets(
    config,
    creds,
    state,
    vehicle_status: VehicleStatus | None,
    merged_prices: list[UnifiedPrice],
    now: datetime,
    context: dict | None = None,
) -> tuple[list[ChargePlan], dict]:
    """Liest #charge-Targets aus allen konfigurierten Kalendern, berechnet Pläne, loggt.

    Liefert (Pläne, Ladeziele nach Event-ID). Die Ladeziele braucht der
    Calendar-Sync, um den Plan in den richtigen Quell-Kalender zu schreiben.
    `context` (optional) bekommt für das Dashboard die Preise inkl. Schätzung,
    das Fensterende und die Sperr-/Auto-Zeiträume.
    """
    if context is None:
        context = {}
    targets: list = []
    blocked: list[tuple[datetime, datetime]] = []
    auto_periods: list[tuple[datetime, datetime]] = []    # #auto
    noauto_periods: list[tuple[datetime, datetime]] = []  # #noauto
    seen_ids: set[str] = set()
    lookahead = timedelta(days=config.charging.target_lookahead_days)
    for calendar_id in config.charging.targets_or(config.google_calendar_id):
        for t in load_charge_targets(
            calendar_id, creds, time_min=now, time_max=now + lookahead,
        ):
            # Derselbe Termin kann über Einladungen in mehreren Kalendern stehen.
            if t.source_event_id not in seen_ids:
                seen_ids.add(t.source_event_id)
                targets.append(t)
        # Sperrzonen: Doppelte (gleicher Termin in zwei Kalendern) schaden nicht.
        for b in load_blocked_periods(
            calendar_id, creds, time_min=now, time_max=now + lookahead,
        ):
            blocked.append((b.start, b.end))
            logging.info(
                f"🚫 Sperrzone {to_local(b.start).strftime('%d.%m. %H:%M')}–"
                f"{to_local(b.end).strftime('%d.%m. %H:%M')}: {b.summary!r}"
            )
        on, off = load_auto_periods(
            calendar_id, creds, time_min=now, time_max=now + lookahead,
        )
        for periods, sink, label in ((on, auto_periods, "#auto"), (off, noauto_periods, "#noauto")):
            for b in periods:
                sink.append((b.start, b.end))
                logging.info(
                    f"🤖 {label} {to_local(b.start).strftime('%d.%m. %H:%M')}–"
                    f"{to_local(b.end).strftime('%d.%m. %H:%M')}: {b.summary!r}"
                )
    targets = _resolve_location_targets(targets, config, state, now)
    targets = _resolve_km_targets(targets, vehicle_status, config)
    targets.sort(key=lambda t: t.deadline)
    targets_by_id = {t.source_event_id: t for t in targets}
    if not targets:
        logging.info(f"ℹ️ Keine #charge-Ladeziele in den nächsten {lookahead.days} Tagen.")
    else:
        logging.info(f"🔋 {len(targets)} Ladeziel(e) gefunden:")
    for t in targets:
        car = f" [{t.car_id}]" if t.car_id else ""
        deadline_str = to_local(t.deadline).strftime("%d.%m.%Y %H:%M")
        warn_str = f" ⚠️ {list(t.parse_warnings)}" if t.parse_warnings else ""
        km = f" ({t.target_km} km)" if t.target_km else ""
        logging.info(f"  → {t.target_soc}%{km}{car} bis {deadline_str}{warn_str}")

    for a, b in detect_conflicts(targets):
        logging.warning(
            f"⚠️ Konflikt: zwei Ladeziele mit gleicher Deadline {a.deadline.isoformat()} — "
            f"{a.source_event_summary!r} vs {b.source_event_summary!r}"
        )

    # Auto-Planung: kein offenes Ladeziel innerhalb des Preisfensters (keins
    # da oder alle schon erreicht) → im ganzen Fenster zu den günstigsten
    # Preisen auf auto_plan_target_soc laden. Erreichte Ziele im Fenster werden
    # weiter (leer) geplant, Ziele hinter dem Fenster deckt der Auto-Plan ab.
    window_end = _price_window_end(merged_prices)
    soc = vehicle_status.soc if vehicle_status is not None else None
    merged_prices, window_end = _extend_with_estimates(
        config, state, targets, merged_prices, window_end, soc, now,
    )
    # #noauto/#auto-Termine: Zeiträume, in denen die Auto-Planung nicht auffüllen
    # darf. Ohne auto_plan_enabled ist alles außerhalb von #auto-Terminen gesperrt.
    auto_enabled = config.charging.auto_plan_enabled
    auto_blocked = list(noauto_periods)
    context.update(
        prices=merged_prices, window_end=window_end,
        blocked=blocked, auto=auto_periods, noauto=noauto_periods,
    )
    if noauto_periods and window_end is not None:
        # Außergewöhnlich günstige Stunden (Quantil der letzten 30 Tage) bleiben frei.
        threshold = cheap_threshold(
            state, config.tibber_api_key, now, config.charging.noauto_cheap_percentile,
        )
        if threshold is not None:
            logging.info(
                f"🤖 #noauto: geladen wird nur unter {threshold * 100:.1f} ct "
                f"(günstigste {config.charging.noauto_cheap_percentile:g} % der letzten 30 Tage)."
            )
            auto_blocked = _expensive_parts(noauto_periods, merged_prices, threshold)
            context["noauto_threshold"] = threshold
    if not auto_enabled and window_end is not None:
        auto_enabled = any(s < window_end and e > now for s, e in auto_periods)
        auto_blocked += _gaps(auto_periods, now - timedelta(days=1), window_end)
    in_window = [t for t in targets if window_end is not None and t.deadline <= window_end]
    # Hysterese: Neu gestartet wird erst ab auto_plan_min_gap unter dem Ziel,
    # ein laufender Auto-Plan (letzter Lauf hatte noch kWh offen) lädt bis zum Ziel.
    prev_auto = state.plans.by_target.get(AUTO_PLAN_TARGET_ID) or {}
    auto_active = ((prev_auto.get("plan_snapshot") or {}).get("kwh_needed") or 0) > 0
    auto_soc = config.charging.auto_plan_target_soc
    if soc is None:
        auto_full = False
    elif auto_active:
        auto_full = soc >= auto_soc
    else:
        auto_full = soc > auto_soc - config.charging.auto_plan_min_gap
    open_in_window = [t for t in in_window if soc is None or t.target_soc > soc]
    # Mindestziel-Modus: offene Ziele unter dem Auto-Ziel setzen die Auto-Planung
    # nicht aus, sondern werden unterwegs garantiert.
    minimum_targets = []
    if (
        config.charging.targets_as_minimum
        and soc is not None
        and open_in_window
        and all(t.target_soc <= auto_soc for t in open_in_window)
        and not auto_full
    ):
        minimum_targets = open_in_window
        open_in_window = []
    if (
        auto_enabled
        and window_end is not None
        and not open_in_window
        and auto_full
    ):
        logging.info(
            f"🤖 Auto-Planung: SoC {soc}% liegt weniger als "
            f"{config.charging.auto_plan_min_gap} Punkte unter {auto_soc}% — kein Nachladen."
        )
    elif (
        auto_enabled
        and window_end is not None
        and not open_in_window
    ):
        auto_target = ChargeTarget(
            deadline=window_end,
            target_soc=config.charging.auto_plan_target_soc,
            car_id=None,
            source_event_id=AUTO_PLAN_TARGET_ID,
            source_event_summary="Auto-Planung",
            calendar_id=config.google_calendar_id,
            writable=False,
        )
        logging.info(
            f"🤖 Auto-Planung: {auto_target.target_soc}% bis "
            f"{to_local(window_end).strftime('%d.%m.%Y %H:%M')} (Ende Preisfenster)."
        )
        for t in minimum_targets:
            logging.info(
                f"  ↳ Mindestziel {t.target_soc}% bis {to_local(t.deadline).strftime('%d.%m.%Y %H:%M')}"
            )
        targets = in_window + [auto_target]
        targets_by_id[AUTO_PLAN_TARGET_ID] = auto_target
    else:
        minimum_targets = []

    if not targets:
        return [], targets_by_id

    # Wenn wir keinen aktuellen SoC haben, können wir nicht planen.
    if vehicle_status is None or vehicle_status.soc is None:
        logging.warning("⚠️ Kein bekannter SoC — überspringe Ladeplanung.")
        return [], targets_by_id

    strategy = LinearStrategy(
        buffer_factor=config.charging.buffer_factor,
        slot_minutes=config.charging.slot_minutes,
        max_cycles_warning=config.charging.max_cycles_warning,
    )

    # Nur dem Wallbox-Sensor glauben: Tibber meldet den Stecker teils Stunden zu spät,
    # dann würde der Planer gerade eingesteckte Ladung immer weiter verschieben.
    unplugged = vehicle_status.connection_from_wallbox and not vehicle_status.is_connected
    if unplugged:
        logging.info("🔌 Auto laut Wallbox nicht eingesteckt — geplant wird ab dem nächsten Slot.")

    minimum_ids = {t.source_event_id for t in minimum_targets}
    plans: list[ChargePlan] = []
    for t in targets:
        if t.source_event_id in minimum_ids:
            continue  # steckt im Auto-Plan, Beschreibung folgt unten
        plan = strategy.plan(
            target=t,
            current_soc=vehicle_status.soc,
            capacity_kwh=config.vehicle.battery_capacity_kwh,
            net_kw=config.wallbox.net_kw,
            prices=merged_prices,
            now=now,
            blocked=blocked,
            skip_current_slot=unplugged,
            minimums=(
                [(m.deadline, m.target_soc) for m in minimum_targets]
                if t.source_event_id == AUTO_PLAN_TARGET_ID else ()
            ),
            fill_blocked=auto_blocked if t.source_event_id == AUTO_PLAN_TARGET_ID else (),
        )
        plans.append(plan)
        _log_plan(t, plan)
        if t.source_event_id == AUTO_PLAN_TARGET_ID:
            for m in minimum_targets:
                plans.append(_minimum_plan(m, plan, config.charging.buffer_factor))

    return plans, targets_by_id


def _extend_with_estimates(
    config, state, targets: list, prices: list[UnifiedPrice],
    window_end: datetime | None, soc: int | None, now: datetime,
) -> tuple[list[UnifiedPrice], datetime | None]:
    """Offene Ladeziele hinter dem Preisfenster: Schätzpreise aus dem Verlauf anhängen.

    Damit plant der Planer bis zur Deadline und lädt jetzt nur, wenn die Stunde
    günstiger ist als das, was bis dahin zu erwarten ist (siehe prices/estimate.py).
    """
    if window_end is None or soc is None:
        return prices, window_end
    far = [t for t in targets if t.deadline > window_end and t.target_soc > soc]
    if not far:
        return prices, window_end
    end = max(t.deadline for t in far)
    estimates = estimate_prices(recent_prices(state, config.tibber_api_key, now), window_end, end)
    if not estimates:
        logging.info("ℹ️ Ladeziel hinter dem Preisfenster, aber kein Preisverlauf für eine Schätzung.")
        return prices, window_end
    cheapest = min(p.raw_total for p in estimates)
    logging.info(
        f"📈 Preise {to_local(window_end).strftime('%d.%m. %H:%M')}–"
        f"{to_local(end).strftime('%d.%m. %H:%M')} geschätzt aus den letzten {REPLAY_DAYS} Tagen "
        f"(günstigster Preis {cheapest * 100:.1f} ct + Aufschlag)."
    )
    return prices + estimates, max(end, _price_window_end(prices + estimates))


def _expensive_parts(
    periods: list[tuple[datetime, datetime]],
    prices: list[UnifiedPrice],
    threshold: float,
) -> list[tuple[datetime, datetime]]:
    """Teile der Zeiträume, deren Preis über `threshold` liegt oder unbekannt ist."""
    starts = [parser.isoparse(p.startsAt) for p in prices]
    cheap = [
        (s, s + d)
        for s, d, p in zip(starts, durations(starts), prices)
        if p.total <= threshold
    ]
    result = []
    for start, end in periods:
        inner = [(max(s, start), min(e, end)) for s, e in cheap if s < end and e > start]
        result += _gaps(inner, start, end)
    return result


def _gaps(
    periods: list[tuple[datetime, datetime]], start: datetime, end: datetime,
) -> list[tuple[datetime, datetime]]:
    """Lücken zwischen den Zeiträumen innerhalb [start, end)."""
    gaps = []
    cursor = start
    for s, e in sorted(periods):
        if s > cursor:
            gaps.append((cursor, min(s, end)))
        cursor = max(cursor, e)
        if cursor >= end:
            break
    if cursor < end:
        gaps.append((cursor, end))
    return [(s, e) for s, e in gaps if e > s]


def _minimum_plan(target: ChargeTarget, auto_plan: ChargePlan, buffer_factor: float) -> ChargePlan:
    """Plan ohne eigene Blöcke für ein Mindestziel, das der Auto-Plan abdeckt.

    Dient nur der Terminbeschreibung des #charge-Ziels: Die #charging-Termine
    gehören zum Auto-Plan, eigene Blöcke ergäben doppelte Termine.
    """
    kwh_needed = (
        max(0, target.target_soc - auto_plan.current_soc) / 100.0
        * auto_plan.capacity_kwh * buffer_factor
    )
    # kWh bis zur Deadline; ein Block über die Deadline zählt anteilig.
    kwh_by_deadline = 0.0
    for b in auto_plan.blocks:
        if b.start >= target.deadline:
            continue
        share = min(1.0, (target.deadline - b.start) / (b.end - b.start))
        kwh_by_deadline += b.expected_kwh * share
    feasible = kwh_by_deadline >= kwh_needed - 1e-6
    note = (
        f"Mindestziel: Die Auto-Planung lädt auf {auto_plan.target_soc}% und erreicht "
        f"{target.target_soc}% bis zu diesem Termin (siehe #charging-Termine)."
        if feasible else
        f"Mindestziel: Die Auto-Planung erreicht {target.target_soc}% bis zu diesem "
        "Termin voraussichtlich NICHT."
    )
    return ChargePlan(
        target_event_id=target.source_event_id,
        target_soc=target.target_soc,
        deadline=target.deadline,
        current_soc=auto_plan.current_soc,
        capacity_kwh=auto_plan.capacity_kwh,
        net_kw=auto_plan.net_kw,
        kwh_needed=kwh_needed,
        blocks=(),
        feasible=feasible,
        plan_hash=hashlib.md5(
            f"{target.source_event_id}|minimum|{auto_plan.current_soc}|{feasible}|"
            f"{auto_plan.target_soc}".encode()
        ).hexdigest(),
        warnings=(note,),
        target_km=target.target_km,
    )


# Unter so viel SoC ist range/SoC zu ungenau (Rundung auf ganze Prozent).
_MIN_SOC_FOR_RANGE = 10


def _km_per_percent(vehicle_status: VehicleStatus | None, config) -> float | None:
    """km pro Prozentpunkt: live aus der Restreichweite, sonst VEHICLE.range_km_at_100."""
    if (
        vehicle_status is not None
        and vehicle_status.range_km
        and vehicle_status.soc is not None
        and vehicle_status.soc >= _MIN_SOC_FOR_RANGE
    ):
        return vehicle_status.range_km / vehicle_status.soc
    if config.vehicle.range_km_at_100:
        return config.vehicle.range_km_at_100 / 100
    return None


def _resolve_location_targets(targets: list, config, state, now: datetime) -> list:
    """Ziele mit Ort statt % oder km: Entfernung holen und als km-Ziel weitergeben.
    Ohne Entfernung (Ort unbekannt, Dienst down, Routing aus) fällt das Ziel weg."""
    resolved = []
    for t in targets:
        if t.location is None or t.target_km is not None:
            resolved.append(t)
            continue
        if not config.routing.enabled:
            logging.warning(f"⏭️ #charge ohne % oder km übersprungen (ROUTING aus): {t.source_event_summary!r}")
            continue
        km = distance_km(t.location, config, state.routing, now)
        if km is None:
            logging.warning(f"⏭️ #charge ohne Entfernung übersprungen: {t.source_event_summary!r}")
            continue
        total = math.ceil(km * (2 if config.routing.round_trip else 1))
        logging.info(
            f"🗺️ {t.location!r}: {km:.0f} km"
            f"{' × 2 (hin und zurück)' if config.routing.round_trip else ''} = {total} km"
        )
        resolved.append(replace(t, target_km=total))
    prune_cache(state.routing, now)
    return resolved


def _resolve_km_targets(targets: list, vehicle_status: VehicleStatus | None, config) -> list:
    """Rechnet km-Ziele in SoC um: Strecke / (km pro %) + Reserve, max. 100 %.
    Ohne Umrechnungsgrundlage fällt das Ziel weg (lieber nicht planen als raten)."""
    if all(t.target_km is None for t in targets):
        return targets
    km_per_pct = _km_per_percent(vehicle_status, config)
    reserve = config.charging.km_reserve_soc
    resolved = []
    for t in targets:
        if t.target_km is None:
            resolved.append(t)
            continue
        if km_per_pct is None:
            logging.warning(
                f"⏭️ km-Ziel {t.source_event_summary!r} übersprungen: keine Reichweite vom "
                "Auto und kein VEHICLE.range_km_at_100 gesetzt."
            )
            continue
        soc = math.ceil(t.target_km / km_per_pct) + reserve
        warnings = t.parse_warnings
        if soc > 100:
            warnings += (f"km_ziel_über_100: {soc}%, lade auf 100%",)
            soc = 100
        logging.info(
            f"🛣️ {t.target_km} km ≙ {soc}% ({km_per_pct * 100:.0f} km bei 100 %, "
            f"+{reserve} Punkte Reserve)"
        )
        resolved.append(replace(t, target_soc=soc, parse_warnings=warnings))
    return resolved


def _price_window_end(prices: list[UnifiedPrice]) -> datetime | None:
    """Ende des beobachteten Preisfensters: Start des letzten Preises + Rasterabstand."""
    if not prices:
        return None
    starts = sorted(parser.isoparse(p.startsAt) for p in prices)
    return starts[-1] + durations(starts)[-1]


def _log_plan(target, plan: ChargePlan) -> None:
    """Mehrzeiliges INFO-Log mit dem Plan."""
    target_label = f"{target.target_soc}%"
    if target.car_id:
        target_label += f" [{target.car_id}]"
    feasibility = "✅ machbar" if plan.feasible else "⚠️ NICHT machbar"
    logging.info(
        f"📋 Plan für {target_label} bis {to_local(plan.deadline).strftime('%d.%m. %H:%M')}: "
        f"SoC {plan.current_soc}→{plan.target_soc}% ({plan.kwh_needed:.1f} kWh), "
        f"{plan.cycles} Block(s), {plan.total_cost_eur:.2f}€ erwartet — {feasibility}"
    )
    for b in plan.blocks:
        forecast_flag = "" if b.source == "tibber" else f" 🔮 {b.source}"
        logging.info(
            f"  ⚡ {to_local(b.start).strftime('%d.%m. %H:%M')} - {to_local(b.end).strftime('%H:%M')}: "
            f"{b.expected_kwh:.1f} kWh @ {b.price_eur_per_kwh*100:.1f}ct/kWh "
            f"= {b.expected_cost_eur:.2f}€{forecast_flag}"
        )
    # Hinweise zu machbaren Plänen (Ziel schon erreicht, Prognose-Anteil, viele
    # Blöcke) nur als INFO: sonst schreibt jeder 15-min-Cron-Lauf sie ins Log.
    # WARNING nur, wenn das Ziel nicht erreichbar ist.
    # Die Auto-Planung lädt nur „so voll wie möglich“; bleibt sie wegen Sperrzonen
    # oder #noauto unter dem Ziel, ist das kein Fehler.
    is_auto = getattr(target, "source_event_id", None) == AUTO_PLAN_TARGET_ID
    if not plan.feasible and is_auto:
        logging.info("ℹ️ Auto-Planung erreicht ihr Ziel im Preisfenster nicht (Sperrzonen/#noauto).")
    elif not plan.feasible:
        logging.warning(
            f"⚠️ Ladeziel {target_label} bis {to_local(plan.deadline).strftime('%d.%m. %H:%M')} "
            f"ist mit den verfügbaren Slots NICHT erreichbar."
        )
    log = logging.warning if not plan.feasible and not is_auto else logging.info
    for w in plan.warnings:
        log(f"  {w}")


def _run_locked(base_dir: str, config) -> None:
    state = load_state(base_dir)
    now = now_local()

    tibber_prices = fetch_with_cache(state, config.tibber_api_key, now)
    forecast_prices, forecast_was_fresh = fetch_forecast_with_cache(state, config, now)
    forecast_prices = _map_forecast_to_tibber(state, tibber_prices, forecast_prices, now)
    vehicle_status = _apply_full_soc_threshold(
        config, _apply_plug_sensor(config, fetch_status_with_cache(state, config, now, base_dir))
    )

    # Kalibrierung: jeden Lauf alte Forecasts mit realem Tibber pairen;
    # nur bei fresh-fetch neue Prognose-Samples anlegen. Erfasst werden die
    # umgerechneten Endpreise, damit actual vs. forecast vergleichbar ist.
    match_observations(state, now)
    if forecast_was_fresh:
        record_predictions(state, forecast_prices, now)

    # Vehicle-Status loggen — Planung kommt in Phase 5.
    if vehicle_status is not None:
        logging.info(
            f"🚗 {vehicle_status.vehicle_name}: SoC={vehicle_status.soc}%, "
            f"connected={vehicle_status.is_connected}, charging={vehicle_status.is_charging} "
            f"(source={vehicle_status.source})"
        )
    else:
        logging.info("🚗 Kein Fahrzeug-Status verfügbar.")

    _archive_prices(base_dir, config, state, tibber_prices, now)

    # State-Stand immer sichern (Backoff, Timestamps, Cache)
    save_state(base_dir, state)

    # Vereinigter Preisvektor (Tibber + Forecast).
    merged = unified_prices(tibber_prices, forecast_prices, now)
    tibber_only_dicts = [p.to_dict() for p in merged if p.source == "tibber"]
    forecast_only = [p for p in merged if p.source != "tibber"]

    # Neu geplant wird nur mit Preisen und lesbarem Kalender. Sonst gilt der
    # zuletzt gespeicherte Plan weiter: Wallbox-Schaltung und Heartbeat dürfen
    # nicht an der Erreichbarkeit von Tibber oder Google hängen.
    creds = None
    plans: list[ChargePlan] | None = None
    targets_by_id: dict = {}
    plan_context: dict = {}
    calendar_error: str | None = None
    if not tibber_only_dicts and not forecast_only:
        logging.warning("⚠️ Keine Preise verfügbar — Kalender-Sync übersprungen.")
    else:
        creds = authenticate(os.path.join(base_dir, "service_account.json"))
        if creds is None:
            logging.error("❌ Google Calendar Authentifizierung fehlgeschlagen — Kalender-Sync übersprungen.")
            calendar_error = "Anmeldung bei Google fehlgeschlagen"
    if creds is not None:
        _reset_caches_on_calendar_change(state, config.google_calendar_id, config.prices_calendar_id)
        try:
            plans, targets_by_id = _plan_charge_targets(
                config, creds, state, vehicle_status, merged, now, plan_context,
            )
        except CalendarUnavailable as error:
            calendar_error = str(error)
            logging.warning(
                f"⚠️ Kalender nicht lesbar ({error}) — keine Neuplanung, "
                "der zuletzt gespeicherte Ladeplan gilt weiter."
            )
    replanned = plans is not None
    if replanned or calendar_error is not None:
        _track_calendar_health(config, state, calendar_error, now)
    if plans is None:
        plans = _stored_plans(state)

    # Zähler vor dem Schalten lesen: Die Energie seit dem letzten Lauf gehört
    # zum bisherigen Schaltzustand.
    metering_on = _measure_energy(config, state, tibber_prices, base_dir)

    # Phase 7: Hardware-Steuerung über Home Assistant. Vor dem Kalender-Sync,
    # damit ein Kalender-Fehler die Schaltung nicht verzögert oder verhindert.
    _drive_charging(config, state, plans, now)
    _remind_unplugged(config, state, plans, vehicle_status, now)

    save_state(base_dir, state)
    _write_dashboard(
        base_dir, now, plan_context.get("prices", merged), plans, targets_by_id,
        vehicle_status, state, replanned, plan_context,
    )

    if not replanned:
        return

    # Pläne mit Calendar synchronisieren (Hash-Diffing). Nur mit Energiezähler
    # werden geplante Werte je Termin für den späteren Ist-Vergleich gemerkt.
    ledger = state.energy.events if metering_on else None
    if plans:
        state.plans.by_target = sync_charge_plans(
            calendar_id=config.google_calendar_id,
            creds=creds,
            plans_cache=state.plans,
            plans=plans,
            vehicle_name=config.vehicle.vehicle_name,
            now=now,
            targets_by_id=targets_by_id,
            slot_minutes=config.charging.slot_minutes,
            ledger=ledger,
        )
    elif state.plans.by_target:
        # Keine aktuellen Pläne mehr (z.B. alle Targets gelöscht oder SoC unbekannt)
        # → bekannte #charging-Children aufräumen, State zurücksetzen.
        state.plans.by_target = discard_charging_events_for_targets(
            config.google_calendar_id, creds, state.plans, now,
            slot_minutes=config.charging.slot_minutes,
            ledger=ledger,
        )
    # Abgelaufene #charging-Termine mit gemessener Energie und Ist-Kosten versehen.
    if metering_on:
        finalize_charging_events(creds, state.energy, config.vehicle.vehicle_name, now)

    # --- Tibber-Domäne (#Tibber) mit Hash-Diffing ---
    if tibber_only_dicts:
        state.tibber_events = sync_tibber_events(
            calendar_id=config.prices_calendar_id,
            creds=creds,
            cache=state.tibber_events,
            tibber_dicts=tibber_only_dicts,
            now=now,
        )
    else:
        logging.warning("⚠️ Keine Tibber-Preise im Cache — Tibber-Domäne übersprungen.")

    # --- Forecast-Domäne (#Vorhersage) mit Hash-Diffing ---
    # Auch bei leerem forecast_only aufrufen — damit alte #Vorhersage-Events
    # aufgeräumt werden, wenn Tibber jetzt den gesamten Horizont abdeckt oder
    # der Forecast-Provider länger ausfällt.
    # Bei calendar_events_enabled=False oder enabled=False: leere Liste +
    # force_cleanup=True — räumt auch dann auf, wenn der Cache nichts trackt
    # (z.B. User hat state.json gelöscht oder kommt von einer alten Version).
    forecast_calendar_disabled = (
        not config.forecast.enabled or not config.forecast.calendar_events_enabled
    )
    forecast_for_calendar = [] if forecast_calendar_disabled else forecast_only
    state.forecast_events = sync_forecast_events(
        calendar_id=config.prices_calendar_id,
        creds=creds,
        cache=state.forecast_events,
        forecast_prices=forecast_for_calendar,
        provider_name=state.forecast.provider or "forecast",
        generated_at=state.forecast.last_success_at,
        horizon_days=config.forecast.horizon_days,
        now=now,
        force_cleanup=forecast_calendar_disabled,
    )

    # State nach Sync persistieren — sonst geht der neue events_hash /
    # confirmed_empty beim nächsten Lauf verloren.
    save_state(base_dir, state)

    logging.info("Skript abgeschlossen.")


def _archive_prices(base_dir: str, config, state, tibber_prices: list[dict], now: datetime) -> None:
    """Tibber-Preise ins dauerhafte Preisarchiv (Dashboard-Statistik). Fehler stoppen den Lauf nicht."""
    try:
        history = (
            recent_prices(state, config.tibber_api_key, now)
            if needs_history(base_dir, tibber_prices) else []
        )
        update_archive(base_dir, tibber_prices, history)
    except Exception as e:  # noqa: BLE001 — Statistik ist zweitrangig
        logging.warning(f"⚠️ Preisarchiv nicht aktualisiert: {e}")


def _track_calendar_health(config, state, error: str | None, now: datetime) -> None:
    """Kalender-Ausfall merken; nach CALENDAR_ALERT_AFTER einmal per Push melden.

    Grund (2026-12-11): Drei Tage lang war der Kalender wegen eines IPv6-Problems
    nicht lesbar, das Skript plante nicht neu, und das stand nur im cron.log.
    """
    health = state.health
    if error is None:
        if health.calendar_alert_sent_at and health.calendar_failing_since:
            since = to_local(parser.isoparse(health.calendar_failing_since))
            _notify(config, "✅ Kalender wieder lesbar",
                    f"Ausfall seit {since.strftime('%d.%m. %H:%M')} vorbei, es wird wieder neu geplant.")
        state.health = type(health)()
        return
    if health.calendar_failing_since is None:
        health.calendar_failing_since = now.isoformat()
    health.calendar_last_error = error[:300]
    since = parser.isoparse(health.calendar_failing_since)
    if health.calendar_alert_sent_at is None and now - since >= CALENDAR_ALERT_AFTER:
        hours = (now - since).total_seconds() / 3600
        if _notify(
            config, "⚠️ Ladeplanung: Kalender nicht lesbar",
            f"Seit {hours:.0f} h wird nicht neu geplant, der letzte Plan gilt weiter. Fehler: {error[:150]}",
        ):
            health.calendar_alert_sent_at = now.isoformat()


def _notify(config, title: str, message: str) -> bool:
    """Push über Home Assistant, falls `notify_service` eingerichtet ist."""
    ha_cfg = config.homeassistant
    if not ha_cfg.enabled or not ha_cfg.api_token or not ha_cfg.notify_service:
        logging.warning(f"⚠️ {title}: {message}")
        return False
    client = HomeAssistantClient(
        base_url=ha_cfg.base_url, api_token=ha_cfg.api_token, timeout_seconds=ha_cfg.timeout_seconds,
    )
    ok = client.notify(ha_cfg.notify_service, title, message)
    if ok:
        logging.info(f"📲 Benachrichtigung verschickt: {title}")
    return ok


def _write_dashboard(
    base_dir: str, now: datetime, prices, plans, targets_by_id, vehicle_status,
    state, replanned: bool, context: dict,
) -> None:
    """dashboard.json schreiben. Ein Fehler hier darf den Lauf nicht stoppen."""
    try:
        write_snapshot(base_dir, build_snapshot(
            now=now, prices=prices, plans=plans, targets_by_id=targets_by_id,
            vehicle_status=vehicle_status, state=state, replanned=replanned,
            context=context,
        ))
    except Exception as e:  # noqa: BLE001 — Anzeige ist zweitrangig
        logging.warning(f"⚠️ dashboard.json nicht geschrieben: {e}")


def _stored_plans(state) -> list[ChargePlan]:
    """Ladepläne des letzten erfolgreichen Laufs aus `state.plans` (plan_snapshot).

    Für Läufe ohne Neuplanung. Die Blöcke tragen feste Zeiten, ein alter Plan
    läuft also von selbst aus. Unlesbare Einträge werden übersprungen.
    """
    plans: list[ChargePlan] = []
    for target_id, entry in state.plans.by_target.items():
        snapshot = (entry or {}).get("plan_snapshot")
        if not snapshot:
            continue
        try:
            plans.append(ChargePlan.from_dict(snapshot))
        except (KeyError, TypeError, ValueError) as e:
            logging.warning(f"⚠️ Gespeicherter Plan für {target_id[:12]}... unlesbar ({e}).")
    return plans


def _map_forecast_to_tibber(
    state,
    tibber_prices: list[dict],
    forecast_prices: list[UnifiedPrice],
    now: datetime,
) -> list[UnifiedPrice]:
    """Rechnet Prognose-Rohwerte mit der selbst gelernten Formel in Tibber-Preise um.

    Ohne Umrechnung wird eine Börsenpreis-Prognose verworfen (sie wäre um die
    Fixkosten zu billig); die Wetter-Heuristik bleibt dann unverändert.
    """
    if not forecast_prices:
        return forecast_prices
    source = forecast_prices[0].source
    fitted = fit_mapping(tibber_prices, forecast_prices, now)
    mapping = resolve_mapping(fitted, PriceMapping.from_dict(state.forecast.price_mapping), source)
    if mapping is None:
        if source == EpexPredictorForecastProvider.name:
            logging.warning(
                "⚠️ Noch keine Umrechnung Börsenpreis → Tibber-Preis gelernt; "
                "Prognose wird in diesem Lauf nicht genutzt."
            )
            return []
        return forecast_prices
    if fitted is not None:
        state.forecast.price_mapping = fitted.to_dict()
    log_mapping(mapping, fresh=fitted is not None)
    return apply_mapping(forecast_prices, mapping)


def _reset_caches_on_calendar_change(
    state, calendar_id: str, price_calendar_id: str | None = None,
) -> None:
    """Nach Wechsel von GOOGLE_CALENDAR_ID bzw. PRICE_CALENDAR_ID gelten die
    Event-Caches für den alten Kalender. Ohne Reset hielte das Hash-Diffing den
    neuen, leeren Kalender für "unverändert". Termine im alten Kalender räumt
    das Skript NICHT auf.
    """
    price_calendar_id = price_calendar_id or calendar_id
    # Alte state.json ohne price_calendar_id: Preise lagen in calendar_id.
    old_price_calendar_id = state.price_calendar_id or state.calendar_id

    if state.calendar_id is not None and state.calendar_id != calendar_id:
        logging.warning(
            "⚠️ Lade-Kalender gewechselt: #charging-Termine werden im neuen Kalender neu angelegt. "
            "Alte #charging-Termine im vorherigen Kalender bitte selbst löschen."
        )
        state.plans.by_target = {}
    if old_price_calendar_id is not None and old_price_calendar_id != price_calendar_id:
        logging.warning(
            "⚠️ Preis-Kalender gewechselt: Termine werden im neuen Kalender neu angelegt. "
            "Alte #Tibber/#Vorhersage-Termine im vorherigen Kalender bitte selbst löschen."
        )
        state.tibber_events = CalendarEventsCache()
        state.forecast_events = CalendarEventsCache()
    state.calendar_id = calendar_id
    state.price_calendar_id = price_calendar_id


def _apply_plug_sensor(config, status: VehicleStatus | None) -> VehicleStatus | None:
    """Steckerstatus aus dem Wallbox-Sensor in HA statt vom Fahrzeug-Provider.

    Tibber meldet den Stecker teils stundenlang verzögert, der Wallbox-Sensor ist
    sofort aktuell. Bei Lesefehler oder unbrauchbarem Wert bleibt der Provider-Wert.
    """
    ha_cfg = config.homeassistant
    if status is None or not ha_cfg.enabled or not ha_cfg.api_token or not ha_cfg.plug_entity_id:
        return status
    client = HomeAssistantClient(
        base_url=ha_cfg.base_url,
        api_token=ha_cfg.api_token,
        timeout_seconds=ha_cfg.timeout_seconds,
    )
    plug = client.get_state(ha_cfg.plug_entity_id)
    if plug not in ("on", "off"):
        logging.warning(
            f"⚠️ Stecker-Sensor {ha_cfg.plug_entity_id} liefert {plug!r}; nutze Wert vom Fahrzeug-Provider."
        )
        return status
    connected = plug == "on"
    if connected != status.is_connected:
        logging.info(
            f"🔌 Steckerstatus laut Wallbox: {'eingesteckt' if connected else 'nicht eingesteckt'} "
            f"(Fahrzeug-Provider meldete {'eingesteckt' if status.is_connected else 'nicht eingesteckt'})."
        )
    return replace(status, is_connected=connected, connection_from_wallbox=True)


def _apply_full_soc_threshold(config, status: VehicleStatus | None) -> VehicleStatus | None:
    """SoC ab `full_soc_threshold` als 100 % werten.

    Tibber meldet ein volles Auto meist mit 99 %. Ohne Schwelle bliebe ein
    Plan auf 100 % offen und legte immer wieder ein Mini-Ladefenster an.
    """
    threshold = config.charging.full_soc_threshold
    if status is None or status.soc is None or not threshold <= status.soc < 100:
        return status
    logging.info(f"🔋 SoC {status.soc}% liegt ab {threshold}% — gilt als voll (100%).")
    return replace(status, soc=100)


def _measure_energy(config, state, tibber_prices: list[dict], base_dir: str) -> bool:
    """Liest den Energiezähler der Wallbox und verbucht die Differenz je
    Viertelstunde mit Tibber-Preis (metering.py). Liefert, ob die Messung
    konfiguriert ist; ein Lesefehler lässt die Differenz in den nächsten Lauf
    wandern."""
    ha_cfg = config.homeassistant
    if not ha_cfg.enabled or not ha_cfg.api_token or not ha_cfg.energy_entity_id:
        return False
    client = HomeAssistantClient(
        base_url=ha_cfg.base_url, api_token=ha_cfg.api_token, timeout_seconds=ha_cfg.timeout_seconds,
    )
    kwh = parse_meter(client.get_state(ha_cfg.energy_entity_id))
    if kwh is None:
        logging.warning(f"⚠️ Energiezähler {ha_cfg.energy_entity_id} nicht lesbar; Messung im nächsten Lauf.")
        return True
    # Eigener Zeitstempel: Bis hierher kann der Lauf schon einige Sekunden brauchen.
    record_reading(state.energy, kwh, now_local(), tibber_slot_prices(tibber_prices), base_dir)
    return True


# Bis wann nach der Erinnerungszeit ein Ladeblock "heute Nacht" ist.
UNPLUGGED_REMINDER_WINDOW = timedelta(hours=12)
# So lange darf der Kalender ausfallen, bevor eine Push-Nachricht kommt.
CALENDAR_ALERT_AFTER = timedelta(hours=2)


def _remind_unplugged(
    config, state, plans: list[ChargePlan], vehicle_status: VehicleStatus | None, now: datetime,
) -> None:
    """Einmal pro Abend erinnern, wenn nachts geladen werden soll und kein Kabel steckt.

    Ab `unplugged_reminder_time` (lokal) beim ersten Lauf, in dem die Wallbox
    keinen Stecker meldet und ein Ladeblock vor Ablauf von
    UNPLUGGED_REMINDER_WINDOW liegt. Nur mit Stecker-Sensor: Tibbers
    Steckerstatus ist zu träge, um daraus eine Erinnerung zu machen.
    """
    ha_cfg = config.homeassistant
    if not ha_cfg.enabled or not ha_cfg.api_token or not ha_cfg.notify_service:
        return
    if vehicle_status is None or not vehicle_status.connection_from_wallbox or vehicle_status.is_connected:
        return
    local_now = to_local(now)
    hours, minutes = (int(x) for x in ha_cfg.unplugged_reminder_time.split(":"))
    reminder_at = local_now.replace(hour=hours, minute=minutes, second=0, microsecond=0)
    if local_now < reminder_at or state.hardware.last_unplugged_reminder == local_now.date().isoformat():
        return
    window_end = reminder_at + UNPLUGGED_REMINDER_WINDOW
    upcoming = sorted(
        (b for plan in plans for b in plan.blocks if b.end > now and b.start < window_end),
        key=lambda b: b.start,
    )
    if not upcoming:
        return

    first = upcoming[0]
    kwh = sum(b.expected_kwh for b in upcoming)
    message = (
        f"Laden geplant ab {to_local(first.start).strftime('%H:%M')} Uhr "
        f"({kwh:.0f} kWh), die Wallbox meldet aber keinen Stecker."
    )
    client = HomeAssistantClient(
        base_url=ha_cfg.base_url, api_token=ha_cfg.api_token, timeout_seconds=ha_cfg.timeout_seconds,
    )
    if client.notify(ha_cfg.notify_service, "🔌 Auto nicht eingesteckt", message):
        state.hardware.last_unplugged_reminder = local_now.date().isoformat()
        logging.info(f"📲 Erinnerung verschickt: {message}")


def _drive_charging(config, state, plans: list[ChargePlan], now: datetime) -> None:
    """Phase 7: Hardware-Steuerung der Wallbox via Home Assistant.

    Schaltet `input_boolean.<charging_entity_id>`:
    - ON wenn `now` in mindestens einem geplanten ChargeBlock liegt
    - OFF sonst

    Idempotenz: HA-Calls nur bei State-Wechsel gegenüber `state.hardware`.
    Heartbeat (optional): jeden Lauf in `input_datetime` schreiben, damit
    eine HA-Automation bei verpasstem Heartbeat eigene Abschaltung machen kann.
    """
    ha_cfg = config.homeassistant
    if not ha_cfg.enabled:
        return
    if not ha_cfg.api_token:
        logging.warning("⚠️ HOMEASSISTANT.enabled=true, aber kein api_token — Steuerung übersprungen.")
        return

    client = HomeAssistantClient(
        base_url=ha_cfg.base_url,
        api_token=ha_cfg.api_token,
        timeout_seconds=ha_cfg.timeout_seconds,
    )

    # Bestimme ob now in einem Block liegt
    active_block_info: tuple | None = None
    for plan in plans:
        for block in plan.blocks:
            if block.start <= now < block.end:
                active_block_info = (plan, block)
                break
        if active_block_info:
            break

    desired = "on" if active_block_info else "off"
    last = state.hardware.last_charging_state
    # Tatsächlichen Zustand in HA abgleichen: Den Schalter kann auch jemand anderes
    # umlegen (Notaus-Automation, Hand). Ohne Abgleich würde das Skript nie
    # nachziehen, solange sich der gewünschte Zustand nicht ändert.
    actual = client.get_state(ha_cfg.charging_entity_id)
    if actual in ("on", "off") and actual != last:
        logging.warning(
            f"⚠️ {ha_cfg.charging_entity_id} steht in HA auf {actual!r}, "
            f"zuletzt gesetzt war {last!r}."
        )
        last = actual
        state.hardware.last_charging_state = actual

    if last == desired:
        logging.info(f"🔌 Wallbox-Schaltzustand unverändert ({desired}); kein HA-Call.")
    else:
        ok = client.set_input_boolean(ha_cfg.charging_entity_id, desired == "on")
        if ok:
            state.hardware.last_charging_state = desired
            state.hardware.last_charging_set_at = now.isoformat()
            if active_block_info:
                plan, block = active_block_info
                logging.info(
                    f"🔌 Wallbox EIN (Ziel {plan.target_soc}%, Block bis {to_local(block.end).strftime('%H:%M')}, "
                    f"@ {block.price_eur_per_kwh*100:.1f}ct/kWh)"
                )
            else:
                logging.info("🔌 Wallbox AUS (kein aktiver Lade-Block).")
        else:
            logging.warning(
                f"⚠️ HA-Schaltung fehlgeschlagen — state.hardware NICHT geändert. "
                f"Wallbox bleibt im letzten gemeldeten Zustand ({last!r})."
            )

    # Heartbeat — jeden Lauf, unabhängig vom Schaltzustand
    if ha_cfg.heartbeat_entity_id:
        if client.write_input_datetime(ha_cfg.heartbeat_entity_id, now):
            state.hardware.last_heartbeat_at = now.isoformat()
