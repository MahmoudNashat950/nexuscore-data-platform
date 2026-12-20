# Telemetry Ingestion

## 1. Overview

The NexusCore telemetry ingestion package is responsible for validating incoming telemetry events and persisting valid events into the database.

The current implementation provides:

- Telemetry event validation using Pydantic.
- PostgreSQL connection pooling using Psycopg.
- Duplicate event detection.
- Transactional telemetry persistence.
- Latest device-state updates.
- MQTT connection, QoS 1 subscription, telemetry processing, and manual acknowledgment.
- Durable quarantine of invalid MQTT payloads for investigation.

## 2. Package Structure

```text
ingestion/
├── pyproject.toml
├── requirements.txt
├── src/
│   └── nexuscore_ingestion/
│       ├── schemas.py
│       ├── config.py
│       ├── migrations.py
│       ├── provision.py
│       ├── mqtt_subscriber.py
│       ├── database.py
│       └── repositories/
│           ├── quarantine.py
│           └── telemetry.py
└── tests/
    ├── test_migrations.py
    ├── test_mqtt_subscriber.py
    ├── test_mqtt_supervisor.py
    ├── test_provision.py
    ├── test_quarantine.py
    ├── test_schemas.py
    └── test_telemetry_repository.py
```


## 3. Dependencies

The package uses:

| Dependency | Purpose |
|---|---|
| Pydantic | Telemetry event validation |
| Psycopg | PostgreSQL database access |
| Psycopg Pool | Database connection pooling |
| python-dotenv | Environment variable loading |
| Paho MQTT | MQTT 3.1.1 connection and subscription |
| pytest | Automated tests |

## 4. MQTT Subscriber

Follow the [local startup sequence](../README.md#start-or-resume-the-local-stack).
After database initialization, start the subscriber from the repository root with
`ingestion/.venv/bin/python -m nexuscore_ingestion.mqtt_subscriber`.

| Environment variable | Default |
|---|---|
| `MQTT_BROKER_HOST` | `localhost` |
| `MQTT_BROKER_PORT` | `1883` |
| `MQTT_TOPIC` | `nexuscore/telemetry` |
| `MQTT_CLIENT_ID` | `nexuscore-ingestion` |
| `MQTT_KEEPALIVE` | `60` seconds |
| `MQTT_CONNECT_TIMEOUT` | `min(10, MQTT_KEEPALIVE)` seconds |
| `MQTT_SUBACK_TIMEOUT` | `min(10, MQTT_KEEPALIVE)` seconds |
| `MQTT_RECONNECT_BASE_SECONDS` | `1.0` seconds |
| `MQTT_RECONNECT_MAX_SECONDS` | `60.0` seconds |

The subscriber uses a single application-owned reconnect supervisor (`reconnect_on_failure=False`),
stable `MQTT_CLIENT_ID`, and `clean_session=False`. It requests QoS 1 on every successful
connection and marks readiness only after a matching QoS 1 `SUBACK`. Retained QoS 1
deliveries arriving before `SUBACK` are buffered (bounded) and drained FIFO once `SUBACK`
confirms QoS 1. Transient DB, MQTT, or ACK failures trip the per-session failure latch,
disconnect cleanly, and retry with interruptible exponential backoff (`1s` base, `60s` cap).
Fatal configuration/auth/schema errors, `Granted QoS 0` downgrades, and unexpected loss of
an in-process established session (`session_present=False`) fail closed with a non-zero exit.
In-process continuity tracking does not detect broker session wipes across full process restarts.
`SIGINT` and `SIGTERM` cancel backoff sleeps and exit cleanly.

The subscriber opens the database pool, checks the database and schema, verifies
the migration ledger, tables, hypertable and trigger, then connects to MQTT.
Failed checks stop startup. The subscriber never applies migrations and closes
the pool on exit.
For each delivery, `on_message` verifies that `message.topic` matches the
configured `MQTT_TOPIC` filter (`mqtt.topic_matches_sub`). Deliveries on
unexpected or obsolete topics never enter `process_telemetry` or telemetry
persistence; they are durably quarantined using the lossless Base64 raw wrapper
with a bounded diagnostic reason (without unsubscribing or deleting broker
sessions), and acknowledged only at QoS 1 after confirmed quarantine commit.
Unexpected-topic QoS 0 deliveries log a policy violation, quarantine without ACK,
and are not recoverable by MQTT.

For matching topics, `on_message` passes the payload bytes to `process_telemetry`.
It decodes UTF-8, parses JSON, validates with `TelemetryEvent`, and calls
`save_telemetry` once for a valid event. On a decoding, parsing, or schema
rejection, it passes the original bytes and a rejection reason to `save_quarantine`.

Database work runs synchronously in the MQTT callback. With `manual_ack=True`,
the callback waits for `process_telemetry` to return before deciding whether to
call `client.ack(message.mid, message.qos)`. QoS 0 deliveries are processed
without acknowledgment.

| Processing outcome | Meaning | ACK for QoS > 0 |
|---|---|---|
| `PERSISTED` | The transaction committed a new event. | Yes |
| `DUPLICATE` | The repository confirmed the event ID was already processed. | Yes |
| `QUARANTINED` | The quarantine transaction committed the rejected payload and reason. | Yes |
| `INVALID_PAYLOAD` | The payload was rejected and quarantine persistence failed or was unconfirmed. | No |
| `PERSISTENCE_ERROR` | The repository raised an exception or returned an unexpected result. | No |
| `PROCESSING_ERROR` | An unexpected error occurred before persistence. | No |

If processing raises an exception, the callback logs it and skips acknowledgment.
`MQTT_ERR_SUCCESS` means Paho accepted the acknowledgment. The callback logs
other return codes and exceptions and continues without retrying. If the broker
redelivers a committed event, the repository identifies it by `event_id`.

## 5. Database Configuration and Connection Pool

Database settings are loaded in `config.py` using `python-dotenv`.

By default ingestion connects as `nexuscore` to `localhost:5432/nexuscore`
using `POSTGRES_PASSWORD` from the local environment. An explicit `DATABASE_URL`
overrides those defaults. The required schema is `public`.

The `database.py` module creates a Psycopg connection pool with:

- Minimum connections: 2
- Maximum connections: 10
- Initial state: Closed

Available functions:

| Function | Responsibility |
|---|---|
| `open_pool()` | Opens the connection pool |
| `close_pool()` | Closes the connection pool |
| `check_database()` | Checks database connectivity using `SELECT 1` |

See [database initialization and status](database-design.md#local-database-initialization)
for setup, migration checks and failure handling.

## 6. Telemetry Persistence

The `save_telemetry()` function in `repositories/telemetry.py` persists a validated event.

All database operations are executed within a single transaction.

### Processing Flow

1. Lock and validate the registered `public.devices` row (`FOR SHARE`) for existence, `lifecycle_status = 'active'`, canonical `(tenant_id, site_id)` UUID ownership, and `device_type` consistency; domain rejections raise `DeviceRegistryError` and route the exact MQTT payload to durable quarantine before ACK.
2. Insert the event ID into `event_deduplication`.
3. If the event ID already exists, verify it belongs to the same `device_id` (cross-device `event_id` collisions raise `DeviceRegistryError` -> quarantine); for a genuine duplicate, commit the transaction and confirm the connection was not closed before returning `False`.
4. Otherwise insert the event into the `telemetry` hypertable.
5. Update the corresponding device's latest state if the event timestamp is newer.
6. Commit the outer transaction, confirm the connection was not closed, exit the pool connection context cleanly, and return `True`.

### Transactional Behavior

The deduplication record, telemetry record, and device-state update are part of the same database transaction.

If a database operation raises an exception, the transaction is rolled back. This prevents partially persisted events.

### Device-State Update

For a newly processed event with a newer timestamp, the repository:

- Sets connectivity status to `online`.
- Updates `last_seen_at`.
- Updates `last_event_timestamp`.
- Stores the latest measurements.
- Updates recovery information when the previous status was `offline`.
- Clears `offline_since`.

Older events can be stored in telemetry but do not overwrite the latest device state.

## 7. Invalid Telemetry Quarantine

`repositories/quarantine.py` uses the existing connection pool and the
`telemetry_quarantine` table from Migration 003. It preserves rejected deliveries
for investigation without inserting them into telemetry or updating device state.

| Field | Stored value |
|---|---|
| `quarantine_id`, `ingested_at` | UUID and timestamp generated by PostgreSQL |
| `event_id`, `device_id` | UUIDs extracted independently from the top-level object, or SQL NULL if missing or invalid |
| `original_payload` | Original JSON value as JSONB, or a lossless Base64 wrapper |
| `rejection_reason` | Decode offset, JSON error, numeric or nesting issue, or Pydantic validation details |
| `preserve_until` | SQL NULL |

The repository passes ordinary JSON text directly to PostgreSQL. JSONB preserves
the value, including JSON `null`, but normalizes formatting and numeric
representation. Duplicate JSON object keys at any depth (including Unicode-escaped
duplicates and objects inside arrays) are rejected before normalization via a
shared `object_pairs_hook`, stored as a lossless Base64 wrapper of the exact
original bytes, and recorded with `SQL NULL` for both `event_id` and `device_id`.
Malformed JSON, invalid UTF-8, and nonstandard constants such as `NaN` use a
JSONB object containing the Base64 encoding of the complete original bytes.
The same fallback covers excessive nesting, escaped NULs, and unpaired surrogates.
For example, a single byte `0xff` is stored as `{"encoding":"base64","data":"/w=="}`.

The repository reserves top-level objects with exactly two keys, `encoding`
equal to `"base64"` and `data` containing any string, including an empty one.
When an incoming message itself matches this shape, the repository wraps its
complete original bytes. Nested objects and objects with extra keys remain
ordinary JSON.

Pass the parsed `original_payload` to `decode_quarantine_payload()`. It returns
ordinary JSON values unchanged and decodes a reserved wrapper **exactly once**.
The resulting bytes are the original MQTT message, even if they look like
another wrapper. Never decode them recursively. For rows stored before this
correction, a literal wrapper and an encoded payload may be indistinguishable
without an independent copy of the message.

The subscriber acknowledges a rejected QoS 1 delivery only after the insert
returns a row and the transaction commits. If insertion or commit fails, it
logs the failure, skips acknowledgment, and continues processing. The broker
can redeliver the message. Quarantine has no deduplication constraint, so a
redelivery after a lost acknowledgment can create another quarantine record.

## 8. Automated Tests

Run the migration, provisioning, schema, quarantine, MQTT subscriber, and simulator unit tests from the repository root without a broker or database:

```bash
ingestion/.venv/bin/python -m pip install --constraint ingestion/requirements.txt --editable "./ingestion[dev]"
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 PYTHON_DOTENV_DISABLED=1 \
  ingestion/.venv/bin/python -B -m pytest -p no:cacheprovider -p no:tmpdir \
  ingestion/tests simulator/tests
```

All 302 tests (271 in `ingestion/tests`, 26 in `simulator/tests`, 5 in `analytics/tests`) mock PostgreSQL and MQTT connections. GitHub Actions (`.github/workflows/ci.yml`) runs this isolated suite alongside whitespace and Docker Compose checks. Live PostgreSQL and broker failure-injection integration tests remain pending (`V2-06`/`V2-07`).

## 9. Live MQTT verification on 2026-12-13

**The live pipeline passed in an isolated schema.** The default `public` schema
had zero tables before and after that run. This historical check predates the
startup requirement for a verified ledger in `nexuscore.public`.

The existing Mosquitto and TimescaleDB containers were running. The broker
accepted a connection on localhost port 1883. The configured connection on
port 5432 reached `nexuscore` on PostgreSQL 17.6 with TimescaleDB 2.23.0.
The run used the unchanged migration files in `nc_verify_57d85526f26248a3`,
a schema created just for this check. It contained all ten tables, the
`telemetry` hypertable, and the enabled device-state trigger.

A real Paho publisher sent non-retained QoS 1 deliveries through Mosquitto on
`nexuscore/telemetry`. The subscriber from `e525f9e` received a QoS 1 grant.
It used the test schema name as its persistent client ID. The test device
used that same code and the trigger created its initial offline state.

### Results

Counts are committed rows visible from a separate read-only connection at
entry to Paho's `Client.ack`, in the order telemetry, deduplication, quarantine.

| Subscriber MID | Delivery | Counts | Result |
|---|---|---|---|
| 1 | Valid environmental reading | 1, 1, 0 | Persisted, ACK accepted |
| 2 | Same event ID and payload | 1, 1, 0 | Duplicate, ACK accepted |
| 3 | Malformed JSON | 1, 1, 1 | JSON error at character 36, bytes recovered, ACK accepted |
| 4 | String temperature | 1, 1, 2 | Measurement validation error, JSON and UUIDs matched, ACK accepted |
| 5 | Invalid UTF-8 | 1, 1, 3 | Decode error at byte 26, bytes recovered, ACK accepted |
| 6 | Malformed JSON during a test-table lock | 1, 1, 3 after timeout | Insert timed out, no ACK call |
| 6 | Same delivery after reconnect, DUP set | 1, 1, 4 | JSON error at character 0, bytes recovered, ACK accepted |

The event ID was `4ee0e056-fb31-4418-a586-2129bf670704` and the device ID was
`44f769c7-a47f-4a24-8ed3-26384523b0d2`. The joined query returned one row.
The device was online, sequence number was 1, and the telemetry, deduplication
and state timestamps matched `2026-12-13T03:13:41.277008+00:00`. Both
measurement columns matched `{"temperature":23.75,"humidity":48}` after the
initial publish and replay. All four rejection reasons were populated.

A Python profiling hook observed the actual subscriber without replacing
its callbacks, repository, or ACK method. A separate connection checked
visibility before Paho sent each ACK. The subscriber logged successful
Paho return codes. Resuming the persistent session after the lock timeout
redelivered only MID 6. A final resume produced no pending deliveries before
unsubscribe. This checks subscriber-side ACK ordering and broker redelivery.
There was no packet capture, broker restart, or live telemetry-write failure test.

Both subscriber processes exited on Ctrl+C. The test MQTT session was cleared.
Cleanup checked the device and per-table counts, then removed only the isolated
objects in one transaction using `RESTRICT`. Verification returned no test
schema, zero test hypertables, and zero public tables. Both services stayed up.

See the [command transcript](mqtt-integration-verification.md) for the setup,
subscriber invocation, publisher, SQL assertions, failure test, and cleanup.
