# NexusCore — Database Design

- **Status:** POC schema implemented; alerts and retention policies remain planned
- **Database:** PostgreSQL + TimescaleDB
**Schema version:** Initial POC — Migrations 001–003

## Local database initialization

Follow the [local setup](../README.md#fresh-local-deployment) once. For a
fresh or existing Docker volume, run from the repository root with the
original Compose project and the matching `.env` credentials.

```bash
docker compose --env-file .env -f infrastructure/docker-compose.yml up -d --wait --no-recreate
docker exec nexuscore-timescaledb pg_isready -h 127.0.0.1 -U nexuscore -d nexuscore
ingestion/.venv/bin/python -m nexuscore_ingestion.migrations
```

The image supplies TimescaleDB in `public`. The health check waits for TCP
readiness on new containers. Existing containers keep their original configuration
with `--no-recreate`. If PostgreSQL is still starting, wait for `pg_isready`
to report that it accepts connections before running the initializer.
Changing `.env` does not rotate the password in an existing volume.

The initializer uses Psycopg and requires a loopback connection on port 5432
with database `nexuscore` and current schema `public`. It verifies the SQL
checksums, fixes the transaction search path, and serializes concurrent
initializers with a PostgreSQL transaction advisory lock.

On an empty schema, the initializer allows the TimescaleDB extension and its
objects. It creates `public.schema_migrations` and applies the following files
in order, recording the filename, SHA-256 checksum and application timestamp.

1. `001_create_organization_hierarchy.sql`
2. `002_create_device_management.sql`
3. `003_create_telemetry_and_data_quality.sql`

The runner omits the outer transaction lines of 001 and 002 in memory. It
commits all three scripts and the ledger together after verifying the ten
project tables, the telemetry hypertable and the enabled device-state trigger.
The SQL files remain unchanged. Subsequent runs validate the installation
without replaying SQL or updating ledger rows.

### Inspect migration status

```bash
docker exec nexuscore-timescaledb psql -X -U nexuscore -d nexuscore \
  -c "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY 1" \
  -c "SELECT filename, sha256, applied_at FROM public.schema_migrations ORDER BY filename" \
  -c "SELECT hypertable_name FROM timescaledb_information.hypertables WHERE hypertable_schema = 'public'" \
  -c "SELECT tgname, tgenabled FROM pg_trigger WHERE tgrelid = 'public.devices'::regclass AND NOT tgisinternal"
```

Expect ten project tables plus the ledger, three ledger rows, hypertable
`telemetry` and trigger `trg_create_initial_device_state` enabled for inserts.
Before the first installation the ledger does not exist.

### Failure and recovery

An error stops the command with a nonzero exit status. A failed installation
rolls back the entire transaction. Fix the reported cause and rerun the same
command. If object ownership or history is unclear, inspect the target database,
existing objects and migration provenance before proceeding. The initializer
does not adopt pre-existing tables, backfill a partial ledger or repair drift.
The subscriber checks the target, ledger and required objects independently
before connecting to Mosquitto.

## 1. Overview

NexusCore uses PostgreSQL with TimescaleDB to manage smart-building metadata, device state, telemetry, data quality, and alerts.

The initial POC supports:
- One tenant and one site.
- Two buildings, six floors, and 30 rooms.
- 100 simulated devices across five categories.
- 10 telemetry events per second.
- 90-day raw telemetry retention.

### Provision the POC

Run these commands from the repository root with the local stack running.

```bash
ingestion/.venv/bin/python -m nexuscore_ingestion.migrations &&
ingestion/.venv/bin/python -m nexuscore_ingestion.provision
```

The provisioner checks migrations 001–003 and the device trigger in
`nexuscore.public`. It uses the local ingestion connection settings and a
transaction advisory lock to serialize concurrent provisioning runs.

The **NexusCore POC** tenant has one **Main Campus** site. Buildings A and B
each have three floors with five rooms per floor. Each floor has two offices,
a meeting room and a corridor. Floors 1 and 2 have an equipment room, and
floor 3 has a server room. This gives each building six offices, three
meeting rooms, three corridors, two equipment rooms and one server room.

| Device type | Code range | Building A | Building B | Total |
|---|---|---:|---:|---:|
| Environmental sensor | TEMP-001 to TEMP-025 | 13 | 12 | 25 |
| Energy meter | ENERGY-001 to ENERGY-015 | 7 | 8 | 15 |
| Occupancy sensor | OCC-001 to OCC-020 | 10 | 10 | 20 |
| Smart lighting | LIGHT-001 to LIGHT-020 | 10 | 10 | 20 |
| HVAC | HVAC-001 to HVAC-020 | 10 | 10 | 20 |
| **Total** | | **50** | **50** | **100** |

Offices and meeting rooms have an environmental sensor, occupancy sensor,
light and HVAC unit. Each corridor has a floor meter, with occupancy and
lighting on the first floor. Equipment and server rooms have environmental
sensors and meters. Both server rooms have HVAC, and A has a second rack
sensor. Each building has a mains meter on floor 1. B also has a campus
feed meter on floor 2.

UUIDv5 assigns stable IDs to the POC hierarchy and devices. The command
compares the expected IDs, names, parent links, types and codes before
inserting missing rows. It stops on a conflicting UUID, tenant name or
device code, or an unexpected record in the POC tenant. Other tenants
remain untouched. The existing trigger creates an offline state for each
new device. A missing state or failed insert rolls back the entire run.
Reruns preserve operational fields such as connectivity and last measurements.

### POC device inventory

Run this query against `nexuscore` to list the 100 POC devices. The
[simulator](simulator.md) reads the stored `device_id`, `tenant_id`, `site_id`
and `device_type` for active devices at the POC site. Device codes are
human-readable labels.

```sql
SELECT d.device_id, d.device_code, d.device_type, d.tenant_id, d.site_id,
       d.room_id, b.name AS building, f.floor_number, r.name AS room,
       r.room_type, d.lifecycle_status, ds.connectivity_status
FROM public.devices AS d
JOIN public.rooms AS r ON r.room_id = d.room_id
JOIN public.floors AS f ON f.floor_id = r.floor_id
JOIN public.buildings AS b ON b.building_id = f.building_id
JOIN public.device_state AS ds ON ds.device_id = d.device_id
WHERE d.tenant_id = 'd97a341a-7a87-5b4b-98d2-1de051b31019'
ORDER BY d.device_code;
```

## 2. Entity Relationship Diagram

![NexusCore Entity Relationship Diagram](https://github.com/user-attachments/assets/3e95072e-28ec-478a-bf7f-93efc151d64e)

## 3. Table Definitions

### 3.1 Organization hierarchy

#### tenants

| Column | Type | Constraints |
|---|---|---|
| tenant_id | UUID | PK, DEFAULT gen_random_uuid() |
| name | VARCHAR(150) | NOT NULL |
| created_at | TIMESTAMPTZ | NOT NULL, DEFAULT NOW() |

#### sites

| Column | Type | Constraints |
|---|---|---|
| site_id | UUID | PK, DEFAULT gen_random_uuid() |
| tenant_id | UUID | NOT NULL, FK → tenants |
| name | VARCHAR(150) | NOT NULL |
| address | TEXT | NULL |
| created_at | TIMESTAMPTZ | NOT NULL, DEFAULT NOW() |

**Additional constraints:**
- UNIQUE (tenant_id, site_id)

#### buildings

| Column | Type | Constraints |
|---|---|---|
| building_id | UUID | PK, DEFAULT gen_random_uuid() |
| tenant_id | UUID | NOT NULL |
| site_id | UUID | NOT NULL |
| name | VARCHAR(150) | NOT NULL |
| created_at | TIMESTAMPTZ | NOT NULL, DEFAULT NOW() |

**Additional constraints:**
- FK (tenant_id, site_id) → sites (tenant_id, site_id)
- UNIQUE (tenant_id, site_id, building_id)

#### floors

| Column | Type | Constraints |
|---|---|---|
| floor_id | UUID | PK, DEFAULT gen_random_uuid() |
| tenant_id | UUID | NOT NULL |
| site_id | UUID | NOT NULL |
| building_id | UUID | NOT NULL |
| name | VARCHAR(100) | NOT NULL |
| floor_number | INTEGER | NOT NULL |

**Additional constraints:**
- FK (tenant_id, site_id, building_id) → buildings
- UNIQUE (tenant_id, site_id, building_id, floor_id)
- UNIQUE (building_id, floor_number)

#### rooms

| Column | Type | Constraints |
|---|---|---|
| room_id | UUID | PK, DEFAULT gen_random_uuid() |
| tenant_id | UUID | NOT NULL |
| site_id | UUID | NOT NULL |
| building_id | UUID | NOT NULL |
| floor_id | UUID | NOT NULL |
| name | VARCHAR(100) | NOT NULL |
| room_type | VARCHAR(50) | NOT NULL, CHECK |

**Additional constraints:**
- FK (tenant_id, site_id, building_id, floor_id) → floors
- UNIQUE (tenant_id, site_id, room_id)

### 3.2 Device management

#### devices

| Column | Type | Constraints |
|---|---|---|
| device_id | UUID | PK, DEFAULT gen_random_uuid() |
| device_code | VARCHAR(50) | UNIQUE, NOT NULL |
| tenant_id | UUID | NOT NULL |
| site_id | UUID | NOT NULL |
| room_id | UUID | NOT NULL |
| device_type | VARCHAR(50) | NOT NULL, CHECK |
| lifecycle_status | VARCHAR(20) | NOT NULL, DEFAULT 'active', CHECK |
| installed_at | TIMESTAMPTZ | NOT NULL, DEFAULT NOW() |
| firmware_version | VARCHAR(50) | NULL |
| created_at | TIMESTAMPTZ | NOT NULL, DEFAULT NOW() |

**Additional constraints:**
- FK (tenant_id, site_id, room_id) → rooms (tenant_id, site_id, room_id)
- CHECK device_type against the five supported device types.
- CHECK lifecycle_status against active, disabled, retired.

**Indexes:**
- (tenant_id, site_id, room_id)
- (device_type, lifecycle_status)

#### device_state

| Column | Type | Constraints |
|---|---|---|
| device_id | UUID | PK, FK → devices, ON DELETE CASCADE |
| connectivity_status | VARCHAR(10) | NOT NULL, DEFAULT 'offline', CHECK |
| last_seen_at | TIMESTAMPTZ | NULL |
| last_event_timestamp | TIMESTAMPTZ | NULL |
| latest_measurements | JSONB | NULL |
| offline_since | TIMESTAMPTZ | NULL |
| recovered_at | TIMESTAMPTZ | NULL |
| updated_at | TIMESTAMPTZ | NOT NULL, DEFAULT NOW() |

### 3.3 Telemetry and data quality

#### telemetry

A unified TimescaleDB hypertable for all five device categories.

| Column | Type | Constraints |
|---|---|---|
| event_id | UUID | NOT NULL |
| device_id | UUID | NOT NULL, FK → devices |
| timestamp | TIMESTAMPTZ | NOT NULL; partitioning column |
| ingested_at | TIMESTAMPTZ | NOT NULL, DEFAULT NOW() |
| sequence_number | BIGINT | NOT NULL |
| device_type | TEXT | NOT NULL, CHECK |
| measurements | JSONB | NOT NULL |

The `measurements` JSONB object contains category-specific readings.

Example:

```json
{
  "temperature": 25.5,
  "humidity": 45,
  "air_quality": 82
}
```

Measurement validation must happen before insertion.

Important TimescaleDB constraint: unique indexes on a hypertable must include the partitioning column. Global `event_id` uniqueness is therefore enforced by the separate `event_deduplication` table.

#### event_deduplication

| Column | Type | Constraints |
|---|---|---|
| event_id | UUID | PK |
| device_id | UUID | NOT NULL, FK → devices |
| event_timestamp | TIMESTAMPTZ | NOT NULL |
| processed_at | TIMESTAMPTZ | NOT NULL, DEFAULT NOW() |

The event ID is inserted before telemetry persistence.

The deduplication record, telemetry insertion, and device-state update must be part of the same database transaction.

If any persistence step fails, the transaction rolls back.

A duplicate event must not create another telemetry record.

#### telemetry_quarantine

| Column | Type | Constraints |
|---|---|---|
| quarantine_id | UUID | PK, DEFAULT gen_random_uuid() |
| event_id | UUID | NULL |
| device_id | UUID | NULL |
| original_payload | JSONB | NOT NULL |
| rejection_reason | TEXT | NOT NULL |
| ingested_at | TIMESTAMPTZ | NOT NULL, DEFAULT NOW() |
| preserve_until | TIMESTAMPTZ | NULL |

`device_id` is nullable because an event may originate from an unknown device. The quarantine process must not require a registered-device foreign key.

Invalid events are preserved for investigation.

### 3.4 Alerts

#### alerts

| Column | Type | Constraints |
|---|---|---|
| alert_id | UUID | PK, DEFAULT gen_random_uuid() |
| tenant_id | UUID | NOT NULL |
| device_id | UUID | NULL |
| room_id | UUID | NULL |
| building_id | UUID | NULL |
| alert_type | VARCHAR(50) | NOT NULL |
| severity | VARCHAR(20) | NOT NULL, CHECK |
| message | TEXT | NOT NULL |
| status | VARCHAR(20) | NOT NULL, CHECK |
| created_at | TIMESTAMPTZ | NOT NULL, DEFAULT NOW() |
| acknowledged_at | TIMESTAMPTZ | NULL |
| resolved_at | TIMESTAMPTZ | NULL |

Exactly one of `device_id`, `room_id`, or `building_id` must be populated.

Allowed severity values:
- low
- medium
- high
- critical

Allowed status values:
- active
- acknowledged
- resolved

The referenced entity must belong to the same tenant as the alert.

Multiple active alerts for the same device are permitted.

Alert lifecycle:

`active → acknowledged → resolved`

An alert may also transition directly from active to resolved.

## 4. Data Integrity Rules

1. Every device belongs to exactly one room.
2. Every device has exactly one device-state record.
3. Device lifecycle and connectivity are separate concepts.
4. Tenant/site/room relationships must remain consistent.
5. Device types and statuses are restricted to approved values.
6. Every valid telemetry event must reference a registered device.
7. Invalid events must be stored in quarantine.
8. Duplicate event IDs must not create duplicate telemetry records.
9. Exactly one alert scope must be populated.
10. Device state is updated only when an incoming event is newer.

## 5. Initial Indexing Strategy

### Implemented indexes

| Table | Index | Purpose |
|---|---|---|
| devices | (tenant_id, site_id, room_id) | Hierarchy filtering |
| devices | (device_type, lifecycle_status) | Device filtering |
| telemetry | (device_id, timestamp DESC) | Device history queries |
| telemetry | TimescaleDB timestamp index | Time-based queries |
| event_deduplication | PRIMARY KEY (event_id) | Global event deduplication |
| event_deduplication | (processed_at) | Deduplication retention management |
| telemetry_quarantine | (ingested_at DESC) | Recent quarantine records |

### Planned indexes

The following indexes will be added when the alerts table is implemented:

- alerts(tenant_id, status, created_at DESC)
- alerts(device_id, created_at DESC)
- alerts(room_id, created_at DESC)
- alerts(building_id, created_at DESC)

Avoid unnecessary indexes until actual query performance demonstrates a need.
## 6. Data Retention

| Table | Retention |
|---|---|
| telemetry | 90 days |
| event_deduplication | 90 days |
| telemetry_quarantine | 30 days by default |
| devices | Retained |
| device_state | Retained |
| alerts | Policy to be decided |

TimescaleDB retention policies will automatically remove expired telemetry chunks.

Deduplication retention must cover the expected retry and replay window. Replays after deduplication records expire may be inserted again.

Quarantine records may be preserved for investigation.

**Implementation status:**

The retention periods above are design targets and have not yet been
configured as automatic database retention policies.

The telemetry and deduplication tables currently have no automatic
retention jobs. Quarantine records are also retained until a cleanup
policy is implemented.

Retention policies will be configured and tested in a later phase.

## 7. Ingestion Transaction

The ingestion service follows this sequence:

1. Receive MQTT message.
2. Parse JSON.
3. Validate event structure.
4. Validate registered device and tenant/site ownership.
5. Validate measurements for the device type.
6. Insert `event_id` into `event_deduplication`.
7. Insert valid event into `telemetry`.
8. Update `device_state` only if the event is newer.
9. Commit the transaction.
10. Send application-level acknowledgment.

Invalid events follow a separate transaction that stores the original payload
and rejection reason in `telemetry_quarantine`. The subscriber acknowledges
QoS 1 deliveries only after that transaction commits.

Duplicate events are not inserted again.

If database persistence fails, do not send the application-level acknowledgment. The event must remain available for retry.

## 8. Implementation Notes

- PostgreSQL generates entity UUIDs by default. POC provisioning supplies stable UUIDv5 values.
- The simulator generates telemetry event UUIDs.
- Event timestamps use UTC.
- Backend assigns `ingested_at`.
- Telemetry is stored in one unified hypertable.
- Device status is derived from successfully processed telemetry.
- MQTT QoS 1 is used with application-level acknowledgment.
- SQL implementation must validate all constraints and relationships.
- Retention policies must be tested with late-arriving events and replay behavior.


## 9. Implementation Status

### Implemented

*(Status reconciled against `feature/mqtt-subscriber` `HEAD` `5981473bed7faf5e0c83d06d6a42997a70ffd00e`; local Python/SQL implementations are verified with mocked unit tests only where live integration is noted pending.)*

| Component | Migration | Status |
|---|---|---|
| Organization hierarchy | 001 | Implemented |
| Device management | 002 | Implemented |
| Automatic device-state creation | 002 | Implemented |
| Local migration runner (`migrations.py`) | 001–003 | Implemented locally (`001–003` immutable baseline + atomic incremental prefix runner, `V2-08`; live DB pending) |
| Deterministic POC provisioning (`provision.py`) | — | Implemented |
| Telemetry hypertable | 003 | Implemented |
| Event deduplication table | 003 | Implemented |
| Telemetry quarantine table | 003 | Implemented |
| Python telemetry schemas | — | Implemented |
| Database connection pool | — | Implemented (bounded connect/pool/lock/statement timeouts, `V2-02`) |
| Telemetry persistence repository | — | Implemented locally: confirmed transaction/pool exit (`V2-01`) + transactional `FOR SHARE` device registry validation (`V2-04`; live DB pending) |
| MQTT subscriber and manual QoS 1 acknowledgment | — | Implemented locally: single reconnect supervisor, readiness latch, pre-SUBACK QoS 1 buffer, bounded timeouts (`V2-02`), duplicate JSON-key rejection (`V2-03`), unexpected-topic quarantine (`V2-05`; live broker/DB pending) |
| Invalid telemetry quarantine repository (including Base64 fallback and disambiguation) | — | Implemented locally (`e0ca9ce`, `V2-03`, `V2-05`; live DB pending) |
| Internal read-only historical & latest telemetry queries (`analytics/readings.py`) | — | Implemented locally (`V2-09`; no public API; live DB pending) |
| Mocked unit tests (`ingestion/tests` + `simulator/tests` + `analytics/tests`) | — | 302 tests passing (271 ingestion, 26 simulator, 5 analytics; mocked DB/MQTT) |

### Planned / Not Yet Implemented

- Alerts database table (`DEC-DE-08`).
- Device offline-status transition scheduler (`OPS-002`; query-time freshness only today).
- Automatic data-retention policies (`DEC-DE-04`; 90d telemetry/dedup and 30d quarantine are design targets only).
- Operational `Device → Entity → Room` integration and Migration `004` (pending Software Team contracts `DEC-SW-*` and `DEC-INT-01`).
- Isolated real PostgreSQL/TimescaleDB & live Mosquitto integration tests (`V2-06` / `V2-07` — `BLOCKED` pending WSL2 Docker runtime).


## 10. Future Extensions

Possible future additions:
- Continuous aggregates for long-term analytics.
- Kafka for scalable event streaming and replay.
- Spark for historical processing and feature engineering.
- ML anomaly detection and predictive maintenance.
- Prometheus and Grafana for advanced observability.
- Azure deployment and centralized model management.
