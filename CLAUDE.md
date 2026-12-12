# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
# Activate venv (always required before running)
source .venv/bin/activate

# Run the script (one-shot; intended to be invoked from cron)
python tibber-to-google-calendar.py

# Debug a single run end-to-end (verbose logs)
python tibber-to-google-calendar.py --debug
python tibber-to-google-calendar.py --log-level INFO   # gezielter

# Update dependencies after changing libraries
pip freeze > requirements.txt
```

### Tests

```bash
pip install -r requirements-dev.txt   # one-time: pytest + responses
pytest tests/                          # runs the full suite
pytest tests/test_merger.py -v         # single file
```

`tests/conftest.py` injects `src/` into `sys.path`, so no `pip install -e .` needed. Currently 453 tests covering dashboard snapshot + cheap phases + web server + actions (`test_dashboard.py`), price archive + stats (`test_archive_stats.py`), calendar outage push (`test_calendar_health.py`), quarter-hour price grid (`test_quarter_hours.py`), wallbox metering + actual costs in `#charging` events (`test_metering.py`), multi-calendar charge targets, merger, EpexPredictor provider + fallback, self-learning price mapping, UnifiedPrice, GSI mapping, penalty curve, both Corrently and Open-Meteo providers (with `responses` HTTP mock), forecast cache lifecycle, dynamic levels, calibration logging (record/match/trim + meta-features), manual + Tessie + Tibber vehicle providers, vehicle cache lifecycle, LinearStrategy planning (incl. 15-min sub-slot expansion + partial allocation), charging sync, Tibber + Vorhersage hash-diff sync (incl. orphan-cleanup auch im Steady-State), gcal events pagination, Tibber day-rollover (yesterday-Cache), Home Assistant client (incl. get_state), `_drive_charging` logic, wallbox plug sensor override, config parsing and the Tibber Data API client (PKCE, token refresh, 401 retry).

## Repo layout

```
tibber-to-google-calendar.py    # Thin CLI wrapper (argparse + sys.path bootstrap)
dashboard.py                    # Startet den Dashboard-Webserver (DASHBOARD-Block in config.json)
src/tibber_charge/
  config.py                     # load_config() → Config dataclass
  main.py                       # run(base_dir, log_level) — orchestrator
  state.py                      # State/TibberCache dataclasses, atomic save, flock
  metering.py                   # Wallbox-Energiezähler → kWh/Kosten je Viertelstunde, charging_log.csv, geplante Werte je #charging-Termin
  tibber/
    client.py                   # fetch_tibber_prices() — GraphQL POST, priceInfo(resolution: QUARTER_HOURLY)
    cache.py                    # should_fetch(), fetch_with_cache() — Smart-Polling
    grouping.py                 # group_price_periods() + PRICE_LEVELS tuple
    history.py                  # cheap_threshold() — Quantil der letzten 30 Tage (#noauto-Ausnahme)
    data_api.py                 # TibberDataClient — OAuth (PKCE + Refresh-Token) für data-api.tibber.com
  gcal/
    auth.py                     # authenticate() — Service Account creds
    events.py                   # create_event(→id) / delete_events_matching() / delete_event_by_id() / update_event_description() / list_events_matching()
    charge_targets.py           # parse_title(), load_charge_targets(), detect_conflicts()
    charging_sync.py            # sync_charge_plans() — #charging-Events mit Hash-Diffing; finalize_charging_events() — Ist-Kosten nach Ende
    price_events_sync.py        # sync_tibber_events() + sync_forecast_events() — Hash-Diffing für #Tibber + #Vorhersage
  prices/                       # provider-agnostischer Preis-Layer
    types.py                    # UnifiedPrice (Tibber + Forecast einheitlich)
    slots.py                    # Viertelstunden-Raster: slot_key(), expand_to_slots(), price_durations(), tibber_slot_prices()
    merger.py                   # unified_prices() — Tibber wins on overlap
    archive.py                  # price_archive.csv: dauerhaftes Preisarchiv für die Statistik
    estimate.py                 # estimate_prices(): Schätzpreise hinter dem Preisfenster aus dem Tibber-Verlauf
    mapping.py                  # fit_mapping()/apply_mapping() — selbstlernende Umrechnung Prognose → Tibber-Preis
    forecast/
      base.py                   # PriceForecastProvider Protocol
      cache.py                  # ForecastCache mit Smart-Polling (2× pro Tag)
      epex_predictor.py         # EpexPredictorForecastProvider (Default — Börsenpreis-Prognose)
      open_meteo.py             # OpenMeteoForecastProvider (Rückfall — Wetter-Proxy, no auth)
      corrently.py              # CorrentlyForecastProvider + gsi_to_total() (optional, Token-pflichtig)
      penalty.py                # forecast_penalty() + forecast_confidence()
      levels.py                 # compute_dynamic_level() + apply_dynamic_levels() — Quantil-basiert
      calibration.py            # record_predictions() + match_observations() — Kalibrierungs-Logging
  vehicle/                      # Fahrzeug-Telemetrie (SoC + Steckverbindung)
    base.py                     # VehicleProvider Protocol + VehicleStatus
    manual.py                   # ManualVehicleProvider (Default — Config-basiert)
    tessie.py                   # TessieVehicleProvider (use_cache=true, kein Wake)
    tibber.py                   # TibberVehicleProvider (Tibber Data API, Default-Empfehlung)
    cache.py                    # fetch_status_with_cache mit Backoff
  dashboard/
    snapshot.py                 # build_snapshot()/write_snapshot() → dashboard.json, cheap_phases()
    stats.py                    # build_stats(): Ladevorgänge, Monate, Ersparnis, Preisprofil (aus CSVs)
    actions.py                  # Aktionen: #charge/#nocharge/#noauto-Termine anlegen/löschen, Lauf anstoßen
    server.py                   # ThreadingHTTPServer (stdlib): / + /api/snapshot, optional Basic Auth
    static/index.html           # Dashboard-Seite, Diagramm als handgebautes SVG
  routing.py                    # distance_km() — Termin-Ort → Straßen-km (Nominatim + OSRM, gecacht in state.routing)
  hardware/                     # externe Steuerung
    homeassistant.py            # HomeAssistantClient (set_input_boolean, write_input_datetime)
  planning/                     # Ladeplanung
    types.py                    # ChargeBlock + ChargePlan (to_dict/from_dict) + plan_hash
    base.py                     # ChargingStrategy Protocol
    linear.py                   # LinearStrategy (V1 — linear, Block-Merging, Zyklen-Warnung)
scripts/
  calibration_report.py         # Adhoc-Tool: MAE + Bias der Forecast-Heuristik aus state.json
  tibber_data_auth.py           # Einrichtung der Tibber Data API (OAuth/PKCE)
tests/                          # pytest, src/ über conftest.py auf sys.path
```

The wrapper inserts `src/` into `sys.path` and calls `tibber_charge.main.run()`. No `pip install -e .` needed — keeps the cron path stable.

## State persistence

`state.json` (gitignored) holds the Tibber price cache, fetch timestamps, and backoff state. Schema is versioned via `SCHEMA_VERSION` in `state.py`; on mismatch the file is discarded and rebuilt. Writes are atomic (`tmp + os.replace + fsync`) — a `kill -9` mid-write leaves the previous file intact.

`state.lock` is acquired exclusively via `fcntl.flock` (POSIX-only — works on macOS/Linux, not Windows). If a second instance starts while the first is running, it logs a warning and exits without touching anything.

**`state.json` is local cache, not source of truth.** Deleting it is always safe; the next run rebuilds from Tibber.

## Architecture

Single-purpose script, no framework, no web server, no persistence — each invocation is a complete sync.

`run()` in `src/tibber_charge/main.py` does:
1. Loads `config.json` (TIBBER_API_KEY, GOOGLE_CALENDAR_ID) from the wrapper's directory (`base_dir`), not CWD — important for cron.
2. Acquires `state.lock`. If another instance holds it, exits without sync.
3. Loads `state.json` and calls `fetch_with_cache()` (`tibber/cache.py`), which decides whether to hit the Tibber API. Decision matrix:
   - `today_date != now.date()` → fetch (always need today).
   - `tomorrow_date == now.date()+1` → skip (already cached).
   - `now.hour < 13` → skip (Tibber hasn't published tomorrow yet).
   - `next_retry_after > now` → skip (backoff active after a 504/network error; doubles from 15min up to 1h).
   - `tomorrow_given_up_for_date == today` → skip (gave up after 23:00).
   - Otherwise: fetch.
   On HTTP/network errors, backoff is applied and the cached prices are returned. On parse errors (unexpected response shape), no backoff — same cache returned.
4. Saves the state back to disk (even if Tibber failed — the backoff/error fields belong in state).
5. If the cache is empty (first run + Tibber down), the calendar sync is skipped — the script does **not** wipe the calendar when it has nothing to put back.
6. Groups consecutive quarter-hour prices into contiguous periods via `group_price_periods`. Levels: `NEGATIVE` (any quarter hour with `total < 0`, overrides Tibber's own level), `VERY_CHEAP`, `CHEAP`, `EXPENSIVE`, `VERY_EXPENSIVE`. `NORMAL` hours act as period terminators and produce no events (gelbe Normal-Termine wurden 2026-10-19 probiert und wieder entfernt: Kalender zu voll). A negative-price hour is *only* in `NEGATIVE`, never also in `CHEAP`/`VERY_CHEAP` — this is deliberate; don't "fix" it.
7. Only when the price hash changed (see "Tibber + Vorhersage events sync"): deletes all existing events in the window whose summary contains `#Tibber`, then inserts fresh events. The `#Tibber` tag in the event summary is the idempotency key — do not change it without also updating the delete filter in `delete_events_matching` (`src/tibber_charge/gcal/events.py`).
8. **Ampel**: Titel + Kalenderfarbe kommen aus `TRAFFIC_LIGHT` in `gcal/price_events_sync.py`: 🟢 Negativ/Sehr günstig (colorId 10), 🟢 Günstig (2), 🔴 Teuer (6), 🔴 Sehr teuer (11). Beispiel `🟢 Günstig: 12.3-15.4ct #Tibber`. Prices are stored in cents (`total * 100`). Bei Änderungen an Titel/Beschreibung/Farbe `EVENT_FORMAT_VERSION` erhöhen, sonst bleiben alte Termine wegen Hash-Gleichheit stehen. `#charging`-Termine haben colorId 9.
9. **Reminders**: only `NEGATIVE` events get popup reminders (30 min before + at start). All other events are created with `useDefault: False` and no overrides — this is intentional to keep the calendar quiet despite filling it with events. Pass `reminders_minutes=[...]` to `create_event` to opt in per call.

`gcal/auth.py` authenticates via a Service Account JSON (`service_account.json`), scope `calendar.events`. The service account email must be shared on the target calendar with "Make changes to events" permission — failures here surface as 403s from the Google API, not auth errors.

**Zeitzone**: Auch der Prognose-Refresh (06/14 Uhr, `forecast/cache._next_refresh_after`) und das Stundenraster der Prognose-Provider nutzen seit 2026-11-25 `to_local` statt der Server-Zeitzone. `create_event` rechnet Start/Ende über `tibber_charge/localtime.py` in die konfigurierte Zeitzone um (`TIMEZONE` in `config.json`, Standard `Europe/Berlin`) und setzt sie als `timeZone`. Vorher stand dort `'UTC'`, die Termine erschienen in GMT. `main.run` ruft `set_timezone()`, `now` ist `now_local()`; Beschreibungen und Logs formatieren Zeiten mit `to_local()`, damit Prognose-/Ladezeiten nicht in Server-TZ erscheinen.

## Viertelstunden (seit 2026-12-04)

Tibber rechnet in Viertelstunden ab. `tibber/client.py` fragt `priceInfo(resolution: QUARTER_HOURLY)` ab (96 Preise pro Tag, Tibber liefert dazu eigene Levels je Viertelstunde). `TibberCache.resolution` merkt die Auflösung; ein alter Stunden-Cache (`resolution` None) wird sofort einmal neu geholt (`should_fetch`: `auflösung_veraltet`, Backoff gilt). Gemischte Listen sind normal (gestern noch stündlich, Open-Meteo/Corrently stündlich, Prognose-Cache von vor der Umstellung stündlich): `prices/slots.expand_to_slots` zerlegt Stundenwerte in vier Viertelstunden gleichen Preises, die Dauer eines Eintrags kommt aus dem Raster seiner Quelle (`price_durations`, je `source` getrennt; sonst bekäme die letzte Prognose-Stunde hinter Tibber-Viertelstunden nur 15 min). Der Merger liefert ein reines 15-min-Raster, dedupliziert per `slot_key`. Gilt auch für die Umrechnung (`MIN_OVERLAP` = 48 Viertelstunden), den Planer (`_expand_to_slot_granularity` per Eintrag statt aus den ersten zwei Preisen) und die Schätzpreise. Ausnahmen: Tibbers Preishistorie (`range`) kennt kein `QUARTER_HOURLY` (geprüft 2026-12-04), bleibt stündlich; die Kalibrierung wertet bewusst stündlich aus (Stundenmittel beider Seiten, `_hourly_means`), damit der Puffer weiter reicht. Folge im Kalender: Preisgrenzen auf die Viertelstunde genau, aber auch einzelne 15-min-Termine, wenn eine Viertelstunde das Level wechselt (gemessen 2026-12-04: `#Tibber` 11 statt 6 Termine, `#Vorhersage` 39 statt 27).

## Forecast layer

For planning beyond Tibber's ~48h day-ahead horizon, the system pulls an exchange-price forecast (EpexPredictor, fallback: Open-Meteo weather proxy) and maps it to estimated Tibber end prices (€/kWh).

- **Provider (default, seit 2026-10-19)**: `EpexPredictorForecastProvider` (`prices/forecast/epex_predictor.py`) ruft `https://epexpredictor.batzill.com/prices_short?region=DE&surcharge=0&taxPercent=0&unit=EUR_PER_KWH&hours=168` ab. Antwort: parallele Arrays `s` (Epoch-Sekunden, 15-min-Raster) und `t` (€/kWh netto Börsenpreis). Für schon auktionierte Stunden echte Börsenpreise, danach LightGBM-Prognose (Backtest DE: MAE ~1,7-1,9 ct netto für 1-3 Tage). Seit 2026-12-04 in Viertelstunden übernommen (vorher Stundenmittel). `raw_total` = Börsenpreis, NICHT Endpreis; ohne gelernte Umrechnung verwirft `main._map_forecast_to_tibber` diese Prognose. Öffentliche Instanz ohne Garantie ("fair use"), Self-Hosting via Docker möglich (`FORECAST.epex_predictor_url`, ENTSO-E-Key empfohlen).
- **Rückfall**: `FORECAST.fallback_provider` (Default `open_meteo`). `prices/forecast/cache._fetch_with_fallback` versucht bei Fehler des Haupt-Providers einmal den Rückfall; erst wenn auch der scheitert, greifen Backoff + Cache.
- **Provider (Rückfall)**: `OpenMeteoForecastProvider` calls `https://api.open-meteo.com/v1/forecast?latitude=X&longitude=Y&hourly=wind_speed_100m,shortwave_radiation&forecast_days=7&timezone=UTC`. Anonymous, no auth, ~168 hourly entries. Maps `(wind_kmh, solar_wm2)` → renewable index 0–100 via `weather_to_renewable_index` (70% wind weight, 30% solar — Germany is wind-dominated). Wind reference is **30 km/h = 100 %** (initial 60 km/h was unreachable for Lübeck — P90 of the 7-day forecast was only 26 km/h, biasing the index permanently low). Index then through `_GSI_ANCHORS` in `corrently.py` → €/kWh: 0.42 at index 0 (winter peak) → 0.25 at 50 (median, fixed-cost floor) → 0.10 at 100 (max renewable surplus, taxes/grid prevent going lower).
- **Provider (optional)**: `CorrentlyForecastProvider` at `https://api.corrently.io/v2.0/gsi/prediction?zip=<PLZ>&token=<TOKEN>`. **Anonymous access (incl. free signup token) perma-returns `forecast: []`** with `"info": "Realtime computation in progress"` — only a paid Corrently tier delivers actual data. Kept in code as a Strategy-Pattern fallback for users with paid access. Logs an actionable RuntimeError pointing to console.corrently.io when empty.
- **Penalty curve** (`prices/forecast/penalty.py`): forecast prices get a risk premium that grows with horizon — 0 ct under 36 h, +1 ct at 36–48 h, linear +1 → +3 ct from 48 h to 96 h, linear +3 → +5 ct from 96 h to 168 h (capped at +5 ct). Mirror `forecast_confidence` (1.0 → 0.30) used for display.
- **Polling**: `should_fetch_forecast` refreshes 2× per day (06:00 + 14:00 local, after EPEX auction). On error: backoff 30 min → 1 h → 2 h → 4 h cap. Stale cache is returned on failure — never an empty list (unless cache is genuinely empty).
- **Merger** (`prices/merger.py`): `unified_prices(tibber, forecast, now, horizon=7d)` produces a sorted hourly vector. Tibber wins on every overlap hour. Past Tibber hours are kept (calendar visualizes them); past forecast hours are dropped. Gaps are logged but not synthesized.
- **Selbstlernende Umrechnung** (`prices/mapping.py`, ersetzt die kurzlebige Median-Niveau-Verschiebung im Merger): `main._map_forecast_to_tibber` fittet bei jedem Lauf `tibber.total = a + b × forecast.raw_total` per kleinster Quadrate über alle Viertelstunden mit beiden Werten (Tibber yesterday/today/tomorrow), ab `MIN_OVERLAP` = 48 (= 12 Stunden). Gemessen 2026-10-19 mit EpexPredictor: a = 20,0 ct, b = 1,19 (= Fixkosten + MwSt, exakt). Für die Wetter-Heuristik ergibt sich b ≈ 0,2 (sie erklärt nur einen kleinen Teil der Schwankung) — gewollt, das dämpft ihre Ausschläge. b außerhalb [0, 3] oder keine Streuung → nur Niveau (b = 1, a = Median-Abstand). Der Fit wird in `state.forecast.price_mapping` gespeichert und wiederverwendet, wenn zu wenige Vergleichsstunden da sind (z.B. mittags vor Tibbers Day-Ahead), aber nur für dieselbe Quelle. `apply_mapping` erhält den Risikoaufschlag (`total - raw_total`). Der Forecast-Cache speichert Rohwerte; umgerechnet wird bei jedem Lauf neu.
- **State**: `ForecastCache` in `state.py` is additive — schema version stays at 1, old `state.json` files without a `forecast` block load cleanly with defaults. `forecasts` stores serialized `UnifiedPrice.to_dict()` with `raw_total` for later calibration (PR 4).
- **Config**: optional `FORECAST` block in `config.json` (see `config.example.json`). Missing block → defaults (EpexPredictor with Open-Meteo fallback, Lübeck 53.87/10.69, 7 d horizon, 10 s timeout). To switch to Corrently set `"provider": "corrently"` + `"zip_code"` + `"api_token"`.

### Calibration logging

`prices/forecast/calibration.py` logs every forecast prediction and matches it against the real Tibber price once that hour gets published. Stored in `state.forecast.calibration_samples`, capped at 2000 (`MAX_SAMPLES`, knapp 3 Monate): beim Kürzen fallen die ältesten Zielstunden raus, offene Prognosen (Zukunft) bleiben. Bis 2026-12-12 blieben gematchte Paare bei 500 Samples immer erhalten und neue Prognosen flogen vor dem Match raus; ab Anfang November kam deshalb keine Auswertung mehr hinzu. Offene Frage: Ist der Risikoaufschlag sinnvoll? Stand 2026-12-12 (Daten 26.10.–06.11., fast nur 4–7 Tage Vorlauf): EpexPredictor lag ohne Aufschlag im Median 5 ct zu niedrig, mit Aufschlag −0,3 ct, aber getrieben von einer teuren Woche. Nachrechnung als Entscheidungs-Backtest (mit/ohne Aufschlag, Kosten zu echten Preisen) wenn genug Daten da sind. Inspect with:

```bash
python scripts/calibration_report.py
```

Output: MAE and median bias overall, bucketed by forecast horizon (36 h / 48 h / 96 h / 168 h) and by real-price bucket (15-20 ct / 20-25 ct / 25-30 ct / 30-40 ct / >40 ct). If a price bucket shows systematic positive bias (we predict too high), lower the matching `_GSI_ANCHORS` entry in `corrently.py`. No auto-tuning in V1.

**First-write-wins per `target_hour`**: only the earliest forecast for a given hour is kept — that's the hardest test of the heuristic. Re-forecasts of the same hour (a few hours closer) are not added. Forecasts are matched against `state.tibber.yesterday_prices + today_prices + tomorrow_prices` über `mapping.hour_key` (normalisierte Stunde), NICHT über den Text: Tibber schreibt `…T00:00:00.000+02:00`, Prognosen `…T00:00:00+02:00`. Bis 2026-10-19 wurde deshalb kein einziges Sample gematcht (0 von 336). Seit dem Umstieg auf EpexPredictor werden die umgerechneten Endpreise aufgezeichnet; der Report wertet pro `forecast_source` getrennt aus.

**Each sample carries all raw features** for later regression analysis without re-fetching weather data: `wind_kmh`, `solar_wm2`, `temperature_c`, `renewable_index`, `latitude`, `longitude` (from Open-Meteo `meta`) or `gsi`, `zip_code` (from Corrently `meta`), plus `hour_of_day_local`, `weekday`, `month` (derived from `target_hour`). When Tibber publishes the matching hour, `actual_tibber_level` (Tibber's own CHEAP/NORMAL/EXPENSIVE classification) is recorded alongside `actual_total`. Roadmap for the V2 multi-feature model is in `TODO.md`.

### Forecast calendar events (`#Vorhersage`)

PR 3 writes forecast events to the calendar with the tag `#Vorhersage`:

- **Title**: `🟢 Günstig (Prognose): ~18.0-22.0ct #Vorhersage`. Gleiche Ampel wie Tibber, "(Prognose)" + "~" kennzeichnen die Unsicherheit.
- **Description**: explicit warning, source name (`open_meteo` / `corrently`), generation timestamp, confidence range, and per-hour breakdown showing raw price and risk premium separately.
- **No reminders, ever**. Forecast is too uncertain to wake you up — not even at NEGATIVE.
- **Level via `apply_dynamic_levels(forecast_prices)` before grouping**: quantile-based on the *current forecast distribution*, not on Tibber's absolute thresholds. So Q20 cheapest hours → VERY_CHEAP, Q90+ → VERY_EXPENSIVE.
- **Sync gating**: `#Vorhersage` events are deleted + recreated **only when `forecast_was_fresh=True`** (a refresh just happened). On runs that use cached forecast data, existing events are left alone — prevents calendar flicker every 15 min.
- **`FORECAST.calendar_events_enabled` (Config, default `true`)**: explizit Vorhersage-Events im Kalender ein-/ausschalten. Bei `false` werden Forecasts weiterhin geholt (für die Ladeplanung), aber keine `#Vorhersage`-Events geschrieben — bestehende werden beim nächsten Lauf aufgeräumt. Unterscheidet sich von `FORECAST.enabled=false`, das den Forecast komplett abschaltet (auch für Planung).
- **`force_cleanup` Parameter in `sync_forecast_events`**: wird in `main.py` gesetzt, wenn `FORECAST.enabled=false` ODER `FORECAST.calendar_events_enabled=false`. Erzwingt einen Delete-by-Hashtag-Lauf auch dann, wenn `cache.events_hash is None` (User hat `state.json` gelöscht, kommt von alter Code-Version, oder hatte Forecast nie aktiviert). `CalendarEventsCache.confirmed_empty` wird True, sobald ein erzwungener Cleanup 0 Treffer hatte — verhindert, dass jeder 15-min-Cron-Tick einen unnötigen Calendar-List-Call macht, solange Forecast aus bleibt.
- **Delete range** spans `[now, now + horizon_days]`, not just current forecast data range. Cleans up stale `#Vorhersage` events that may now be inside Tibber's domain (e.g., yesterday's day-3 forecast is now today's day-2 with real Tibber data).
- Substring-safe: `#Vorhersage` and `#Tibber` don't overlap, so `delete_events_matching` is sound.

## Charge planning (`LinearStrategy`)

For each `#charge` target the script computes a `ChargePlan` and persists it to `state.plans.by_target` (keyed by source event ID). Phase 5 only **plans + logs + persists** — no calendar writes. Phase 6 will consume `state.plans` for `#charging` event sync.

**LinearStrategy** (`planning/linear.py`) — V1:
1. `kwh_needed = (target_soc - current_soc) / 100 * battery_capacity_kwh * buffer_factor`. Default buffer +10 % covers BMS throttling above ~80 % and other modeling gaps.
2. **Slot-Expansion**: Tibber und EpexPredictor liefern Viertelstunden, der Merger zerlegt Stundenwerte bereits. Der Planer expandiert trotzdem selbst auf `slot_minutes` (Default 15): Dauer je Eintrag aus dem Raster seiner Quelle (`slots.price_durations`). Bis 2026-12-04 wurde die Granularität aus den ersten zwei Preisen bestimmt; bei Tibber-Viertelstunden + Prognose-Stunden hätte jede Prognose-Stunde nur eine Viertelstunde bekommen.
3. `slots_needed = ceil(kwh_needed / (net_kw * slot_hours))` mit `slot_hours = slot_minutes / 60`.
4. Greedy: sort all available sub-slots between `now` (auf den laufenden Slot abgerundet, nicht mehr auf die volle Stunde — sonst zählten um :45 noch alle vier Viertelstunden der laufenden Stunde) und `target.deadline` by `total` (penalty already baked in for forecast prices), pick cheapest N.
5. **kWh-Allokation cheapest-first**: Da `ceil()` typischerweise einen Sub-Slot zu viel reserviert, wird die kWh-Menge in Preis-Reihenfolge verteilt: günstigste Sub-Slots voll, der teuerste der gewählten Sub-Slots bekommt nur den Rest. Gesamt-kWh über alle Blöcke == `kwh_needed` (statt naiv `slots × kwh_per_slot`).
6. Sort chosen sub-slots chronologically, merge adjacent ones (15-min Distanz) into `ChargeBlock`s. Block-Endzeit ist `last_subslot_start + slot_minutes`.
7. `cycles = len(blocks)`. If > `max_cycles_warning` (default 3) → warning in `plan.warnings`.
8. `plan_hash`: MD5 of `target_event_id | target_soc | deadline | blocks(start,end,price)`. Stable across runs when inputs don't change — Phase 6 uses this to skip calendar writes when the plan is unchanged.

**Auto-Planung** (`main._plan_charge_targets`): Liegt kein offenes `#charge`-Ziel (keins da oder alle schon erreicht, `target_soc <= SoC`) mit Deadline innerhalb des Preisfensters (Ende = letzter Preis aus Tibber + Prognose, `_price_window_end`), plant das Skript ein Pseudo-Ziel `AUTO_PLAN_TARGET_ID` mit `CHARGING.auto_plan_target_soc` (Default 100) bis Fensterende, also immer zu den günstigsten Preisen. Ziele hinter dem Fenster deckt der Auto-Plan mit ab und werden dann nicht separat geplant. Abschaltbar mit `CHARGING.auto_plan_enabled=false`. Greift erst, wenn der SoC mindestens `CHARGING.auto_plan_min_gap` (Default 3) Punkte unter dem Ziel liegt: Tibber meldete das volle Auto mit 99 %, die Auto-Planung legte dafür ein 15-min-Fenster (0,66 kWh) an (2026-10-26). Hysterese: Hatte der gespeicherte Auto-Plan (`state.plans.by_target[AUTO_PLAN_TARGET_ID].plan_snapshot.kwh_needed`) noch kWh offen, gilt die Lücke nicht, sonst bräche das Laden bei Ziel − Lücke + 1 ab. `CHARGING.full_soc_threshold` (Default 99, `main._apply_full_soc_threshold` direkt nach `_apply_plug_sensor`) wertet einen gemeldeten SoC ab diesem Wert als 100 %: Tibber meldet das volle Auto meist mit 99 %, ein Auto-Plan auf 100 % blieb sonst wegen der Hysterese ewig offen (2026-10-26). Titel bekommt „Auto-Planung“, es wird keine Terminbeschreibung gepatcht (`writable=False`). Erreichte Ziele im Fenster werden zusätzlich (leer) geplant, damit ihre Beschreibung aktuell bleibt.

**Mindestziel-Modus** (`CHARGING.targets_as_minimum`, Default `false`): Offene Ziele im Fenster setzen die Auto-Planung nicht aus, sondern gehen als `minimums=[(deadline, soc)]` in `LinearStrategy.plan` des Auto-Plans. Der Planer wählt pro Mindestziel (nach Deadline) die günstigsten freien Slots davor, bis es gedeckt ist, und füllt den Rest mit den günstigsten Slots des Fensters; der Teil-Slot (Überschuss aus `ceil`) wird am teuersten Slot gekürzt, der kein Mindestziel unterschreitet. Die Ziele selbst bekommen per `main._minimum_plan` einen Plan ohne Blöcke, nur für ihre Terminbeschreibung (eigene Blöcke ergäben doppelte `#charging`-Termine). Grund: Ein 30-%-Ziel am Ende des Fensters ließ das Auto bis kurz vorher ungeladen, günstige Stunden davor blieben ungenutzt (2026-10-26). Greift nicht, wenn ein Ziel über `auto_plan_target_soc` liegt oder der Akku schon voll ist (`auto_full`); dann gilt das alte Verhalten. `build_target_description` zeigt „Kein Ladeplan möglich“ nur noch bei `feasible=False`.

**Block-bonus / contiguity preference** is deliberately not implemented in V1. The cycle-counter warning covers the symptom; algorithmic clustering can come later if needed.

**Forecast warning**: if >50 % of planned kWh comes from forecast (non-Tibber) slots, a warning is added to the plan — user knows the cost estimate is speculative.

**Vehicle SoC required**: if `vehicle_status.soc is None` (provider down + no cache), planning is skipped. Plans don't fall back to assumptions.

Config:
- `VEHICLE.battery_capacity_kwh` — vehicle-specific (default 60 for Model 3 RWD).
- `WALLBOX.net_kw` — what actually lands in the battery after charging losses (default 10).
- `CHARGING.buffer_factor` / `slot_minutes` / `max_cycles_warning` — planner tuning.

## Charging events sync (`#charging` + hash diffing)

Phase 6 turns `ChargePlan`s into calendar artifacts:

1. **`#charging` events** — one per `ChargeBlock`. Title: `🔋 Lade {vehicle_name} (⇒ {soc}%): {preisspanne} #charging`, Preisspanne wie bei `#Tibber` in ct, bei Schätzungen mit `~` (`block_price_range`), dahinter die geschätzten Kosten (`, ~4.20 €`); die Beschreibung listet die Viertelstundenpreise aus `ChargeBlock.slot_prices` (bis 2026-12-04 `hourly_prices`, `from_dict` liest beides; gleiche aufeinanderfolgende Preise in einer Zeile, `~` bei Schätzung). `soc` ist der erwartete SoC am Blockende (`soc_after_blocks`, kumuliert anteilig über `kwh_needed`; letzter Block eines machbaren Plans = `target_soc`). Description: `DD.MM.YYYY HH:MM bis HH:MM: X.X kWh auf X% (Y.YY €)`. Bei Formatänderungen `PLAN_FORMAT_VERSION` in `planning/linear.py` erhöhen, sonst bleiben alte Termine wegen Hash-Gleichheit stehen. Forecast-sourced blocks add a "Schätzung"-warning in description.
2. **`#charge` target description** patched (not the title — the title is the user's input). Description gets the full plan summary: per-block lines, total cost, cycle count, warnings.

**Hash diffing** (`gcal/charging_sync.sync_charge_plans`):
- For each plan, compare `plan.plan_hash` against `state.plans.by_target[id].plan_hash`.
- **Equal hash → zero Calendar API calls.** Old `child_event_ids` carry over. This is the acceptance criterion of Phase 6.
- **Different hash** → alte Children aus dem Plan nehmen (`_retire_child`): abgelaufene bleiben als Verlauf stehen, ein laufender wird auf den Beginn des laufenden Slots gekürzt (beginnt er erst darin: gelöscht), künftige werden gelöscht. Lädt der neue Plan im laufenden Termin weiter (erster Block enthält `now`), wird dieser Termin per `update_event` auf das neue Blockende gesetzt statt neu angelegt, Start bleibt. Das gilt auch für einen eben abgelaufenen Termin, an den der erste Block nahtlos anschließt (`_continues_into`: Ende ≥ Blockbeginn), sonst entstünden bei Neuplanung an der Slot-Grenze zwei aneinandergrenzende Termine. Danach neue Children anlegen, Target-Beschreibung patchen, IDs speichern.
- **`children`** im State: `[{id, start, end}]` neben `child_event_ids`. Alte States ohne `children` bekommen die Zeiten aus `plan_snapshot.blocks`, wenn die Anzahl passt; sonst wird wie früher gelöscht. Abgelaufene/gekürzte Termine fallen aus dem State; der Orphan-Scan (`timeMin=now`, filtert nach Ende) sieht sie nicht.
- **Orphan cleanup** — targets in `state.plans` but no longer in current plans (e.g., user deleted the `#charge` event) → delete their old children.
- **Discard path** — if no plans at all this run (no targets, or no SoC), call `discard_charging_events_for_targets(..., now)`; gleiche Regeln wie oben (Verlauf bleibt, laufender Termin wird gekürzt).

**Event IDs are now tracked** in `state.plans.by_target[id].child_event_ids`. `create_event()` returns the Google Calendar event ID; `delete_event_by_id()` deletes by exact ID (404/410 = no-op success); `update_event_description()` patches only the description without touching title/time/reminders.

**Orphan-Cleanup (vor Sync):** `cleanup_untracked_charging_events` scannt einmal pro Lauf alle `#charging`-Events im 14-Tage-Fenster und löscht alle, deren ID nicht in `state.plans.by_target` als `child_event_ids` getrackt ist. Schützt gegen Duplikate, wenn `state.json` verloren ging (manuelles `rm`, Schema-Bump, Crash) oder ein vorheriger Delete fehlschlug. Kostet einen List-Call pro Lauf — vernachlässigbar gegen den Schutz-Wert.

## Ladeprotokoll und Ist-Kosten (`metering.py`, seit 2026-12-04)

Optional `HOMEASSISTANT.energy_entity_id` (fortlaufender Zähler in kWh; Referenz-Setup `sensor.keba_p30_total_energy`, `state_class: total_increasing`, Auflösung 0,01 kWh). `main._measure_energy` liest ihn jeden Lauf VOR `_drive_charging` mit eigenem Zeitstempel (`now_local()` beim Lesen, nicht Laufbeginn). `record_reading` verteilt die Differenz zum letzten Stand zeitanteilig auf die Viertelstunden des Intervalls (Lauf um :00:05 → 5 s gehen in die neue Viertelstunde) und bewertet sie mit `tibber_slot_prices(tibber_prices)`. Ohne Preis → `unpriced_kwh`. Zähler gesunken → Neustart der Messung, Lesefehler → Differenz wandert in den nächsten Lauf. Ausgabe: `charging_log.csv` (base_dir, gitignored, Zeile je Intervall × Viertelstunde) und `state.energy.slots` (3 Tage).

Geplante Werte je `#charging`-Termin: `state.energy.events` (Ledger, nur mit Energiezähler an `sync_charge_plans`/`discard_charging_events_for_targets` übergeben). `note_event` beim Anlegen, `extend_event` beim Verlängern eines laufenden Termins (bisher geplanter Anteil bis jetzt + neuer Rest), `cut_event` beim Kürzen (anteilig) oder Löschen, `forget_event` im Orphan-Scan. `finalize_charging_events` (nach dem Kalender-Sync) schreibt Titel `🔋 <Auto> geladen: X kWh, Y € (Ø Z ct) #charging` und Beschreibung (Ist, „Geschätzt vorab“, je Viertelstunde kWh × Preis), sobald `last_reading_at >= end`; `finalized_end` verhindert Wiederholung, eine spätere Verlängerung setzt es zurück. Der Hashtag bleibt, der Orphan-Scan sieht vergangene Termine nicht (timeMin=now). Nach `KEEP_EVENTS` (2 Tage) fällt ein Eintrag weg, auch wenn der Patch nie klappte. Die wenigen Sekunden Ladung nach Blockende bis zum Abschalten stehen nur im Protokoll.

## Tibber + Vorhersage events sync (Hash-Diffing + Hashtag-Delete)

`#Tibber` und `#Vorhersage` haben jeweils einen `state.tibber_events` bzw. `state.forecast_events` `CalendarEventsCache` mit `events_hash` (das nie gelesene Feld `event_ids` entfiel 2026-11-25; `load_state` ignoriert es in alten Dateien). Bei jedem Lauf:

1. Hash über die aktuellen Tibber-Dicts (`startsAt | total | level`) bzw. Forecast-UnifiedPrices (nach `apply_dynamic_levels`).
2. Wenn `cache.events_hash == new_hash` → **0 Calendar-API-Calls.**
3. Sonst: `delete_events_matching(now-1d, now+3d, "#Tibber")` bzw. `delete_events_matching(now, now+horizon, "#Vorhersage")` — löscht ALLE Events mit dem Hashtag im Fenster. Danach frisch anlegen, neuen Hash speichern.

**Warum Hashtag-Delete statt per-ID-Delete** (Refactor 2026-05-29): Per-ID-Delete + separates `cleanup_untracked_events` brachte Duplikate nicht zuverlässig weg — Failed-Delete in einem Zyklus + Hash-Wechsel im nächsten Zyklus → die Orphans blieben hängen (besonders wenn ihr `end_time < now`, dann findet `list_events_matching` mit `timeMin=now` sie nicht). `delete_events_matching` mit weitem Fenster räumt alles auf, was den Hashtag hat — gleichzeitig Sync und Garbage-Collection. Kosten: 1 List-Call + N-Deletes pro Hash-Wechsel (statt nur N per-ID-Deletes), aber Hash-Wechsel passiert nur ~2-3×/Tag.

**Trade-off:** zwischen zwei Hash-Wechseln können externe Duplikate (manuell erstellte, durch andere Tools) ~12 h überleben. Akzeptabel — wir kontrollieren die `#Tibber`/`#Vorhersage`-Tags exklusiv.

**Pagination** (Bug 2026-05-25): `delete_events_matching` und `list_events_matching` paginieren via `nextPageToken` (default 250 Events/Page). Ohne wären Events jenseits Page 1 unsichtbar → kumulierte Duplikate über Wochen.

**Per-Event try/except in `delete_events_matching`** (Bug 2026-05-29): vorher war das `except HttpError` *außerhalb* der Delete-Schleife. Ein einzelner failed Delete (500, Quota, transient) brach den ganzen Loop ab → alle nachfolgenden Duplikate blieben für immer im Kalender. Jetzt pro Event try/except, 404 zählt als Erfolg (idempotent).

**Forecast-Cleanup auch bei leerem `forecast_only`** (Bug 2026-05-29): main.py rief `sync_forecast_events` nur auf, wenn `forecast_only` non-empty war. Konsequenz: wenn Tibber den gesamten Horizont abdeckte ODER der Forecast-Provider länger ausfiel, blieben alte `#Vorhersage`-Events ewig im Kalender. Jetzt wird `sync_forecast_events` immer aufgerufen; bei leerem Input + vorhandenem Cache räumt die Funktion alle alten Events auf und setzt den Cache zurück.

**Server-TZ vs Tibber-TZ** (Bug 2026-05-29): Wenn der Cron auf einem UTC-Server läuft (Default bei Linux ohne `TZ`, Docker), liefert `datetime.now().astimezone()` UTC. Tibber-Preise sind CEST/CET (+02 / +01). Der `now`-Wert wird für Day-Iso (`_today_iso(now)`) und Delete-Fenster (`now - 1d`) benutzt — beide Berechnungen geraten dann in der Nacht-Lücke (00:00 CEST = 22:00 UTC vortags) durcheinander. Symptom: Events von gestern-Nacht (CEST) bleiben übrig, weil ihr `end` in UTC vor `now - 1d UTC` liegt. **Workaround im Code**: Delete-Fenster auf `[now - 2d, now + 4d]` für `#Tibber` und `[now - 1d, now + horizon]` für `#Vorhersage` aufgeweitet. **Empfehlung für Cron**: `TZ=Europe/Berlin python tibber-to-google-calendar.py` setzen, dann fallen alle Day-Boundaries mit Tibbers Tagesgrenzen zusammen.

**Day-Rollover für #Tibber/#Vorhersage** (Bug 2026-05-29): `TibberCache` hat zusätzlich `yesterday_date` + `yesterday_prices`. Bei Tagewechsel rotiert `_store_prices` den alten `today_*` nach `yesterday_*` bevor er überschrieben wird. `_merge` gibt yesterday + today + tomorrow zurück. Damit überleben Preisperioden, die über Mitternacht spannen (CHEAP 22:00 day-1 bis 03:00 day), den Tagewechsel — Hash bleibt stabil, Calendar-Event behält seine ID und visuelle Spannung. Yesterday wird automatisch geleert wenn cache.today_date >1 Tag alt war (Skript war pausiert) oder wenn cache.yesterday_date sich auf vorgestern oder älter bezieht. Stale `tomorrow_*` beim Tagewechsel wird auch geleert, bis frische Daten nach 13:00 nachkommen.

Vorher (Phase 1): jeder Cron-Tick löschte und erstellte alle `#Tibber`-Events neu (bei 96 Läufen/Tag ~800-1600 Calendar-API-Calls/Tag für identische Daten). Jetzt nur noch bei tatsächlich geänderten Tibber-Preisen — meist 2× pro Tag (heute-Refresh + tomorrow-Refresh um ~13:00).

`_build_tibber_event` und `_build_forecast_event` leben jetzt in `price_events_sync.py` (waren vorher in `main.py`). Beim Refactor: keine inhaltliche Änderung an Title/Description außer der bereits in diesem Run gemachten Cleanup-Korrektur (kWh statt irreführendes Wallbox-kW im Block-Eintrag).

**`#charge` event description gets overwritten on every plan change**. The user is warned in the README not to put anything important there.

## Hardware control (Home Assistant)

Phase 7 schaltet die Wallbox über HA. Default ist `HOMEASSISTANT.enabled=false` — explizites Opt-in nötig.

- **`_drive_charging` in `main.py`** wird nach der Planung, aber VOR dem Kalender-Sync aufgerufen (seit 2026-11-25). Iteriert alle Plan-Blöcke; wenn `block.start <= now < block.end` für mindestens einen Block, soll geladen werden (ON), sonst OFF.
- **Idempotenz**: `state.hardware.last_charging_state` trackt den letzten gesetzten Wert. Jeder Lauf liest zusätzlich den Schalter in HA (`get_state`); weicht er ab, gilt der HA-Wert als `last`. Geschaltet wird nur, wenn `last != desired` — typischerweise 0-2 Schalt-Calls pro Tag. Grund (2026-10-25): Der Notaus legte den Schalter um, das Skript glaubte weiter an `on` und zog nie nach. Ist HA nicht lesbar, bleibt es bei `state.hardware`.
- **Schalt-Endpoint**: `POST /api/services/input_boolean/turn_on|turn_off` mit Body `{"entity_id": "..."}`, `Authorization: Bearer <token>`.
- **Fehler-Verhalten**: HA-Fehler werden geloggt aber crashen nichts. Bei Fehler bleibt `state.hardware.last_charging_state` unverändert → nächster Lauf versucht es erneut.

**Kalender-Ausfall** (seit 2026-11-25): `load_charge_targets`/`load_tagged_periods` werfen `CalendarUnavailable` (`gcal/events.py`), statt bei einem Fehler eine leere Liste zu liefern. Vorher ließ ein einzelner 503 alle Ladeziele bzw. `#noauto`-Termine für einen Lauf verschwinden (`#charging`-Termine gelöscht, Auto-Planung sprang ein), und ein DNS-Fehler brach den Lauf vor Schaltung und Heartbeat mit Traceback ab. Jetzt: keine Neuplanung, `main._stored_plans` baut die Pläne aus `state.plans.by_target[*].plan_snapshot` (`ChargePlan.from_dict`), `_drive_charging` schaltet danach, der Kalender-Sync entfällt für diesen Lauf. Dasselbe gilt ohne Preise und ohne `service_account.json`. Alle Kalender-Funktionen fangen `CALENDAR_ERRORS` (HttpError, httplib2, google.auth, OSError); list/delete/patch laufen mit `num_retries=NUM_RETRIES`, insert bewusst nicht (Duplikat-Risiko). Legt der Preis-Sync nicht alle Termine an, speichert er keinen Hash (`_incomplete`), der nächste Lauf wiederholt. Unerwartete Ausnahmen brechen weiterhin ab, dann bleibt der Heartbeat aus und der Notaus greift.

**Software-Heartbeat (optional, empfohlen)**: wenn `HOMEASSISTANT.heartbeat_entity_id` gesetzt ist, schreibt jeder Lauf den aktuellen Timestamp in eine `input_datetime`-Entity. Eine User-Automation in HA kann dann z.B. die Wallbox abschalten wenn der Heartbeat älter als 20 min ist. Das Notaus-Template vergleicht `last_changed` der Entity, NICHT ihren Wert/`timestamp`-Attribut: `input_datetime` speichert naive Lokalzeit, in der doppelten Stunde der Winterzeit-Umstellung (2026-10-25, 02:00 CET) wurde „02:00:01“ als CEST gelesen, der Heartbeat sah 1 h alt aus und der Notaus löste aus. Pragmatischer Ersatz für den fehlenden KEBA-Hardware-Watchdog (siehe TODO.md).

Endpoint dafür: `POST /api/services/input_datetime/set_datetime` mit Body `{"entity_id": "...", "datetime": "<ISO>"}`.

**Ladesteuerung-Schalter (nur HA-seitig):** `input_boolean.tibber_charging_control` gehört dem User, das Skript kennt ihn nicht. Die HA-Automation „Tibber: Wallbox-Freigabe" (README Schritt 5) fasst die KEBA nur an, wenn er `on` ist; beim Umschalten auf `off` gibt sie die Wallbox frei („Sofort laden"). Grund: Bei aktiver Steuerung sperrt `_drive_charging` die Wallbox immer, wenn kein Ladeblock anliegt, ohne `#charge`-Termin würde das Auto also nie laden. Notaus-Template nutzt `state_attr(..., 'timestamp')`, weil `as_datetime(state)` naiv ist und mit dem aware `now()` nicht subtrahierbar.

**Steckerstatus aus der Wallbox:** optional `HOMEASSISTANT.plug_entity_id` (z.B. `binary_sensor.keba_p30_plug`). `_apply_plug_sensor` in `main.py` ersetzt damit `VehicleStatus.is_connected` direkt nach `fetch_status_with_cache` (der Cache in `state.vehicle` behält den Provider-Wert). Tibber meldete den Stecker im Test rund 2 h verzögert. Bei Lesefehler oder Wert ≠ `on`/`off` bleibt der Provider-Wert. Meldet der Sensor `off`, plant der Planer ab dem nächsten Slot (siehe „Auto nicht eingesteckt“ unter Charge target events).

**Referenz-Setup:** HA als Docker-Container (ohne Supervisor) auf einem Linux-Server im Heimnetz, auf dem auch das Skript per Cron läuft; KEBA P30 c-series über die Legacy-Integration `keba` (Entities `*.keba_p30_*`). Helfer und Automationen lassen sich per HA-API anlegen (Websocket `input_boolean/create` etc., REST `POST /api/config/automation/config/<id>`, IDs `tibber_charging_wallbox`, `tibber_charging_notaus`, `tibber_charging_push`; Push über `notify.mobile_app_<gerät>`, Trigger `binary_sensor.keba_p30_charging_state` mit 1 min Entprellung). Konkrete Hostnamen/IPs/Geräte gehören NICHT in dieses öffentliche Repo. Skript nie parallel auf zwei Rechnern laufen lassen (Tibber-Refresh-Token-Rotation). macOS: Cron darf ohne Festplattenvollzugriff nicht auf `~/Documents` zugreifen (`PermissionError` beim venv-Start), deshalb Betrieb auf Linux.

**Erfahrung aus dem Schalttest 2026-10-19:** `keba.disable` zeigt die KEBA als „authorization rejected“. Ein anschließendes `keba.enable` startet beim eingesteckten Tesla sofort einen Ladevorgang, auch wenn er vorher nur auf „ready for charging“ stand. Ein Ladeplan im Auto oder Tibbers Smart Charging kollidiert mit dem Skript und muss aus sein.

## Tibber Data API

Zweite Tibber-API neben der Preis-GraphQL-API: `data-api.tibber.com`, OAuth2 statt statischem Key. Liefert u.a. Daten von Fahrzeugen, die im Tibber-Konto verbunden sind: Capabilities `storage.stateOfCharge`, `storage.targetStateOfCharge`, `connector.status`, `charging.status` (Werte `connected|disconnected|unknown` bzw. `charging|idle|unknown`), `range.remaining` (Meter). Live verifiziert 2026-10-19 mit Tesla Model 3. Kostenloser Ersatz für Tessie, genutzt vom Vehicle-Provider `tibber` (siehe unten).

- **Config**: optionaler Block `TIBBER_DATA_API` (`client_id`, `client_secret`, `redirect_uri`) → `Config.tibber_data_api` oder `None`.
- **Einrichtung**: `scripts/tibber_data_auth.py` macht den Authorization Code Flow mit PKCE (lokaler Empfänger auf der Redirect-Adresse, Fallback: Callback-URL einfügen) und listet danach alle Geräte mit Details. Gibt nie Tokens aus.
- **Tokens**: `tibber_data_token.json` (gitignored, 0600, atomar geschrieben). Bewusst NICHT in `state.json`, weil `state.json` jederzeit löschbar sein soll. Access-Token ~1 h, Refresh-Token ~30 Tage und evtl. single-use, deshalb wird jedes neue Refresh-Token sofort persistiert. `TibberDataClient.get()` erneuert 120 s vor Ablauf und bei einem 401 einmal mit Retry. Abgelehnter Refresh → `TibberDataAuthError` (Hinweis auf erneute Einrichtung).
- **Endpunkte**: `GET /v1/homes` → `{"homes": [{id, name}]}`, `GET /v1/homes/{homeId}/devices` → `{"devices": [{id, externalId, info, supportedHistory}]}` (OHNE Capabilities), `GET /v1/homes/{homeId}/devices/{deviceId}` → Details inkl. `capabilities`, `attributes`, `status.lastSeen`. Fahrzeuge erscheinen unter jedem Home. Die Geräte-`id` ist base64 von `"<marke> vehicle:<uuid>"` (z.B. `tesla vehicle:…`, `offline vehicle:…` für manuell angelegte Autos); daran erkennt `vehicle/tibber._is_vehicle` Fahrzeuge in der Liste.
- **Headless**: `--headless` gibt nur den Link aus und erwartet die Rückleitungs-Adresse per Einfügen. Alternative: SSH-Tunnel auf den Redirect-Port. Token-Datei NICHT auf zwei Rechnern parallel nutzen (Refresh-Token-Rotation sperrt den jeweils anderen aus).

## Vehicle telemetry layer

Real-time SoC and cable-connection status feed into the planner (Phase 5+). Three providers:

- **`TibberVehicleProvider`** (empfohlen, `VEHICLE.provider = "tibber"`): liest das im Tibber-Konto verbundene Fahrzeug über die Tibber Data API. 3 GET-Calls pro Lauf (Homes, Geräteliste, Details), kein Wake, kein Abo. Auswahl über `VEHICLE.tibber_vehicle_id` = `externalId` (bei Tesla Teslas interne Fahrzeug-ID, NICHT die VIN) oder Tibber-`id`; Pflicht, sobald mehrere Fahrzeuge im Konto sind (Fehlermeldung listet die Kandidaten). `connector.status == "unknown"` zählt als nicht eingesteckt, `charging.status == "charging"` impliziert eingesteckt. `last_updated_at` = `status.lastSeen` (Tibbers letzter Kontakt zum Auto, kann Stunden alt sein). Braucht `base_dir` für die Token-Datei, daher `fetch_status_with_cache(state, config, now, base_dir)`. `TibberDataAuthError` ist ein `RuntimeError` und läuft damit in den normalen Backoff.

- **`ManualVehicleProvider`** (default): reads `manual_soc`, `manual_connected`, `manual_charging` from `config.json` `VEHICLE` block. Useful for setup without a third-party account, for tests, and for dry-run planning with a hypothetical SoC.
- **`TessieVehicleProvider`** (opt-in): calls `GET https://api.tessie.com/{vin}/state?use_cache=true` with `Authorization: Bearer <token>`. **Always uses `use_cache=true`** — Tessie's internal cache is read without waking the car, which is the Vampire-Drain guard for V1. We never call `/wake` or non-cached endpoints. SoC is read from `charge_state.battery_level`, connection from `charge_state.conn_charge_cable` + `charging_state`.
- Parsing is defensive: empty/partial payloads raise `RuntimeError` with a hint about VIN/token validity.

`fetch_status_with_cache(state, config, now)` in `vehicle/cache.py` wraps both:
- Each run hits the provider (Tessie's cached endpoint is cheap; Manual is local).
- On `RequestException` or parse error: exponential backoff 5 min → 10 → 20 → 40 → 60 (capped at 1 h). Last known status is returned from `state.vehicle.last_status` until the next success.
- `last_status` is persisted as a dict in `state.json` and survives crashes.
- Provider switch and re-config trigger a fresh fetch on next run (no migration needed — additive schema).

Phase 4 currently only **logs** the status (`🚗 Auto: SoC=N%, connected=…, charging=…`). The planner in Phase 5 will consume `VehicleStatus`. The vampire-drain rule from the original concept (only query when HA reports connected) is replaced here by always-cached Tessie polling — no need for an HA dependency in V1.

## Charge target events (`#charge`)

Input events the user creates to specify charge deadlines. Read but never modified by Phase 3; Phase 6 will overwrite their `description` with the computed plan.

**Title spec** (parsed by `gcal/charge_targets.parse_title`):
- Must contain a `#charge` hashtag, case-insensitive, **exact-word** match (so `#charging` does **not** match — important, since that's our own output tag).
- Must contain a percent value: 1–3 digits + optional whitespace + `%`. Optional brackets allowed: `[80]%`, `[ 80 ] %`. Examples that all parse to 80: `80% #charge`, `80 % #charge`, `80%#charge`, `[80]% #charge`, `Drive to work 80% #charge`, `#charge 80%`.
- Optional second hashtag → `car_id` (lowercased). `80% #charge #model3` → `car_id="model3"`.
- Multiple percent values or multiple non-`#charge` hashtags → first one wins, warning recorded in `ChargeTarget.parse_warnings`.
- SoC outside 1–100 → target is rejected (logged, skipped).

**km-Ziele** (seit 2026-10-26): Statt `%` geht `150km` (`_KM_RE`, `parse_km`), gemeint als Fahrstrecke. `load_charge_targets` setzt dann `target_km` und `target_soc=0` als Platzhalter; `main._resolve_km_targets` rechnet direkt nach dem Laden um: `ceil(km / km_pro_%) + CHARGING.km_reserve_soc` (Default 20), max. 100. km pro % live aus `VehicleStatus.range_km` (Tibber `range.remaining` in Metern) ÷ SoC, ab SoC 10; sonst `VEHICLE.range_km_at_100`; ohne beides fällt das Ziel weg. % und km im Titel → % gilt. `ChargePlan.target_km` steht nur in der Terminbeschreibung („→ 56% (für 150 km)“).

**Ort-Ziele** (seit 2026-10-26): Weder % noch km im Titel, aber `event.location` → `ChargeTarget.location`, `target_soc=0` als Platzhalter. `main._resolve_location_targets` (vor `_resolve_km_targets`) holt über `routing.distance_km` die einfache Strecke ab Zuhause (`ROUTING.home_latitude/longitude` → `home_address` → `FORECAST`-Koordinaten), × 2 bei `ROUTING.round_trip` (Default), aufgerundet → `target_km`. Öffentliche Nominatim-/OSRM-Instanzen, fair use: eigener User-Agent, max. 1 Nominatim-Anfrage/s, Cache in `state.routing` (Erfolg 30 Tage, Fehler 6 h, `prune_cache` räumt ab). Ohne Entfernung fällt das Ziel weg.

**Deadline = `event.start`** (user decision 2026-05-20). The car must reach `target_soc` *by* event start. `event.end` is ignored. All-day events have no `dateTime`, so they're skipped with a warning.

**Conflict detection** (`detect_conflicts`): V1 is single-car, so any two targets with identical deadlines are flagged. Only equal-deadline conflicts here — real charge-window overlaps emerge after Phase 5 planning and are handled separately.

**Mehrere Kalender** (seit 2026-10-19): `CHARGING.target_calendar_ids` (Tuple, leer = nur `GOOGLE_CALENDAR_ID`). `_plan_charge_targets` sammelt aus allen, dedupliziert per Event-ID, sortiert nach Deadline und liefert `(plans, targets_by_id)`. `ChargeTarget` trägt `calendar_id` und `writable` (aus `accessRole` der events.list-Antwort: writer/owner). `sync_charge_plans(..., targets_by_id=...)` legt `#charging` immer in `GOOGLE_CALENDAR_ID` an, patcht die Plan-Beschreibung aber im Quell-Kalender und nur bei `writable`. Preise (`#Tibber`/`#Vorhersage`) gehen seit 2026-10-23 in `PRICE_CALENDAR_ID` (`Config.prices_calendar_id`, leer → `GOOGLE_CALENDAR_ID`). Bei Kalenderwechsel setzt `main._reset_caches_on_calendar_change` getrennt zurück: `state.calendar_id` → `plans.by_target`, `state.price_calendar_id` → `tibber_events` + `forecast_events` (fehlt `price_calendar_id` in alter state.json, gilt `calendar_id` als bisheriger Preis-Kalender). Alte Termine im vorherigen Kalender werden nicht aufgeräumt. `None` (alte state.json) gilt NICHT als Wechsel.

**Sperrzonen (`#nocharge`)**: `load_blocked_periods` liest `#nocharge`-Termine (exaktes Hashtag-Wort, case-insensitive) aus denselben Kalendern wie die Ladeziele; ganztägige Termine gelten von 00:00 lokal bis 00:00 des End-Datums. `LinearStrategy.plan(blocked=...)` verwirft jeden Sub-Slot, der eine Sperrzone berührt. `#nocharge` ist kein `#charge`-Ziel (Hashtag `nocharge` ≠ `charge`). Tests: `conftest.py` patcht `main.load_blocked_periods` per autouse-Fixture auf `[]`.

**`#noauto` / `#auto`-Zeiträume** (seit 2026-11-09): `load_auto_periods` (über `load_tagged_periods`, wie `#nocharge`) liefert `(auto, noauto)`. `#noauto` sperrt nur die Auffüllung der Auto-Planung: `LinearStrategy.plan(fill_blocked=...)`, Mindestziele (`targets_as_minimum`) dürfen dort weiter laden. Bei `auto_plan_enabled=false` läuft die Auto-Planung trotzdem, wenn ein `#auto`-Termin das Preisfenster berührt; gesperrt ist dann alles außerhalb der `#auto`-Termine (`main._gaps`), `#noauto` gewinnt. Ein nicht machbarer Auto-Plan loggt nur INFO (sonst WARNING bei jedem Cron-Lauf im Urlaub). Grund: Urlaub mit eingestecktem Auto, die Auto-Planung lud zum günstigsten Preis der nächsten Woche statt kurz vor der Rückkehr. Eine erste Variante (`#noauto` am Rückkehr-`#charge`-Ziel, 60 Tage Vorschau) wurde zugunsten des Zeitraums verworfen. Tests: `conftest.py` patcht `main.load_auto_periods` auf `([], [])`.

**Ausnahme „außergewöhnlich günstig“** (`tibber/history.py`): Im `#noauto`-Zeitraum bleiben Preis-Slots mit `total ≤ cheap_threshold(...)` frei (`main._expensive_parts`). Schwelle = Quantil `CHARGING.noauto_cheap_percentile` (Default 5, 0 = aus) der letzten 720 Tibber-Stunden (`priceInfo.range(resolution: HOURLY, last: 720)`), gecacht in `state.price_history` (`fetched_at`, `prices`, `failed_at`), Refresh alle 24 h, nach Fehler frühestens nach 1 h, unter 168 Stunden keine Schwelle. Abgerufen nur, wenn ein `#noauto`-Termin oder ein Ladeziel hinter dem Preisfenster vorliegt. Grund: Preise jenseits von 7 Tagen sind unbekannt; eine feste ct-Schwelle passt nicht zu allen Jahreszeiten (Sommer 20 ct günstig, Winter 30 ct). Gemessen 2026-11-09: P5 = 22,3 ct, Median 45,4 ct. Prognose-Preise enthalten den Risikoaufschlag und erreichen die Schwelle daher seltener (gewollt).

**Auto nicht eingesteckt**: `_apply_plug_sensor` setzt `VehicleStatus.connection_from_wallbox=True`. Nur dann (Wallbox meldet `off`) plant `_plan_charge_targets` mit `skip_current_slot=True`: Der laufende Slot entfällt, der Plan rückt jeden Lauf eine Viertelstunde weiter, die Wallbox bleibt aus. `_retire_child` kürzt laufende Termine auf den Beginn des laufenden Slots und löscht Termine, die erst darin beginnen, damit der Kalenderverlauf nur echte Ladezeiten zeigt. Mit Tibber-Steckerstatus allein wird nicht verschoben (bis zu 2 h Verzögerung).

**Erinnerung „Kabel vergessen“** (`main._remind_unplugged`, nach `_drive_charging`): Mit `HOMEASSISTANT.notify_service` einmal pro Abend Push über `HomeAssistantClient.notify` (`POST /api/services/notify/<name>`), beim ersten Lauf ab `unplugged_reminder_time` (lokal, Default 21:00), wenn die Wallbox `off` meldet (`connection_from_wallbox`) und ein Block vor Erinnerungszeit + `UNPLUGGED_REMINDER_WINDOW` (12 h) liegt. Bewusst abends statt kurz vor dem Block (nachts nutzlos) oder beim Abstecken (dann fährt man gerade los). Merker: `state.hardware.last_unplugged_reminder` (lokales Datum). Nach Mitternacht wird nicht mehr erinnert.

**Lookahead window**: `CHARGING.target_lookahead_days` (Default 30, vorher fest 7) gilt für `#charge`, `#nocharge` und `#noauto`/`#auto`.

**Schätzpreise hinter dem Preisfenster** (`prices/estimate.py`, seit 2026-11-21): Liegt ein offenes Ziel (`target_soc > SoC`) hinter dem Preisfenster, hängt `main._extend_with_estimates` Schätzpreise je Viertelstunde (Stundenpreis aus dem Verlauf) bis zur spätesten solchen Deadline an `merged_prices` an und verschiebt `window_end` dorthin; danach läuft alles wie gehabt (Mindestziel, Auto-Plan, `#noauto`-Sperre). Schätzung: die letzten `REPLAY_DAYS` = 14 Tage des Tibber-Verlaufs zyklisch fortgeschrieben (t → t − 14 d, − 28 d …, erhält Tagesprofil und Streuung) + `ESTIMATE_PENALTY` 2 ct (bis 2026-11-26 5 ct; Rückvergleich über rund 460 simulierte Urlaube 2023-2026: 2 ct schlagen 5 ct und 10 ct, ganz ohne Aufschlag wartet der Planer im Herbst zu lange; ein Jahreszeiten-Faktor brachte nur rund 0,1 ct/kWh und wurde nicht gebaut), `source="price_history"`. Nur für die Planung, nicht für `#Vorhersage`-Termine. Verlauf aus `tibber/history.recent_prices` (`state.price_history.prices` = `[[startsAt, total], …]`, alter Cache nur mit `totals` gilt als veraltet). Grund: Urlaub 12.11.–02.12. mit 100-%-Ziel am 03.12.; die `#noauto`-Schwelle (P5 der letzten 30 Tage, 22,8 ct) hing an windigen Herbsttagen, Stunden um 30 ct blieben ungenutzt, danach kosteten sie 37 ct. Tests: `conftest.py` patcht `main.recent_prices` auf `[]`.

## Dashboard (seit 2026-12-11)

Webseite im Heimnetz statt Kalendersuche nach günstigen Zeiten. Zwei Teile:

- **`dashboard.json`** (base_dir, gitignored): `main._write_dashboard` schreibt sie jeden Lauf nach `_drive_charging` atomar (`dashboard/snapshot.py`). Inhalt: Preise genau so, wie der Planer sie benutzt hat (Tibber + umgerechnete Prognose + Schätzpreise hinter dem Fenster), Pläne (`ChargePlan.to_dict()` + `summary` + `total_cost_eur`), Zeiträume `nocharge`/`noauto`/`auto`, Fahrzeug, Wallbox, Fehlerstände, `cheap_phases`. Die Werte kommen über den optionalen Parameter `context` von `_plan_charge_targets` (Preise inkl. Schätzung, `window_end`, Zeiträume, `noauto_threshold`). Ohne Neuplanung (Kalender nicht lesbar) gibt es nur `merged` und die gespeicherten Pläne ohne Titel, `replanned=false`. Ein Fehler beim Schreiben loggt nur eine Warnung.
- **Günstige Phasen** (`cheap_phases`): Viertelstunden ab jetzt mit Preis ≤ min(25-%-Quantil, Median − 0,5 ct) aller kommenden Preise; teurere Lücken bis 2 Viertelstunden werden überbrückt, Phasen unter 30 min fallen weg, die drei mit dem niedrigsten Ø-Preis bekommen `best`. Die Median-Bedingung verhindert, dass bei fast flachen Preisen alles „günstig“ ist (das Quantil allein lag dann auf dem Normalpreis). Quelle der Phase = unsicherste enthaltene (Tibber < Prognose < Schätzung).
- **Webserver** (`dashboard.py` → `dashboard/server.py`): nur Standardbibliothek, liefert `/` und `/api/snapshot`, sonst 404 (keine Dateiauslieferung aus dem Repo). Mit `DASHBOARD.password` Anmeldung über `/login`: Cookie `laden_session` (`<Ausstellzeit>.<HMAC>`, 365 Tage, HttpOnly, SameSite=Lax), Geheimnis in `dashboard_secret` (base_dir, 0600, gitignored); Passwortwechsel oder Löschen der Datei meldet alle Geräte ab. Grund: iOS vergaß Basic Auth bei jedem Neustart der Web-App. Basic Auth gilt weiter (Skripte), sendet aber kein `WWW-Authenticate` mehr; ohne Anmeldung leitet `/` auf `/login` um, `/api/*` antwortet 401 (die Seite springt dann zur Anmeldung). Nach 5 Fehlversuchen je IP 60 s Pause. Die Seite rendert das Diagramm selbst als SVG (keine CDN-/Fremdbibliotheken) und lädt jede Minute neu; „Alles“ nur, wenn Preise über 7 Tage hinaus reichen (Schätzpreise für ein Ladeziel); Umschalter 60m / 15m (Standard 60m = Stundenmittel, Quelle = unsicherste der Stunde, gemerkt in `localStorage`). Referenz-Setup: systemd-Benutzerdienst `tibber-dashboard.service`, Port 8130. Icons (`static/icon-*.png`, `icon.svg`) und `manifest.webmanifest` liefert der Server ohne Passwort (Browser holen Manifest und apple-touch-icon teils ohne Anmeldedaten); neu erzeugen mit `python3 scripts/make_icons.py` (braucht Pillow). Manifest bewusst `display: browser`: Basic Auth im Vollbild-Modus von iOS ist unzuverlässig.

- **Statistik** (`/api/stats`, `dashboard/stats.py`): aus `charging_log.csv` (Viertelstunden aufsummiert, Ladevorgang endet nach > 30 min Pause, unter 0,1 kWh = Rauschen) und `price_archive.csv`. „Ø Strompreis“ = zeitgewichteter Mittelwert aller Tibber-Preise; die Ersparnis (`(Ø Strom − Ø Laden) × kWh mit Preis`) vergleicht nur mit Tagen ab Beginn des Ladeprotokolls, sonst blähte ein teurer Monatsanfang sie auf (Dezember 2026: 8,85 € statt 2,52 €). Grundgebühr/Tibber-Beitrag nicht enthalten. Zwischengespeichert nach mtime der beiden Dateien.
- **Preisarchiv** (`prices/archive.py`, `price_archive.csv`, gitignored): `main._archive_prices` hängt jeden Lauf Tibber-Preise an, die neuer sind als der letzte Eintrag (Spalten start, total, minutes). Fehlt die Datei oder klafft eine Lücke vor dem ersten Tibber-Preis, holt `recent_prices` den Stundenverlauf. Tibber liefert höchstens 744 Stunden (`range(last: N)` mit N = 8760 oder 20000 → 744, geprüft 2026-12-11), älteres ist nicht nachholbar.
- **Aktionen** (`dashboard/actions.py`, `POST /api/actions`, `POST /api/actions/delete`): legen Termine im ersten Ladeziel-Kalender an (`targets_or(GOOGLE_CALENDAR_ID)[0]`): `"<soc>% #charge"` (15 min, Beginn = Frist), `"Nicht laden #nocharge"`, `"Auto-Planung aus #noauto"`. Bewusst keine zweite Steuerung: Die Planung bleibt unverändert, die Aktion steht im Kalender. Gelöscht werden nur Termine aus `dashboard_actions.json` (selbst angelegt), nie fremde. Danach startet `trigger_run` das Skript im Hintergrund (Ausgabe in cron.log; hält Cron den Lock, beendet es sich). Schutz: POST nur mit `DASHBOARD.password`, nur `application/json` und Origin = eigener Host (kein CSRF über fremde Formulare), Body ≤ 4 KB, Frist ≤ 60 Tage, Zeitraum ≤ 31 Tage. Im Diagramm zieht man mit der Maus einen Zeitraum auf („Hier laden“ belegt das Ladeziel mit dem Ende vor), jede günstige Phase hat „Hier laden“.
- **Kalender-Ausfall** (`main._track_calendar_health`, `state.health`): Ist der Kalender nicht lesbar (CalendarUnavailable oder Anmeldung fehlgeschlagen), merkt sich der State den Beginn; ab `CALENDAR_ALERT_AFTER` (2 h) einmal Push über `HOMEASSISTANT.notify_service`, bei Erholung Entwarnung. Grund: 08.–11.12.2026 war der Kalender wegen fehlender IPv6-Verbindung des Servers nicht lesbar, drei Tage ohne Neuplanung, nur im cron.log sichtbar. Fehlgeschlagener Push wird im nächsten Lauf wiederholt.

## Conventions

- **Logs and code comments are in German.** Keep them in German when editing existing code; don't translate them.
- Default log level is `WARNING` (in `main.DEFAULT_LOG_LEVEL`) to keep cron silent. Use `--debug` / `--log-level` instead of editing the constant.
- Secrets (`config.json`, `service_account.json`, `your-client-secret.json`, `token.json`) are gitignored. `your-client-secret.json` and `token.json` are remnants from the older OAuth flow — current auth is Service Account only.
