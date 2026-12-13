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

**Implementation status:** Durable quarantine remains planned.

## 2. Package Structure

```text
ingestion/
├── pyproject.toml
├── requirements.txt
├── src/
│   └── nexuscore_ingestion/
│       ├── schemas.py
│       ├── config.py
│       ├── mqtt_subscriber.py
│       ├── database.py
│       └── repositories/
│           └── telemetry.py
└── tests/
    ├── test_mqtt_subscriber.py
    └── test_schemas.py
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

Run `python -m nexuscore_ingestion.mqtt_subscriber` with the ingestion package installed.

| Environment variable | Default |
|---|---|
| `MQTT_BROKER_HOST` | `localhost` |
| `MQTT_BROKER_PORT` | `1883` |
| `MQTT_TOPIC` | `nexuscore/telemetry` |
| `MQTT_CLIENT_ID` | `nexuscore-ingestion` |
| `MQTT_KEEPALIVE` | `60` seconds |

The subscriber requests QoS 1 on every successful connection. It logs confirmation
when the broker grants QoS 1. Keep the client ID stable across restarts so the
broker can resume the session. Use a unique ID for each concurrent subscriber.

The subscriber opens the database pool before connecting and closes it on exit.
For each delivery, `on_message` passes the payload bytes to `process_telemetry`.
It decodes UTF-8, parses JSON, validates with `TelemetryEvent`, and calls
`save_telemetry` once for a valid event.

Database work runs synchronously in the MQTT callback. With `manual_ack=True`,
the callback waits for `process_telemetry` to return before deciding whether to
call `client.ack(message.mid, message.qos)`. QoS 0 deliveries are processed
without acknowledgment.

| Processing outcome | Meaning | ACK for QoS > 0 |
|---|---|---|
| `PERSISTED` | The transaction committed a new event. | Yes |
| `DUPLICATE` | The repository confirmed the event ID was already processed. | Yes |
| `INVALID_PAYLOAD` | Decoding, JSON parsing, or schema validation failed. | No |
| `PERSISTENCE_ERROR` | The repository raised an exception or returned an unexpected result. | No |
| `PROCESSING_ERROR` | An unexpected error occurred before persistence. | No |

If processing raises an exception, the callback logs it and skips acknowledgment.
`MQTT_ERR_SUCCESS` means Paho accepted the acknowledgment. The callback logs
other return codes and exceptions and continues without retrying. If the broker
redelivers a committed event, the repository identifies it by `event_id`.

## 5. Database Configuration and Connection Pool

Database settings are loaded in `config.py` using `python-dotenv`.

The connection string is read from the `DATABASE_URL` environment variable. A development fallback is currently provided in the settings class.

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

The development fallback credentials must not be used in production. Production deployments should provide database credentials through secure environment configuration.

## 6. Telemetry Persistence

The `save_telemetry()` function in `repositories/telemetry.py` persists a validated event.

All database operations are executed within a single transaction.

### Processing Flow

1. Insert the event ID into `event_deduplication`.
2. If the event ID already exists, skip processing and return `False`.
3. Insert the event into the `telemetry` hypertable.
4. Update the corresponding device's latest state if the event timestamp is newer.
5. Commit the transaction and return `True`.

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

## 7. Automated Tests

Run the schema and MQTT tests without a broker or database.

```bash
cd ingestion
pip install -e ".[dev]"
python -m pytest
```
