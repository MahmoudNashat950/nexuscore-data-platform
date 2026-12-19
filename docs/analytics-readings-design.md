# ANA-001–002: Historical and Latest Readings Queries (Design)

- **Status:** OWNER-ACTIVATED (`DEC-DE-05`/`06`/`09` internal read-only Python queries via Roadmap V2) — **LOCAL IMPLEMENTATION COMPLETE (`V2-09`: `IMPLEMENTED / INTEGRATION_PENDING`)**; **NO API EXPOSURE** (`API-001–007` remains `BLOCKED`)
- **Roadmap item:** Order 24 (`ANA-001–002`, internal `analytics/readings.py` implemented; live PostgreSQL verification pending `V2-06`)
- **Baseline:** `feature/mqtt-subscriber` (`0200ba3`)

---

## 1. Existing Storage Foundation (Migrations 001–003)

- **`public.telemetry` (TimescaleDB hypertable partitioned by `timestamp`):**
  - Indexed by `(device_id, timestamp DESC)` and TimescaleDB's `timestamp` chunk index.
  - Stores `event_id`, `device_id`, `timestamp` (UTC event time), `ingested_at` (DB insert time), `sequence_number`, `device_type`, `measurements` (`JSONB`).
- **`public.device_state`:**
  - Keyed by `device_id`; updated by `save_telemetry()` only when `last_event_timestamp IS NULL OR last_event_timestamp < event.timestamp`.
  - Currently `connectivity_status` transitions from `'offline'` to `'online'` on newer telemetry, but no background job transitions stale devices back to `'offline'` yet (`OPS-002` pending).
- **`public.devices` + hierarchy (`rooms`, `floors`, `buildings`, `sites`, `tenants`):**
  - Provides mandatory `tenant_id` / `site_id` / room filtering.

---

## 2. `ANA-001`: Historical Readings Query Contract

1. **Mandatory scope and bounds:**
   - Every query must require `tenant_id` (enforced via `JOIN public.devices d ON d.device_id = t.device_id WHERE d.tenant_id = %s`) and optional `site_id`, `building_id`, `floor_id`, `room_id`, or `device_id` filters.
   - Require `start_time` and `end_time` (timezone-aware UTC `TIMESTAMPTZ`, `start_time < end_time`) with a bounded maximum window (e.g., `<= 90 days` aligned with target retention) and bounded page `limit` (e.g., default `100`, max `1000`).
2. **Timestamp and ordering semantics:**
   - Filter and order on `t.timestamp` (half-open `[start_time, end_time)`), enabling TimescaleDB chunk exclusion.
   - Use deterministic tie-breaking order: `ORDER BY t.timestamp DESC, t.event_id DESC` (or `ASC` when requested) with keyset cursor `(timestamp, event_id)` for pagination instead of deep `OFFSET`.
   - Expose `ingested_at` separately so callers can distinguish late-arriving historical data from real-time ingestion lag.
3. **Read-only execution:**
   - Analytical queries execute in `read_only = True` connections/transactions with parameterized queries (`%s`) and explicit `statement_timeout`.

---

## 3. `ANA-002`: Latest Readings and Freshness Semantics

1. **Source:** Query `public.device_state ds` joined to `public.devices d` (and `rooms`/`floors`/`buildings`) scoped by `d.tenant_id = %s`.
2. **Computed freshness (do not rely on `connectivity_status` alone):**
   - Because `OPS-002` offline detection is not yet implemented, `ds.connectivity_status` can remain `'online'` indefinitely after a device stops publishing.
   - Every `ANA-002` result must compute `age_seconds = EXTRACT(EPOCH FROM (NOW() - ds.last_event_timestamp))` and classify freshness at query time:
     - `never_seen`: `ds.last_event_timestamp IS NULL`
     - `fresh`: `age_seconds <= freshness_threshold_seconds`
     - `stale`: `age_seconds > freshness_threshold_seconds`
   - Expose both `last_event_timestamp` (device event time) and `last_seen_at` (server receipt time) alongside `connectivity_status`.
3. **Out-of-order protection:** Existing `save_telemetry()` guard (`last_event_timestamp < event.timestamp`) ensures historical backfills stored in `telemetry` do not overwrite newer `latest_measurements`.

---

## 4. Measurement Units & Domain Notes (`DEC-DE-06`)

Current POC schemas (`schemas.py`) and simulator (`simulator/telemetry.py`) produce unitless JSON numbers with the following implicit POC conventions (to be formally ratified in `DEC-DE-06`):

| Device type | Fields | Implicit POC unit / domain |
|---|---|---|
| `environmental_sensor` | `temperature`, `humidity`, `air_quality` | °C (`celsius`), `%RH`, simulator-specific / `unknown` (not asserted as ppm) |
| `energy_meter` | `power`, `voltage`, `current`, `energy` | W, V, A, cumulative kWh |
| `occupancy_sensor` | `occupancy`, `motion_detected` | boolean |
| `smart_lighting` | `brightness`, `light_status`, `power` | % (`0–100`), boolean, W |
| `hvac` | `temperature`, `mode`, `fan_speed`, `power` | °C, string mode, % (`0–100`), W |

---

## 5. Planned Verification & Pending Decisions

- **Planned query tests (when `analytics/` implementation is approved):**
  - Cross-tenant isolation (`tenant A` query returns zero rows for `tenant B` devices).
  - `[start_time, end_time)` window filtering, deterministic `(timestamp, event_id)` keyset pagination, and rejection of `start_time >= end_time` or over-limit bounds.
  - Out-of-order historical insert updates `telemetry` history without regressing `device_state.latest_measurements`.
  - Freshness classification (`never_seen` vs `fresh` vs `stale`) using explicit reference clock (`NOW()` / injected timestamp).
- **Pending decisions:** `DEC-DE-05` (freshness threshold per device type), `DEC-DE-06` (authoritative units/bounds), `DEC-DE-09` & `DEC-SW-07` (API exposure and auth context, keeping `API-001–007` `BLOCKED`).
