# Integration Contracts & Migration 004 Handoff Specification (`INT-00`–`INT-04`)

- **Status:** PROPOSED HANDOFF SPECIFICATION — **NOT IMPLEMENTED / NOT EXECUTED**
- **Gate:** Requires joint Software Team + DE owner sign-off (`DEC-SW-01..08`, `DEC-INT-01`, `DEC-V3-01..04`)
- **Database Independence:** Zero cross-database foreign keys, zero shared transactions, zero direct DE connections to Software Backend PostgreSQL, zero auth/PII/credential replication.
- **Standalone Python Candidate Models:** [contracts_v2.py](file:///home/mahmoud_nashaat/projects/nexuscore/ingestion/src/nexuscore_ingestion/contracts_v2.py) (not wired into live `v1.0` subscriber).

---

## 1. Metadata Synchronization Contract (Candidate — `INT-002`, `INT-012`)

Recommended mechanism: **Hybrid (periodic complete snapshot reconciliation + optional change notifications)** over a read-only Software Backend REST endpoint or signed export bundle.

### Included Minimal Operational Fields
| Source Table (Software Backend) | Synced Fields | DE Target Concept | Notes |
|---|---|---|---|
| `devices."Devices"` | `Id`, `Name`, `ProtocolType`, `IsEnabled` | `devices` (`source_system='software_backend'`) | Exclude `EndpointFields` (may contain secrets/connection strings). |
| `devices."Entities"` | `Id`, `DeviceId`, `Name`, `ProtocolType`, `Domain`, `Metadata_Properties`, `Features` | `entities` | Exclude `Metadata_DefaultAction`. Keep `entity_domain` separate from DE's 5-value `device_type`. |
| `spaces.floors` / `spaces.rooms` | `Id`, `Name`, `FloorId` / `FloorNumber` | `floors`, `rooms` (source-scoped) | Exclude `Icon`, `room_user_access`, `user_favourite_rooms`. |
| `spaces.room_entities` | `RoomId`, `EntityId` | `entity_rooms` (M:N bridge) | Exclude `SortOrder`. Validate dangling `EntityId` references (Source A lacks FK on `EntityId`). |

### Explicitly Excluded Sensitive / Non-DE Data
`Users`, `RefreshTokens`, `RecoveryCodes`, 2FA secrets, password hashes, `room_user_access`, `user_favourite_rooms`, `EndpointFields`, `Metadata_DefaultAction`, and Software Automation DB tables (`Triggers`, `Schedules`, `ExecutionRecords`, `AutomationRules`).

### Sync Safety & 3-Transaction `metadata_sync_runs` Audit Pattern
1. **Tx 1 (Start):** Insert `metadata_sync_runs(status='running', started_at=NOW())` and commit immediately so failures are observable even if sync rolls back.
2. **Tx 2 (Apply):** Validate snapshot completeness (`is_complete_snapshot=True` required before any soft-retirement), enforce mass-retirement circuit breaker (`DEC-V3-02`), upsert hierarchy/devices/entities/`entity_rooms` inside one transaction, and update run metrics.
3. **Tx 3 (Finalize / Failure):** On success or rollback, persist terminal status (`succeeded | failed | aborted_circuit_breaker`) + bounded error summary in a fresh transaction. Never hard-delete devices/entities referenced by `telemetry` or `event_deduplication`.

---

## 2. Telemetry Event Envelope `v2.0` (Candidate — `ING-012`, `INT-004`, `INT-008`)

Coexists alongside legacy `v1.0` Device-only POC payloads (`entity_id IS NULL`).

```json
{
  "schema_version": "2.0",
  "event_id": "00000000-0000-4000-8000-000000000001",
  "device_id": "00000000-0000-4000-8000-000000000002",
  "entity_id": "00000000-0000-4000-8000-000000000003",
  "tenant_id": null,
  "site_id": null,
  "timestamp": "2026-12-20T10:15:30Z",
  "sequence_number": 42,
  "device_type": null,
  "entity_domain": "sensor",
  "provenance": "physical",
  "measurements": {
    "temperature": 22.4
  },
  "units": {
    "temperature": "celsius"
  }
}
```
*(Illustrative proposed contract only — NOT an existing production payload or real UUID.)*

**Key invariants:**
- `device_type` (DE's 5-value POC hardware class) and `entity_domain` (Software Backend `Entities.Domain`) remain **distinct fields**.
- `provenance` must be one of `physical`, `optimistic_command`, `simulated`, `manual_override`; analytical aggregations and `entity_state` must never silently treat `optimistic_command` or `simulated` as `physical` (`DEC-V3-03`).
- `extra="forbid"` rejects unknown/sensitive keys.

---

## 3. Proposed Migration `004` Outline (NOT Created / NOT Executed)

Only eligible after `INT-00` sign-off and separate explicit migration authorization:
- Preserve immutable migrations `001–003` and all UUIDv5 POC records untouched.
- Additive tables:
  - `public.entities` (composite FK to parent `devices`, `entity_domain`, `features JSONB`, `lifecycle_status`).
  - `public.entity_rooms` (M:N bridge with optional `association_role`, composite scope protection).
  - `public.entity_state` (separating `last_event_timestamp`, `last_newer_event_ingested_at`, `provenance`, `driver_connectivity_status`, and future-timestamp skew guard).
  - `public.metadata_sync_runs` (3-tx audit ledger).
- Additive nullable columns on `public.telemetry` (`entity_id`, `entity_domain`, `provenance`, `schema_version`) and `public.devices` (`source_system`, `external_enabled`, `metadata_synced_at`) — no rewrite of existing POC rows.
- Verified with upgrade, rollback, advisory-lock concurrency, and TimescaleDB chunk-FK compatibility tests in `nexuscore_qa_disposable` before any persistent DB application.

---

## 4. Pending External Sign-Off Register (`INT-00`)

| Decision ID | Owner | Status | Required Agreement |
|---|---|---|---|
| `DEC-SW-01` | Software Team | `BLOCKED` | Authoritative integrated backend release & automation DB boundary |
| `DEC-SW-02` | Software Team | `BLOCKED` | Read-only metadata export/REST contract & pagination/deletion semantics |
| `DEC-SW-03..04` | Software Team | `BLOCKED` | Telemetry transport approval (MQTT publication vs WebSocket adapter) |
| `DEC-SW-05` | Joint | `BLOCKED` | Observation provenance (`physical` vs `optimistic_command`) |
| `DEC-SW-06` | Joint | `BLOCKED` | Multi-room attribution rules for room energy/occupancy analytics |
| `DEC-SW-07..08` | Joint | `BLOCKED` | Analytics API auth context & dashboard ownership |
| `DEC-V3-01` | Joint | `BLOCKED` | Historical `telemetry.entity_domain` snapshot vs mutable domain |
| `DEC-V3-02` | Joint | `BLOCKED` | Soft-retirement, partial-snapshot & mass-retirement circuit breaker |
| `DEC-V3-03` | DE + Owner | `BLOCKED` | Strict isolation of `simulated`/`optimistic_command` from `physical` state |
| `DEC-V3-04` | DE + Owner | `BLOCKED` | Post-commit ACK-loss quarantine redelivery & conflict idempotency |
