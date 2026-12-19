# DE-05: Retention, Offline Detection, Continuity Marker & Alerts Policy Design

- **Status:** PROPOSED DESIGN — **IMPLEMENTATION BLOCKED ON DE POLICY & SCHEMA APPROVALS (`DEC-DE-04`, `DEC-DE-05`, `DEC-DE-08`)**
- **Note:** Zero automated deletion, offline schedulers, alert tables, or new SQL migrations have been activated.

---

## 1. Automated Retention Activation (`DEC-DE-04` / `DB-013–015`)

- **Design Targets (Not Yet Activated):**
  - `public.telemetry`: 90 days raw retention (~77.76M rows at 100 devices / 10s interval).
  - `public.event_deduplication`: 90 days retention (must remain `>=` raw replay horizon so late replays are still deduplicated).
  - `public.telemetry_quarantine`: 30 days default, **strictly respecting `preserve_until IS NULL OR preserve_until <= NOW()`** holds.
- **Required Safety Gates Before Activation:**
  1. Owner sign-off on exact retention windows and backup/archive policy.
  2. Verified replay horizon & late-arrival bound (`event_deduplication` retention `>=` maximum permitted replay window).
  3. Isolated disposable TimescaleDB test verifying `drop_chunks` / batched deletes leave held quarantine rows (`preserve_until > NOW()`) untouched.
  4. Dry-run reporting mode before enabling destructive scheduling.

---

## 2. Offline-Transition Scheduler & Connectivity History (`OPS-002–003`, `OPS-005`)

- **Current Baseline:** `device_state.connectivity_status` transitions `'offline' -> 'online'` on newer telemetry, and `analytics/readings.py` computes event-time freshness (`fresh` / `stale` / `never_seen` / `clock_anomaly`) without mutating DB state.
- **Proposed Scheduler Semantics (Pending `DEC-DE-05`):**
  - Evaluate `NOW() - last_event_timestamp > threshold_seconds` per device type (POC default: `30s` for `10s` cadence).
  - Guard against late arrivals (`last_event_timestamp < event.timestamp` preserves monotonic state) and future clock anomalies (`event.timestamp > NOW() + skew_tolerance` flagged as anomaly, not fresh).
  - Keep **telemetry freshness** separate from future **operational driver connectivity** (`INT-005`).
  - Optional future table `device_connectivity_history` (additive migration only) to record `online -> offline` and `offline -> online` transitions.

---

## 3. Cross-Restart MQTT Session Continuity Marker

- **Current Limitation:** `mqtt_subscriber.py` tracks `prior_session_established` in-process only; session loss across reconnects within a single process triggers a fatal CRITICAL stop, whereas a full process restart starts with `prior_session_established = False`.
- **Proposed Durable Marker (Pending Schema/Storage Approval):**
  - Store `{client_id, broker_identity, last_session_established_at, status}` durably (e.g., dedicated DE state table or operator-managed local state file with atomic rename + `fsync`).
  - Distinguish deliberate maintenance resets (explicit `--reset-session` operator flag) from unexpected broker session loss (`session_present == False` on restart).

---

## 4. Scoped Alerts Lifecycle (`DEC-DE-08` / `DB-016`, `OPS-006–007`)

- **Proposed Table (`alerts`, additive migration only — not created):**
  - `alert_id`, `tenant_id`, `site_id`, `device_id` (nullable for site/quarantine alerts), `rule_id`, `severity` (`info | medium | high | critical`), `dedup_key`, `status` (`open | acknowledged | resolved`), `first_seen_at`, `last_seen_at`, `acknowledged_by`, `resolved_at`, `summary`.
- **Lifecycle & Safety Rules:**
  - Deduplicate repeated detections by active `dedup_key` (avoid alert storms).
  - Auto-resolve only after N consecutive healthy evaluations (hysteresis).
  - Zero external notifications (email/SMS/webhooks/paid services) without explicit approval.
- **Note:** The standalone Dashboard Demo already provides **read-only, non-persisted rule-based insights** (`dashboard/queries.py`) without requiring an `alerts` table.
