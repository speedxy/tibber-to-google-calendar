"""Geschätzte Preise hinter dem Preisfenster, aus dem Tibber-Preisverlauf.

Tibber + Prognose reichen höchstens 7 Tage weit. Liegt ein offenes Ladeziel
dahinter, wüsste der Planer sonst nicht, ob eine Stunde heute günstig ist im
Vergleich zu dem, was bis zur Deadline noch kommt. Grund (2026-11-21): Im Urlaub
mit 100-%-Ziel nach der Rückkehr blieben Stunden um 30 ct ungenutzt, weil die
#noauto-Schwelle (22,8 ct) am Herbstniveau hing; später kosteten die Stunden 37 ct.

Verfahren: Die letzten `REPLAY_DAYS` Tage werden zyklisch fortgeschrieben
(Stunde t → Preis von t − 14 Tage, t − 28 Tage, …). So bleiben Tagesprofil,
Wochentag und die Streuung (windige Tage) erhalten, die ein Mittelwert-Profil
glätten würde. Dazu kommt ein fester Risikoaufschlag, damit echte Preise
gleicher Höhe vorgehen. Sobald echte Preise vorliegen, ersetzen sie die Schätzung.

Tibbers Preishistorie gibt es nur stündlich (`range` kennt kein QUARTER_HOURLY,
geprüft 2026-12-04). Die Schätzung liefert trotzdem Viertelstunden, jede mit
dem Stundenpreis von vor 14 Tagen.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from tibber_charge.localtime import to_local
from tibber_charge.prices.types import UnifiedPrice

ESTIMATE_SOURCE = "price_history"
REPLAY_DAYS = 14
# Bis 2026-11-26 5 ct (wie der forecast_penalty-Cap). Rückvergleich über rund 460
# simulierte Urlaube 2023-2026 (Börsenpreise → Endpreis, 6 Ladestunden): Mehrpreis
# gegenüber dem Rückblick-Optimum bei 21 Tagen 2,6 ct/kWh ohne Aufschlag, 3,0 ct
# mit 2 ct, 3,7 ct mit 5 ct, 5,5 ct mit 10 ct. Ganz ohne Aufschlag wartet der
# Planer im Herbst zu lange auf Preise, die nicht wiederkommen (Q4: 2,8 statt 2,0 ct).
ESTIMATE_PENALTY = 0.02
ESTIMATE_CONFIDENCE = 0.2

_HOUR = timedelta(hours=1)
_SLOT = timedelta(minutes=15)


def _hour_utc(ts: datetime) -> datetime:
    return ts.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)


def estimate_prices(
    history: list[tuple[datetime, float]],
    start: datetime,
    end: datetime,
) -> list[UnifiedPrice]:
    """Schätzpreise je Viertelstunde für [start, end) aus dem stündlichen Verlauf;
    Lücken bleiben leer."""
    if not history or end <= start:
        return []
    by_hour = {_hour_utc(ts): total for ts, total in history}
    last = max(by_hour)
    cycle = timedelta(days=REPLAY_DAYS)
    oldest = last - cycle  # nur die letzten REPLAY_DAYS Tage fortschreiben
    t = _hour_utc(start)
    while t < start:
        t += _SLOT
    result = []
    while t < end:
        source = _hour_utc(t) - cycle
        while source > last:
            source -= cycle
        total = by_hour.get(source) if source > oldest else None
        if total is not None:
            result.append(UnifiedPrice(
                startsAt=to_local(t).isoformat(),
                total=total + ESTIMATE_PENALTY,
                level="NORMAL",
                source=ESTIMATE_SOURCE,
                confidence=ESTIMATE_CONFIDENCE,
                raw_total=total,
            ))
        t += _SLOT
    return result
