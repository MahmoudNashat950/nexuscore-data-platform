# MQTT integration verification command transcript

This is the command record for the [2026-12-13 live verification](telemetry-ingestion.md#9-live-mqtt-verification-on-2026-12-13).
It records commit `e525f9e`, which allowed an isolated search path. Current
ingestion requires an initialized `nexuscore.public` schema. Use the
[current startup instructions](../README.md#start-or-resume-the-local-stack)
for local deployment.
The Python files below were temporary files outside the repository. They use
Python 3.12, Paho MQTT 2.1.0, and the ingestion environment's Psycopg installation.

The containers were already up, so no startup command was executed. For a
stopped local stack the startup command is
`docker compose --env-file .env -f infrastructure/docker-compose.yml up -d --no-recreate`.
Compose does not apply the SQL migrations. These checks ran at the repository root.

```bash
docker compose --env-file .env -f infrastructure/docker-compose.yml ps -a
docker exec nexuscore-timescaledb pg_isready -U nexuscore -d nexuscore
```

## Isolated setup and temporary verification scripts

This transcript targets a local development broker with no other subscribers.
The topic is shared even when database schemas differ. Use a fresh unique
`nc_verify_` ID with 16 hex digits for another run. Stop on a setup error.
Use the [editable ingestion install](telemetry-ingestion.md#8-automated-tests).
Confirm the application and Docker commands target the same local development
database. Keep Python assertions enabled throughout, including during cleanup.
Do not use `-O` or set `PYTHONOPTIMIZE`.

```bash
set -e
export MQTT_CLIENT_ID=nc_verify_57d85526f26248a3
export PGOPTIONS="-c search_path=$MQTT_CLIENT_ID,public"
export PY="$PWD/ingestion/.venv/bin/python"
export WORK="/tmp/$MQTT_CLIENT_ID"
psql_test() {
  docker exec -i -e PGOPTIONS="$PGOPTIONS" nexuscore-timescaledb psql -X -U nexuscore -d nexuscore -v ON_ERROR_STOP=1 "$@"
}
psql_test -c "CREATE SCHEMA $MQTT_CLIENT_ID"
for migration in database/migrations/00[123]_*.sql; do
  psql_test < "$migration"
done
psql_test -c "SELECT current_database(), current_schema();
SELECT table_name, string_agg(column_name, ', ' ORDER BY ordinal_position) FROM information_schema.columns WHERE table_schema=current_schema() GROUP BY table_name ORDER BY 1;
SELECT tgname, tgenabled FROM pg_trigger WHERE tgrelid='devices'::regclass AND NOT tgisinternal;
SELECT hypertable_schema,hypertable_name FROM timescaledb_information.hypertables;
SELECT count(*) FROM pg_tables WHERE schemaname='public';"
mkdir -m 700 "$WORK"
cd "$WORK"
cat > seed.py <<'PY'
import json, os, uuid
from datetime import datetime, timezone
import psycopg
from nexuscore_ingestion.config import settings

run = os.environ["MQTT_CLIENT_ID"]
with psycopg.connect(settings.database_url) as db:
    assert db.execute("SELECT current_schema()").fetchone() == (run,)
    def add(sql, *args):
        return db.execute(sql, args).fetchone()[0]
    t = add("INSERT INTO tenants(name) VALUES(%s) RETURNING tenant_id", run)
    s = add("INSERT INTO sites(tenant_id,name) VALUES(%s,%s) RETURNING site_id", t, run)
    b = add("INSERT INTO buildings(tenant_id,site_id,name) VALUES(%s,%s,%s) RETURNING building_id", t,s,run)
    f = add("INSERT INTO floors(tenant_id,site_id,building_id,name,floor_number) VALUES(%s,%s,%s,%s,1) RETURNING floor_id", t,s,b,run)
    r = add("INSERT INTO rooms(tenant_id,site_id,building_id,floor_id,name,room_type) VALUES(%s,%s,%s,%s,%s,'office') RETURNING room_id", t,s,b,f,run)
    d = add("INSERT INTO devices(tenant_id,site_id,room_id,device_code,device_type) VALUES(%s,%s,%s,%s,'environmental_sensor') RETURNING device_id", t,s,r,run)
    state = db.execute("SELECT connectivity_status FROM device_state WHERE device_id=%s", (d,)).fetchone()
    print("Initial state", state)
    assert state == ("offline",)
    event = dict(event_id=str(uuid.uuid4()), device_id=str(d), tenant_id=str(t), site_id=str(s),
                 timestamp=datetime.now(timezone.utc).isoformat(), sequence_number=1,
                 device_type="environmental_sensor", measurements={"temperature":23.75,"humidity":48})
    print(event)
    with open("event.json","x") as out:
        json.dump(event, out)
PY

cat > observe.py <<'PY'
import logging, runpy, sys
import paho.mqtt.client as mqtt
import psycopg
from nexuscore_ingestion.config import settings

def observe(frame, event, arg):
    if event == "call" and frame.f_code is mqtt.Client.ack.__code__:
        mid = frame.f_locals["mid"]
        counts = db.execute("""
            SELECT (SELECT count(*) FROM telemetry),
                   (SELECT count(*) FROM event_deduplication),
                   (SELECT count(*) FROM telemetry_quarantine)
        """).fetchone()
        print("Before ACK", mid, counts, flush=True)
    if event == "call" and frame.f_code is mqtt.Client._handle_on_message.__code__:
        msg = frame.f_locals["message"]
        print("Delivery", msg.mid, "dup", msg.dup, flush=True)

logging.basicConfig(level=logging.INFO)
with psycopg.connect(settings.database_url, autocommit=True) as db:
    db.execute("SET default_transaction_read_only=on")
    sys.setprofile(observe)
    try:
        runpy.run_module("nexuscore_ingestion.mqtt_subscriber", run_name="__main__")
    except KeyboardInterrupt:
        pass
    finally:
        sys.setprofile(None)
PY

cat > publish.py <<'PY'
import json, os, sys, uuid
import paho.mqtt.publish as mqtt

raw = open("event.json","rb").read()
event = json.loads(raw)
tag = os.environ["MQTT_CLIENT_ID"].encode()
payloads = {
    "valid": raw,
    "malformed": b'{"run":"' + tag + b'",',
    "schema": json.dumps(dict(event, event_id=str(uuid.uuid5(uuid.NAMESPACE_DNS, tag.decode())), measurements={"temperature":"hot"})).encode(),
    "utf8": tag + b"\xff\x00",
    "locked": tag + b"-locked{",
}
if __name__ == "__main__":
    mqtt.single("nexuscore/telemetry", payloads[sys.argv[1]], qos=1, retain=False,
                hostname="localhost", port=1883)
    print("Published", sys.argv[1])
PY

cat > check.py <<'PY'
import base64, sys
from datetime import datetime
import psycopg
from nexuscore_ingestion.config import settings
from publish import event, payloads, tag, json

with psycopg.connect(settings.database_url, options="-c search_path="+tag.decode()+",public -c default_transaction_read_only=on") as db:
    assert db.execute("SELECT current_schema()").fetchone() == (tag.decode(),)
    rows = db.execute("""
        SELECT t.timestamp,t.sequence_number,t.measurements,s.connectivity_status,
               s.last_event_timestamp,s.latest_measurements,d.event_timestamp
        FROM telemetry t JOIN device_state s USING(device_id)
        JOIN event_deduplication d USING(event_id,device_id)
        WHERE t.event_id=%s AND t.device_id=%s
    """, (event["event_id"],event["device_id"])).fetchall()
    counts = db.execute("SELECT (SELECT count(*) FROM telemetry),(SELECT count(*) FROM event_deduplication)").fetchone()
    print("Telemetry and dedup counts",counts,"joined rows",rows)
    stamp, values = datetime.fromisoformat(event["timestamp"]),event["measurements"]
    assert counts == (1,1) and rows == [(stamp,1,values,"online",stamp,values,stamp)]
    q = db.execute("""
        SELECT original_payload,rejection_reason,event_id,device_id
        FROM telemetry_quarantine ORDER BY ingested_at
    """).fetchall()
    print("Quarantine",len(q))
    assert len(q) == len(sys.argv)-1
    for name,(obj,reason,eid,did) in zip(sys.argv[1:],q):
        print(name,reason,eid,did)
        assert reason.strip()
        if name=="schema":
            assert obj==json.loads(payloads[name]) and str(eid)==obj["event_id"] and str(did)==event["device_id"]
        else:
            assert obj["encoding"]=="base64" and base64.b64decode(obj["data"],validate=True)==payloads[name]
        print(name,"payload verified")
PY
"$PY" seed.py
```

## Subscriber, publications, PostgreSQL checks, and failure injection

In a separate terminal, set the same four environment variables from the
repository root and change into `$WORK`. Start the actual module through
the observer and wait for the QoS 1 subscription log. The ordinary entry
point without observation is `python -m nexuscore_ingestion.mqtt_subscriber`.

```bash
PGOPTIONS="$PGOPTIONS -c lock_timeout=1500ms" "$PY" -u observe.py
```

In the setup terminal, run these commands in order. Wait for the subscriber
result before each check. Publisher completion alone only confirms the
publisher-to-broker exchange.

```bash
"$PY" publish.py valid
"$PY" check.py
"$PY" publish.py valid
"$PY" check.py
"$PY" publish.py malformed
"$PY" publish.py schema
"$PY" publish.py utf8
"$PY" check.py malformed schema utf8
```

The following transaction held a share lock on the isolated quarantine table
for three seconds, longer than the subscriber's 1.5-second lock timeout.

```bash
"$PY" - <<'PY'
import os, runpy, sys
import psycopg
from nexuscore_ingestion.config import settings
with psycopg.connect(settings.database_url) as db:
    assert db.execute("SELECT current_schema()").fetchone() == (os.environ["MQTT_CLIENT_ID"],)
    db.execute("LOCK TABLE telemetry_quarantine IN SHARE MODE")
    sys.argv=["publish.py","locked"]
    runpy.run_path("publish.py",run_name="__main__")
    db.execute("SELECT pg_sleep(3)")
    print("Rows while locked", db.execute("SELECT count(*) FROM telemetry_quarantine").fetchone())
PY
"$PY" check.py malformed schema utf8
```

After the timeout, press Ctrl+C in the subscriber terminal, restart with the
same command and client ID, and wait for the redelivery and ACK log. Verify
the fourth quarantine record from the setup terminal.

```bash
"$PY" check.py malformed schema utf8 locked
```

Press Ctrl+C again to stop the subscriber before cleanup.

## Session verification and cleanup of the isolated run

Only use the test ID and schema created in the setup above. Review the
counts and payload checks first. The cleanup expects this exact test case.

```bash
"$PY" - <<'PY'
import os
import paho.mqtt.client as mqtt
cid=os.environ["MQTT_CLIENT_ID"]
assert cid.startswith("nc_verify_")
for clean in (False, True):
    received, sessions, done = [], [], []
    c=mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=cid, clean_session=clean, manual_ack=True)
    def connected(c, userdata, flags, rc, props):
        assert not rc.is_failure
        sessions.append(flags.session_present)
        c.unsubscribe("nexuscore/telemetry")
    c.on_connect=connected
    c.on_message=lambda c,u,m: received.append(m.mid)
    c.on_unsubscribe=lambda *args: done.append(True)
    c.connect("localhost",1883)
    for _ in range(12):
        if done: break
        assert c.loop(1)==mqtt.MQTT_ERR_SUCCESS
    c.disconnect()
    print("clean_session",clean,"session_present",sessions,"redelivered",received)
    assert done and sessions==[not clean] and not received
PY
cat > cleanup.py <<'PY'
import re, uuid
import psycopg
from psycopg import sql
from nexuscore_ingestion.config import settings
from publish import event, tag

schema = tag.decode()
assert re.fullmatch(r"nc_verify_[0-9a-f]{16}", schema)
with psycopg.connect(settings.database_url) as db:
    assert db.execute("SELECT current_schema()").fetchone() == (schema,)
    assert db.execute("SELECT device_id FROM devices WHERE device_code=%s",(schema,)).fetchall()==[(uuid.UUID(event["device_id"]),)]
    tables = ["telemetry","event_deduplication","telemetry_quarantine","device_state",
              "devices","rooms","floors","buildings","sites","tenants"]
    for table in tables:
        name = sql.Identifier(schema,table)
        db.execute(sql.SQL("LOCK TABLE {} IN ACCESS EXCLUSIVE MODE NOWAIT").format(name))
        n = db.execute(sql.SQL("SELECT count(*) FROM {}").format(name)).fetchone()[0]
        print(table,n)
        assert n == (4 if table=="telemetry_quarantine" else 1)
    for table in tables:
        db.execute(sql.SQL("DROP TABLE {} RESTRICT").format(sql.Identifier(schema, table)))
    db.execute(sql.SQL("DROP FUNCTION {}() RESTRICT").format(sql.Identifier(schema,"create_initial_device_state")))
    db.execute(sql.SQL("DROP SCHEMA {} RESTRICT").format(sql.Identifier(schema)))
with psycopg.connect(settings.database_url) as db:
    print("Remaining schema, public tables, test hypertables", db.execute("""
      SELECT to_regnamespace(%s),
        (SELECT count(*) FROM pg_tables WHERE schemaname='public'),
        (SELECT count(*) FROM timescaledb_information.hypertables WHERE hypertable_schema=%s)
    """,(schema,schema)).fetchone())
PY
"$PY" cleanup.py
```
