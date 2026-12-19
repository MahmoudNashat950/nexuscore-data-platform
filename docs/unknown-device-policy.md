# DQ-007 / ING-010: Unknown-Device Telemetry Policy (Design)

- **Status:** OWNER-ACTIVATED (`DEC-DE-02` Option A + `ING-010–011` via Roadmap V2) — **LOCAL IMPLEMENTATION COMPLETE (`V2-04`: `IMPLEMENTED / INTEGRATION_PENDING`)**
- **Roadmap items:** Order 06 design + Order 07/08 local implementation (`V2-04`); live PostgreSQL verification pending `V2-06`/`V2-07`
- **Baseline:** `feature/mqtt-subscriber` (`7b279e6`)

---

## 1. Verified Current Behavior and Poison-Pill Risk

1. **Schema constraints (`database/migrations/003_create_telemetry_and_data_quality.sql`):**
   - `event_deduplication.device_id` references `devices(device_id)` (`fk_event_deduplication_device`, `ON DELETE RESTRICT`).
   - `telemetry.device_id` references `devices(device_id)` (`fk_telemetry_device`).
   - `telemetry_quarantine.device_id` is nullable and has **no** foreign key to `devices`.
2. **Current ingestion flow (`repositories/telemetry.py`, `mqtt_subscriber.py`):**
   - `TelemetryEvent` validates `device_id` syntactically as a `UUID`, without checking `public.devices`.
   - `save_telemetry()` inserts into `event_deduplication` first. An unregistered `device_id` raises `psycopg.errors.ForeignKeyViolation` (`SQLSTATE 23503`), rolling back the transaction.
   - `process_telemetry()` catches `Exception` and returns `ProcessingOutcome.PERSISTENCE_ERROR`.
   - `on_message()` skips `client.ack()`. Mosquitto redelivers the same QoS 1 message indefinitely (**poison pill**). Under HIGH-01's failure latch, a single unknown-device message would repeatedly trip recovery and stall ingestion.

---

## 2. Error Classification: Unknown Device vs. Transient DB Error

Before applying any permanent disposition, ingestion must strictly distinguish a missing device record from transient infrastructure or concurrency failures:

| Error class | PostgreSQL signal | Classification | Recovery action |
|---|---|---|---|
| Missing `device_id` | `errors.ForeignKeyViolation` (`23503`) with `diag.constraint_name in {"fk_event_deduplication_device", "fk_telemetry_device"}` (or explicit lookup confirming `devices` lacks `device_id`) | **Permanent / Domain rejection** | Execute approved unknown-device disposition (no retry loop) |
| Other integrity error | `ForeignKeyViolation` on another constraint, `CheckViolation`, `NotNullViolation` | **Unexpected schema/data error** | Log error; quarantine or fail safely per policy (never silently drop) |
| Transient DB / pool error | `OperationalError`, `InterfaceError`, `LockNotAvailable`, `QueryCanceled`, `SerializationFailure`, `DeadlockDetected`, `PoolTimeout` | **Transient infrastructure error** | Return `PERSISTENCE_ERROR`, skip ACK, trip HIGH-01 recovery latch |

> **Safety rule:** Never classify generic `psycopg.Error` or `OperationalError` as an unknown device. If `diag.constraint_name` is unavailable, confirm with a read-only `SELECT 1 FROM public.devices WHERE device_id = %s` inside a fresh clean connection before quarantining; if that lookup itself fails with a DB error, treat as transient `PERSISTENCE_ERROR`.

---

## 3. Proposed Disposition Policy Options (`DEC-DE-02`)

### Option A — Immediate Durable Quarantine (Recommended for POC / Strict Registry)

1. Catch verified unknown-device `ForeignKeyViolation` inside `save_telemetry()` (raising a typed domain error such as `UnknownDeviceError(event.device_id)` or returning a distinct status).
2. `process_telemetry()` routes the **exact original MQTT payload bytes** to `save_quarantine(payload, f"Unknown device_id {event.device_id}")`.
3. `save_quarantine()` commits the row to `telemetry_quarantine` (preserving `event_id` and `device_id` metadata columns and `original_payload` using `e0ca9ce`'s lossless fallback/disambiguation) and confirms `not conn.closed`.
4. Only after `save_quarantine()` confirms commit does `process_telemetry()` return `ProcessingOutcome.QUARANTINED`, allowing `on_message()` to call `client.ack()`.
5. If `save_quarantine()` itself fails (DB outage during quarantine write), `process_telemetry()` returns `ProcessingOutcome.INVALID_PAYLOAD` -> **no ACK** -> HIGH-01 failure latch triggers recovery.

### Option B — Bounded Reconciliation Window (Only if Async Device Sync Introduces Lag)

If operational metadata sync (`INT-002`) can lag behind live telemetry:
- Quarantine or park into a separate bounded pending buffer/table with explicit `retry_count` / `max_age` (never unbounded MQTT redelivery, which stalls Paho/Mosquitto's 20-message inflight window).
- After the bounded reconciliation window expires without matching `devices.device_id`, finalize in `telemetry_quarantine` and ACK.
- **Note:** Adds migration and scheduler complexity; unnecessary if devices are provisioned/synced prior to telemetry publication.

---

## 4. Non-Negotiable Invariants & Compatibility

- **No ACK before durability:** Never ACK an unknown-device QoS 1 delivery unless `telemetry_quarantine` (or an approved durable deferral record) has committed and been confirmed.
- **No endless retry:** An unknown device must never remain permanently un-ACKed in the MQTT broker session.
- **HIGH-01 compatibility:** Successful unknown-device quarantine returns `ProcessingOutcome.QUARANTINED` and keeps the MQTT/DB session `HEALTHY`; a DB failure during the quarantine write returns `INVALID_PAYLOAD` and trips the HIGH-01 failure latch.
- **Related `ING-011` (Order 08):** Cross-tenant/site ownership (`devices.tenant_id`, `devices.site_id`) and `devices.lifecycle_status` (`disabled`, `retired`) are not yet validated at ingestion and should share a unified device-registry check once approved.

---

## 5. Unresolved Decisions (`DEC-DE-02`) & Planned Tests

**Owner decision required before Order 07 implementation:**
1. Confirm **Option A (immediate durable quarantine)** vs **Option B (bounded reconciliation)**.
2. Confirm whether `disabled` / `retired` devices (`ING-011` adjacent) should also be quarantined under the same policy.

**Planned test matrix (for Order 07 + `QA-008`):**
- Real PostgreSQL `ForeignKeyViolation` (`23503`) on `fk_event_deduplication_device` routes exact payload to `telemetry_quarantine` and ACKs **only after** quarantine commit.
- Quarantine DB failure following `UnknownDeviceError` skips ACK and returns `INVALID_PAYLOAD`.
- Transient `OperationalError` / `LockNotAvailable` / `PoolTimeout` is **never** misclassified as unknown device (never quarantined, never ACKed).
- `ForeignKeyViolation` on an unexpected constraint (if any) is not misclassified without verification.
