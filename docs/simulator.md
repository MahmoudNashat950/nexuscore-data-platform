# Smart-building telemetry simulator

## Setup and operation

Run from the repository root with Python 3.12. Follow the
[local setup](../README.md#fresh-local-deployment) to install the editable
ingestion package and its dependencies in `ingestion/.venv`. The simulator
runs directly from the checkout and uses that environment. Start the
[local stack and subscriber](../README.md#start-or-resume-the-local-stack)
and [provision the POC](../README.md#provision-the-smart-building-poc).
Wait for the subscriber to log a QoS 1 subscription.

In another terminal, start continuous publishing.

```bash
ingestion/.venv/bin/python -m simulator
```

Press Ctrl+C or send SIGTERM to stop. The simulator interrupts its scheduling
wait, allows an in-flight confirmation to complete or time out, then
disconnects and stops the MQTT network loop.

For a bounded run, this command sends three passes through up to 100 active
devices. Change `--max-devices 100` to `--max-devices 5` for 15 events at about
0.5 events per second. Omit `--verbose` to suppress individual confirmation logs.

```bash
ingestion/.venv/bin/python -m simulator --max-devices 100 --interval 10 --seed 42 --cycles 3 --verbose
```

Both modes publish real messages. The subscriber persists them and updates
device states. Stopping the simulator leaves the stored data in place.

## Configuration

The ingestion configuration loads the root `.env`. Exported variables take
precedence over that file. Simulator flags override their environment defaults.

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | Local ingestion connection | PostgreSQL connection override |
| `POSTGRES_PASSWORD` | From local setup | Password for `nexuscore` on localhost port 5432 when no URL is set |
| `MQTT_BROKER_HOST` | `localhost` | Mosquitto host |
| `MQTT_BROKER_PORT` | `1883` | MQTT port |
| `MQTT_TOPIC` | `nexuscore/telemetry` | Use the same topic as the subscriber |
| `MQTT_KEEPALIVE` | `60` | Keepalive in seconds |
| `SIMULATOR_INTERVAL` | `10` | Positive seconds per device, `--interval` |
| `SIMULATOR_MAX_DEVICES` | All active POC devices | Positive inventory limit, `--max-devices` |
| `SIMULATOR_SEED` | Random | Integer measurement seed, `--seed` |

## Data flow and timing

1. `inventory.py` opens a read-only PostgreSQL transaction, joins
   `public.devices` to `public.rooms` and filters by the provisioner's tenant
   and site IDs and active lifecycle status. It orders by room UUID and device
   code before applying the limit, then closes the connection. Restart to pick
   up inventory changes. An empty inventory stops startup.
2. `telemetry.py` builds a validated `TelemetryEvent` using the stored device
   UUID. It converts the tenant and site UUIDs to canonical strings for the
   [ingestion contract](telemetry-ingestion.md). Each event gets a fresh UUIDv4
   and a UTC timestamp. Sequences start at 1 per device. A seed reproduces
   measurements for the same ordered inventory, interval and workday schedule.
   Event IDs remain unique across seeded runs.
3. `publisher.py` uses a separate clean MQTT 3.1.1 session. It publishes
   non-retained JSON at QoS 1, checks Paho's return code and waits up to five
   seconds for PUBACK. A broker confirmation establishes broker receipt.
   Check PostgreSQL separately for persistence. Connection and publication
   failures stop the run with a nonzero exit status. Delivery can be uncertain
   after a timeout.
4. The first device publishes immediately. A monotonic clock spaces starts by
   `interval / device_count` seconds. With 100 devices this is 100 ms per event,
   or approximately 10 events per second. Only one publish is in flight. Slow
   confirmations reduce throughput and missed slots never trigger catch-up bursts.

The model uses a Monday–Friday 08:00–18:00 UTC workday, an office lunch break
and staggered meeting room and corridor activity. Occupancy drives lights
and cooling. Server rooms stay cooled. Environmental readings vary around
room conditions. Meters derive current from watts and volts and accumulate
kWh over the configured interval. Meter totals and sequences reset on restart.

## Verify PostgreSQL

For a three-pass run on an otherwise idle local stack, check the latest
300 rows and the current POC states. Expect 300 unique IDs with matching
deduplication rows and 100 online devices. The rate uses the elapsed time
between the first and last event. Older rows and other publishers may affect
this sample. Use the event IDs from `--verbose` to identify a specific run.

```bash
docker exec -i nexuscore-timescaledb psql -X -U nexuscore -d nexuscore -v ON_ERROR_STOP=1 <<'SQL'
WITH recent AS (
    SELECT event_id, device_id, timestamp
    FROM public.telemetry
    ORDER BY ingested_at DESC LIMIT 300
)
SELECT count(*) AS events, count(DISTINCT t.event_id) AS unique_ids,
       count(DISTINCT t.device_id) AS devices, count(e.event_id) AS deduplicated,
       round((count(*) - 1) / nullif(extract(epoch FROM
           max(t.timestamp) - min(t.timestamp)), 0), 2) AS events_per_second
FROM recent t
LEFT JOIN public.event_deduplication e USING (event_id, device_id);

SELECT s.connectivity_status, count(*) AS devices, max(s.last_seen_at) AS last_seen
FROM public.device_state s
JOIN public.devices d USING (device_id)
WHERE d.tenant_id = 'd97a341a-7a87-5b4b-98d2-1de051b31019'
GROUP BY s.connectivity_status;
SQL
```

## Automated tests

These use mocked database and broker connections.

```bash
ingestion/.venv/bin/python -m pytest -q simulator/tests
ingestion/.venv/bin/python -m pytest -q ingestion/tests
```
