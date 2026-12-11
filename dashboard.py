#!/usr/bin/env python3
"""Startet das Dashboard (Webserver im Heimnetz). Die Logik liegt in `src/tibber_charge/dashboard/`."""
from __future__ import annotations

import argparse
import logging
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "src"))

from tibber_charge.config import load_config  # noqa: E402
from tibber_charge.dashboard.server import serve  # noqa: E402
from tibber_charge.localtime import set_timezone  # noqa: E402


def main() -> None:
    p = argparse.ArgumentParser(description="Dashboard für Strompreise und Ladeplanung.")
    p.add_argument("--port", type=int, help="Port (sonst DASHBOARD.port, Standard 8130).")
    p.add_argument("--host", help="Adresse (sonst DASHBOARD.host, Standard 0.0.0.0).")
    p.add_argument("--debug", action="store_true", help="Jede Anfrage loggen.")
    args = p.parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.WARNING,
        format="%(asctime)s - %(levelname)s - %(message)s",
    )
    full = load_config(_HERE)
    set_timezone(full.timezone)
    config = full.dashboard
    if args.port or args.host:
        from dataclasses import replace
        config = replace(config, port=args.port or config.port, host=args.host or config.host)
    # Ladeziele liest das Skript aus target_calendar_ids (leer: GOOGLE_CALENDAR_ID).
    calendar_id = full.charging.targets_or(full.google_calendar_id)[0]
    serve(_HERE, config, calendar_id)


if __name__ == "__main__":
    main()
