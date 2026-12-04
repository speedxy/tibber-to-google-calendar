"""Datentypen für die Ladeplanung."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


# Pseudo-Event-ID des Auto-Plans (kein #charge-Termin im Preisfenster).
AUTO_PLAN_TARGET_ID = "auto-plan"


@dataclass(frozen=True)
class ChargeBlock:
    """Ein zusammenhängender Lade-Block."""
    start: datetime
    end: datetime
    expected_kwh: float
    expected_cost_eur: float
    price_eur_per_kwh: float    # Durchschnittspreis (inkl. Penalty bei Forecast)
    source: str                 # "tibber" | "open_meteo" | "corrently"
    confidence: float           # 1.0 für Tibber, <1.0 für Forecast
    # Preise je Viertelstunde (Sub-Slot) im Block: (Beginn, €/kWh inkl. Penalty, Quelle).
    # Bis 2026-12-04 je Stunde als `hourly_prices`.
    slot_prices: tuple[tuple[datetime, float, str], ...] = ()

    def to_dict(self) -> dict:
        return {
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "expected_kwh": self.expected_kwh,
            "expected_cost_eur": self.expected_cost_eur,
            "price_eur_per_kwh": self.price_eur_per_kwh,
            "source": self.source,
            "confidence": self.confidence,
            "slot_prices": [
                {"start": ts.isoformat(), "total": total, "source": src}
                for ts, total, src in self.slot_prices
            ],
        }

    @classmethod
    def from_dict(cls, data: dict) -> "ChargeBlock":
        """Gegenstück zu to_dict (Plan aus state.json). Wirft bei kaputten Daten."""
        return cls(
            start=datetime.fromisoformat(data["start"]),
            end=datetime.fromisoformat(data["end"]),
            expected_kwh=float(data["expected_kwh"]),
            expected_cost_eur=float(data["expected_cost_eur"]),
            price_eur_per_kwh=float(data["price_eur_per_kwh"]),
            source=data["source"],
            confidence=float(data["confidence"]),
            slot_prices=tuple(
                (datetime.fromisoformat(h["start"]), float(h["total"]), h["source"])
                for h in data.get("slot_prices") or data.get("hourly_prices") or []
            ),
        )


@dataclass(frozen=True)
class ChargePlan:
    """Ergebnis der Planung für ein einzelnes Ladeziel."""
    target_event_id: str
    target_soc: int
    deadline: datetime
    current_soc: int
    capacity_kwh: float
    net_kw: float
    kwh_needed: float
    blocks: tuple[ChargeBlock, ...]
    feasible: bool
    plan_hash: str
    warnings: tuple[str, ...] = field(default_factory=tuple)
    target_km: int | None = None   # Ziel war eine Strecke ("150km #charge")

    @property
    def total_cost_eur(self) -> float:
        return sum(b.expected_cost_eur for b in self.blocks)

    @property
    def cycles(self) -> int:
        """Anzahl Start/Stopp-Zyklen — Block-Anzahl."""
        return len(self.blocks)

    def to_dict(self) -> dict:
        return {
            "target_event_id": self.target_event_id,
            "target_soc": self.target_soc,
            "deadline": self.deadline.isoformat(),
            "current_soc": self.current_soc,
            "capacity_kwh": self.capacity_kwh,
            "net_kw": self.net_kw,
            "kwh_needed": self.kwh_needed,
            "blocks": [b.to_dict() for b in self.blocks],
            "feasible": self.feasible,
            "plan_hash": self.plan_hash,
            "warnings": list(self.warnings),
            "target_km": self.target_km,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "ChargePlan":
        """Gegenstück zu to_dict (Plan aus state.json). Wirft bei kaputten Daten."""
        return cls(
            target_event_id=data["target_event_id"],
            target_soc=int(data["target_soc"]),
            deadline=datetime.fromisoformat(data["deadline"]),
            current_soc=int(data["current_soc"]),
            capacity_kwh=float(data["capacity_kwh"]),
            net_kw=float(data["net_kw"]),
            kwh_needed=float(data["kwh_needed"]),
            blocks=tuple(ChargeBlock.from_dict(b) for b in data.get("blocks") or []),
            feasible=bool(data["feasible"]),
            plan_hash=data["plan_hash"],
            warnings=tuple(data.get("warnings") or ()),
            target_km=data.get("target_km"),
        )
