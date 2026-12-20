# INT-001, 003–005, 008–009: Identity Contract (Design)

- **Status:** PROPOSED DESIGN — **PENDING SOFTWARE TEAM & DE AGREEMENT (`DEC-SW-02`, `DEC-SW-05`, `DEC-SW-06`, `DEC-DE-05`)**
- **Roadmap item:** Order 15 (`INT-001,003–005,008–009`, design only; `INT-002`/`INT-012`/`ING-012` remain `BLOCKED`)
- **Baseline:** `feature/mqtt-subscriber` (`783b07b`)

---

## 1. Verified Current Baseline (Migrations 001–003)

- `public.devices` models each provisioned sensor/actuator with `device_id UUID PK`, `device_code VARCHAR(50) UNIQUE`, `(tenant_id, site_id, room_id) NOT NULL` (`fk_devices_room_hierarchy`), `device_type`, and `lifecycle_status` (`active`, `disabled`, `retired`).
- `public.device_state` stores one row per `device_id` with `connectivity_status` (`online`/`offline`), `last_seen_at`, `last_event_timestamp`, and `latest_measurements`.
- `public.telemetry` and `public.event_deduplication` reference `devices(device_id)` only; there is no `entities` table and no many-to-many room bridge table.
- `ingestion/src/nexuscore_ingestion/provision.py` deterministically provisions 100 POC devices using UUIDv5 under `TENANT_ID = uuid5(NAMESPACE_URL, "urn:nexuscore:poc")`.

---

## 2. Core Contract Principles

### 2.1 `Device` vs. `Entity` Separation (`INT-001`)

| Concept | Owner | Role in DE Analytical Model | Key Attributes |
|---|---|---|---|
| **Device** | Software Team (operational); DE syncs read-only | Physical/logical hardware unit or controller hosting one or more addressable capabilities | `device_id` (operational UUID), `tenant_id`, `site_id`, `device_type` / hardware class, `lifecycle_status`, `source_system` |
| **Entity** | Software Team (operational); DE syncs read-only | Addressable telemetry/control endpoint belonging to a parent `Device` (e.g., HVAC zone, light channel, sub-meter) | `entity_id` (operational UUID), `device_id` (FK -> `devices`), `tenant_id`, `site_id`, `entity_type` / domain, `unit`, `lifecycle_status` |

- **Parent linkage invariant:** Every `Entity` must belong to the same `(tenant_id, site_id)` as its parent `Device` (enforced via composite FK `(tenant_id, site_id, device_id)`).
- **Zero fabricated operational UUIDs:** DE must accept operational `device_id` and `entity_id` values verbatim from approved Software Team exports/APIs (`INT-002`). DE must never mint synthetic UUIDs for operational Software Team records.

### 2.2 Many-to-Many Room Association (`INT-003`)

- Current POC enforces `devices.room_id NOT NULL` (1 device -> 1 room). Operational smart buildings have devices/entities that serve multiple rooms (e.g., corridor/floor energy meters, multi-zone air handlers) or unzoned equipment.
- **Proposed model:**
  - Preserve `devices.room_id` (optionally relaxed to nullable in a future incremental migration) so all existing POC rows and queries continue working without rewrite.
  - Add association tables (e.g., `entity_rooms` and/or `device_rooms`) keyed by `(entity_id, room_id)` with composite `(tenant_id, site_id)` FK protection, plus optional `association_role` (`primary | served | located_in`) to prevent double-counting in room-level analytics (`ANA-003`).

### 2.3 Separate Connectivity and Freshness (`INT-005`)

- Today `save_telemetry()` sets `device_state.connectivity_status = 'online'` whenever a newer telemetry event arrives, conflating telemetry arrival with hardware connectivity.
- **Proposed separation:**
  1. **Telemetry freshness (DE-derived):** `freshness_status` (`fresh | stale | unknown`), `last_event_timestamp`, `last_seen_at`, computed from event/receipt timestamps against approved thresholds (`DEC-DE-05`).
  2. **Operational driver connectivity (Software Team-reported, if exposed):** separate `driver_connectivity_status` and `driver_reported_at`, never overwritten by synthetic/optimistic command echoes.
  3. **Provenance distinction (`DEC-SW-05`):** Observations must carry provenance (e.g., `physical_reading`, `optimistic_command_state`, `simulated`) so analytics and AI never treat command echoes as measured physical state.

### 2.4 Legacy Data Compatibility (`INT-008`, `INT-009`)

- Migrations `001`–`003` remain immutable.
- Future Entity-aware telemetry (`ING-012`) adds **nullable** `entity_id` (and provenance metadata) rather than requiring `entity_id NOT NULL` on historical rows.
- Existing Device-only POC events (`entity_id IS NULL`) and `provision.py` topology remain valid and queryable alongside future Entity-aware operational streams.

---

## 3. Unresolved Decisions Blocking Implementation

- **`DEC-SW-02`:** Authoritative read-only Software Team metadata export/REST contract (field names, pagination, incremental sync cursors, deleted/retired semantics).
- **`DEC-SW-05`:** Exact provenance flags distinguishing physical sensor readings from command-derived optimistic states.
- **`DEC-SW-06`:** Multi-room attribution rule (whether room energy/occupancy analytics split, allocate by primary room, or avoid cross-room summing).
- **`DEC-DE-05`:** Per-category freshness/offline thresholds and event-time vs receipt-time semantics (`OPS-002`).
