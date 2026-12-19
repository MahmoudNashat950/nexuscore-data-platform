# DB-012: Incremental Data Engineering Migrations (Design)

- **Status:** OWNER-ACTIVATED (`DEC-DE-03` runner-only capability via Roadmap V2) — **LOCAL IMPLEMENTATION COMPLETE (`V2-08`: `IMPLEMENTED / INTEGRATION_PENDING`)**
- **Roadmap item:** Order 16 (`DB-012`, runner-only implementation; actual `004+` domain schema scripts remain gated by `GATE-PR` and approved content; live PostgreSQL verification pending `V2-06`)
- **Baseline:** `feature/mqtt-subscriber` (`c1a8399`)

---

## 1. Verified Current Baseline (`migrations.py`)

Inspection of `ingestion/src/nexuscore_ingestion/migrations.py` shows:
- `MIGRATIONS` pins the exact three baseline scripts (`001_create_organization_hierarchy.sql`, `002_create_device_management.sql`, `003_create_telemetry_and_data_quality.sql`) with SHA-256 digests.
- `TABLES` pins an exact 11-table set (`10` domain tables + `schema_migrations`).
- `initialize(conn)` acquires `pg_advisory_xact_lock(61001, 3)` and either:
  - creates `public.schema_migrations` and runs `001`–`003` in one transaction on an empty `public` schema, or
  - calls `require_initialized(conn)` if `public.schema_migrations` already exists.
- `require_initialized(conn)` currently enforces exact equality (`actual == TABLES` and `tuple(history) == MIGRATIONS`).
- Migrations `001`–`003` are immutable and must never be edited or replayed on existing installations.

---

## 2. Incremental Evolution Design (`004+`)

### 2.1 Supporting Both Fresh and Existing Installations

1. **Preserve `001`–`003` untouched:** Keep the exact filenames and SHA-256 digests of `001`–`003` pinned in `MIGRATIONS`. Never alter `001`–`003` SQL files.
2. **Ordered ledger verification (`public.schema_migrations`):**
   - When `public.schema_migrations` already exists, verify that every applied row `(filename, sha256)` matches the corresponding prefix of `MIGRATIONS` (no edited historical SQL, no missing gaps, no unknown applied scripts).
   - Select only trailing unapplied migrations (`MIGRATIONS[len(history):]`) and apply them in strict numeric/lexical order.
   - Fresh installations (`schema_migrations` absent and `public` clean aside from TimescaleDB extension) execute `001` through `00N` sequentially.
   - Untracked objects when `schema_migrations` is absent continue to abort initialization.
3. **Update `require_initialized(conn)`:**
   - Verify `tuple(history) == MIGRATIONS` (all pinned migrations through `00N` applied with matching checksums), required hypertables (`telemetry`), required triggers (`trg_create_initial_device_state`), and expected tables (`TABLES` updated alongside each approved migration).
   - Keep `mqtt_subscriber.py` and `provision.py` strictly read-only with respect to schema changes (they verify via `require_initialized(conn)` and never auto-migrate).

### 2.2 Transaction, Rollback, and Compatibility Rules

- **Per-migration transaction boundary:** Apply each pending migration `004+` inside its own `with conn.transaction():` (or single atomic transaction across pending scripts) so a DDL failure rolls back both the schema change and its `schema_migrations` ledger row.
- **No outer `BEGIN;`/`COMMIT;` in `004+`:** New SQL scripts must omit `BEGIN;` and `COMMIT;` (following `003`), letting `migrations.py` own transaction control cleanly.
- **Non-transactional TimescaleDB/PostgreSQL statements:** Any future statement disallowed inside a PostgreSQL transaction block (e.g., `CREATE INDEX CONCURRENTLY`, or TimescaleDB job policies if restricted) must be explicitly separated or avoided unless a documented non-transactional phase with idempotent verification is approved in `DEC-DE-03`.
- **Additive, backward-compatible DDL:**
  - New columns on existing tables (`devices`, `telemetry`, etc.) must be nullable or carry safe defaults so existing POC rows remain valid without rewrites.
  - Existing hypertable `telemetry` partitioning (`timestamp`) and `event_deduplication` PK invariants must be preserved.
  - Never drop or rename columns/tables used by active ingestion without a multi-step deprecation window.

### 2.3 Planned Isolated DB Verification Cases (Post-Approval)

1. **Fresh install (`001`–`00N`):** Empty `public` schema initializes cleanly and passes `require_initialized()`.
2. **Upgrade (`001`–`003` -> `001`–`00N`):** Existing POC provisioned hierarchy and telemetry rows remain intact with identical UUIDs while pending `004+` migrations apply.
3. **Idempotent rerun:** Second `initialize()` run applies zero migrations and leaves `applied_at` timestamps unchanged.
4. **Checksum drift rejection:** Modifying any applied SQL file fails checksum verification without mutating the database.
5. **Failure rollback:** A failing statement in `004` rolls back `004` completely and leaves `schema_migrations` at `001`–`003`.
6. **Concurrent runners:** Advisory lock (`61001, 3`) serializes simultaneous initializers without duplicate execution.

---

## 3. Unresolved Decisions (`DEC-DE-03`)

- Approve exact schema contents for `004+` (blocked on `DEC-SW-*` identity contract, `DEC-DE-04` retention policies, and `DEC-DE-08` alerts scope).
- Confirm whether `initialize()` applies all pending `004+` scripts in one transaction (all-or-nothing upgrade) vs one transaction per script (resumable per version).
- Confirm handling of TimescaleDB retention/compression policies (`DB-013–015`) with respect to transaction blocks.
