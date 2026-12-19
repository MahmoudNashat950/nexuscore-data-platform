"""Live Mosquitto + TimescaleDB integration tests for DE-03 / V2-07 (QA-009..011)."""

from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse
from uuid import UUID, uuid4

import paho.mqtt.client as mqtt
import psycopg
import pytest
from psycopg_pool import ConnectionPool

from nexuscore_ingestion import migrations, mqtt_subscriber
from nexuscore_ingestion.config import MQTTSettings, settings
from nexuscore_ingestion.database import _configure_connection
from nexuscore_ingestion.repositories import quarantine as quarantine_repo
from nexuscore_ingestion.repositories import telemetry as telemetry_repo
from nexuscore_ingestion.schemas import TelemetryEvent
from simulator.inventory import load_devices
from simulator.publisher import publish, publisher, simulate
from simulator.telemetry import TelemetryGenerator


def _live_mqtt_enabled() -> bool:
    return (
        os.getenv("NEXUSCORE_RUN_LIVE_MQTT_TESTS") == "1"
        and os.getenv("NEXUSCORE_QA_DISPOSABLE") == "1"
    )


pytestmark = pytest.mark.skipif(
    not _live_mqtt_enabled(),
    reason="Live Mosquitto integration tests require NEXUSCORE_RUN_LIVE_MQTT_TESTS=1 and NEXUSCORE_QA_DISPOSABLE=1",
)


def _assert_safe_env() -> tuple[str, str, int]:
    if not Path("/.dockerenv").exists():
        pytest.fail("Refusing to run live MQTT tests outside a disposable Docker container")
    if os.getenv("PYTHON_DOTENV_DISABLED") != "1":
        pytest.fail("PYTHON_DOTENV_DISABLED must equal '1'")
    raw_url = os.getenv("DATABASE_URL")
    if not raw_url:
        pytest.fail("DATABASE_URL must be explicitly set")
    parsed = urlparse(raw_url)
    if (
        parsed.scheme not in ("postgresql", "postgres")
        or parsed.hostname != "127.0.0.1"
        or parsed.port != 5432
        or parsed.path != "/nexuscore"
    ):
        pytest.fail("DATABASE_URL must target disposable 127.0.0.1:5432/nexuscore")
    broker_host = os.getenv("MQTT_BROKER_HOST", "")
    if broker_host != "qa-mosquitto":
        pytest.fail(f"MQTT_BROKER_HOST must be 'qa-mosquitto', got {broker_host!r}")
    broker_port = int(os.getenv("MQTT_BROKER_PORT", "1883"))
    return raw_url, broker_host, broker_port


def _open_conn() -> psycopg.Connection:
    url, _, _ = _assert_safe_env()
    conn = psycopg.connect(url, connect_timeout=5, autocommit=True)
    try:
        if conn.info.hostaddr != "127.0.0.1" or conn.info.port != 5432:
            pytest.fail("Unexpected PostgreSQL hostaddr/port")
        target = conn.execute("SELECT current_database(), current_schema()").fetchone()
        if target != ("nexuscore", "public"):
            pytest.fail(f"Unexpected database target {target!r}")
    except BaseException:
        conn.close()
        raise
    return conn


def _make_mqtt_config(
    *,
    topic: str,
    client_id: str,
    reconnect_base: float = 0.2,
    reconnect_max: float = 1.0,
) -> MQTTSettings:
    _, broker_host, broker_port = _assert_safe_env()
    cfg = MQTTSettings()
    cfg.broker_host = broker_host
    cfg.broker_port = broker_port
    cfg.topic = topic
    cfg.client_id = client_id
    cfg.keepalive = 30
    cfg.connect_timeout = 5.0
    cfg.suback_timeout = 5.0
    cfg.reconnect_base_delay = reconnect_base
    cfg.reconnect_max_delay = reconnect_max
    return cfg


def _clean_all_telemetry(conn: psycopg.Connection) -> None:
    with conn.transaction():
        conn.execute("DELETE FROM public.telemetry")
        conn.execute("DELETE FROM public.event_deduplication")
        conn.execute("DELETE FROM public.telemetry_quarantine")
        conn.execute(
            """
            UPDATE public.device_state
            SET connectivity_status = 'offline',
                last_seen_at = NULL,
                last_event_timestamp = NULL,
                latest_measurements = NULL,
                offline_since = NULL,
                recovered_at = NULL,
                updated_at = NOW()
            """
        )


def _wait_until(predicate, *, timeout: float = 10.0, interval: float = 0.05, msg: str = "") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(interval)
    raise AssertionError(msg or f"Condition not met within {timeout}s")


@contextmanager
def _running_subscriber(cfg: MQTTSettings):
    url, _, _ = _assert_safe_env()
    sub_pool = ConnectionPool(
        conninfo=url,
        min_size=1,
        max_size=6,
        timeout=settings.db_pool_timeout,
        open=False,
        kwargs={"connect_timeout": settings.db_connect_timeout},
        configure=_configure_connection,
    )
    orig_sub_pool = mqtt_subscriber.pool
    orig_tel_pool = telemetry_repo.pool
    orig_q_pool = quarantine_repo.pool
    mqtt_subscriber.pool = sub_pool
    telemetry_repo.pool = sub_pool
    quarantine_repo.pool = sub_pool

    stop = threading.Event()
    errors_box: list[BaseException] = []

    def _run() -> None:
        try:
            mqtt_subscriber.run_subscriber(stop_event=stop, config=cfg, loop_step=0.05)
        except BaseException as exc:  # noqa: BLE001
            errors_box.append(exc)

    thread = threading.Thread(target=_run, name="qa-mqtt-subscriber", daemon=True)
    thread.start()
    try:
        yield errors_box
    finally:
        stop.set()
        thread.join(timeout=8.0)
        mqtt_subscriber.pool = orig_sub_pool
        telemetry_repo.pool = orig_tel_pool
        quarantine_repo.pool = orig_q_pool


def _wait_subscriber_ready(cfg: MQTTSettings, conn: psycopg.Connection, device) -> None:
    """Publish a real sentinel event on cfg.topic until subscriber persists it (proves SUBACK)."""
    gen = TelemetryGenerator(interval=10.0, seed=99)
    sentinel = gen.next_event(device, datetime.now(UTC))
    with publisher(cfg) as pub:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            publish(pub, cfg.topic, sentinel)
            time.sleep(0.15)
            hit = conn.execute(
                "SELECT 1 FROM public.telemetry WHERE event_id = %s",
                (sentinel.event_id,),
            ).fetchone()
            if hit is not None:
                # Remove sentinel so tests assert exact counts cleanly.
                with conn.transaction():
                    conn.execute("DELETE FROM public.telemetry WHERE event_id = %s", (sentinel.event_id,))
                    conn.execute("DELETE FROM public.event_deduplication WHERE event_id = %s", (sentinel.event_id,))
                return
    raise AssertionError("Subscriber did not become ready (sentinel not persisted)")


@pytest.fixture()
def clean_db():
    with _open_conn() as conn:
        migrations.require_initialized(conn)
        _clean_all_telemetry(conn)
        try:
            yield conn
        finally:
            _clean_all_telemetry(conn)


def _publish_raw(cfg: MQTTSettings, topic: str, payload: bytes) -> None:
    with publisher(cfg) as pub:
        info = pub.publish(topic, payload, qos=1, retain=False)
        info.wait_for_publish(timeout=5.0)
        assert info.is_published()


def test_e2e_mqtt_subscriber_persists_valid_deduplicates_and_quarantines_invalid(
    clean_db: psycopg.Connection,
) -> None:
    devices = load_devices(limit=5)
    topic = f"nexuscore/qa/e2e/{uuid4().hex[:8]}"
    cfg = _make_mqtt_config(topic=topic, client_id=f"qa-e2e-{uuid4().hex[:8]}")
    gen = TelemetryGenerator(interval=10.0, seed=42)
    events = [gen.next_event(d, datetime.now(UTC)) for d in devices]

    unknown_payload = (
        TelemetryEvent(
            event_id=uuid4(),
            device_id=uuid4(),
            tenant_id=str(devices[0].tenant_id),
            site_id=str(devices[0].site_id),
            timestamp=datetime.now(UTC),
            sequence_number=1,
            device_type=devices[0].device_type,
            measurements=events[0].measurements,
        )
        .model_dump_json()
        .encode("utf-8")
    )
    dup_key_payload = (
        f'{{"event_id":"{uuid4()}","device_id":"{devices[0].device_id}","temperature":1,"temperature":2}}'
    ).encode("utf-8")
    bad_utf8_payload = b"\xff\xfe\x00qa-invalid-utf8"

    with _running_subscriber(cfg) as sub_errors:
        _wait_subscriber_ready(cfg, clean_db, devices[0])
        with publisher(cfg) as pub:
            for ev in events:
                publish(pub, topic, ev)
            # Duplicate same event_id for same device.
            publish(pub, topic, events[0])

        _publish_raw(cfg, topic, unknown_payload)
        _publish_raw(cfg, topic, dup_key_payload)
        _publish_raw(cfg, topic, bad_utf8_payload)

        _wait_until(
            lambda: clean_db.execute("SELECT count(*) FROM public.telemetry").fetchone()[0] == 5,
            msg="Expected 5 valid telemetry rows persisted",
        )
        _wait_until(
            lambda: clean_db.execute("SELECT count(*) FROM public.telemetry_quarantine").fetchone()[0] == 3,
            msg="Expected 3 quarantined rows persisted",
        )
        # Allow duplicate message handling to finish cleanly.
        time.sleep(0.3)

    assert sub_errors == []
    assert clean_db.execute("SELECT count(*) FROM public.telemetry").fetchone()[0] == 5
    assert clean_db.execute("SELECT count(*) FROM public.event_deduplication").fetchone()[0] == 5
    assert clean_db.execute(
        "SELECT count(*) FROM public.device_state WHERE connectivity_status = 'online'"
    ).fetchone()[0] == 5

    q_rows = clean_db.execute(
        "SELECT event_id, device_id, original_payload, rejection_reason FROM public.telemetry_quarantine"
    ).fetchall()
    decoded_payloads = [quarantine_repo.decode_quarantine_payload(r[2]) for r in q_rows]
    assert bad_utf8_payload in decoded_payloads
    assert dup_key_payload in decoded_payloads

    dup_row = next(r for r in q_rows if quarantine_repo.decode_quarantine_payload(r[2]) == dup_key_payload)
    assert dup_row[0] is None and dup_row[1] is None


def test_unexpected_obsolete_topic_quarantined_without_telemetry(
    clean_db: psycopg.Connection,
) -> None:
    devices = load_devices(limit=1)
    suffix = uuid4().hex[:8]
    client_id = f"qa-rel007-{suffix}"
    current_topic = f"nexuscore/qa/current/{suffix}"
    obsolete_topic = f"nexuscore/qa/obsolete/{suffix}"
    cfg = _make_mqtt_config(topic=current_topic, client_id=client_id)

    # Pre-register persistent subscription to obsolete_topic under the same client_id.
    suback_event = threading.Event()
    prep = mqtt.Client(
        callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
        client_id=client_id,
        protocol=mqtt.MQTTv311,
        clean_session=False,
    )
    prep.on_connect = lambda c, u, f, rc, p: c.subscribe(obsolete_topic, qos=1)
    prep.on_subscribe = lambda c, u, mid, rc_list, p: suback_event.set()
    prep.connect(cfg.broker_host, cfg.broker_port, cfg.keepalive)
    prep.loop_start()
    try:
        assert suback_event.wait(timeout=5.0), "Failed to pre-subscribe obsolete topic"
    finally:
        prep.disconnect()
        prep.loop_stop()

    raw_bytes = b"\xff\x00qa-obsolete-raw-bytes"
    with _running_subscriber(cfg) as sub_errors:
        _wait_subscriber_ready(cfg, clean_db, devices[0])
        _publish_raw(cfg, obsolete_topic, raw_bytes)
        _wait_until(
            lambda: clean_db.execute("SELECT count(*) FROM public.telemetry_quarantine").fetchone()[0] == 1,
            msg="Expected unexpected-topic delivery to be quarantined",
        )

    assert sub_errors == []
    assert clean_db.execute("SELECT count(*) FROM public.telemetry").fetchone()[0] == 0
    row = clean_db.execute(
        "SELECT event_id, device_id, original_payload, rejection_reason FROM public.telemetry_quarantine"
    ).fetchone()
    assert row[0] is None and row[1] is None
    assert quarantine_repo.decode_quarantine_payload(row[2]) == raw_bytes
    assert "topic" in row[3].lower()


def test_persistent_session_recovery_after_transient_db_failure(
    clean_db: psycopg.Connection,
) -> None:
    devices = load_devices(limit=1)
    topic = f"nexuscore/qa/recovery/{uuid4().hex[:8]}"
    cfg = _make_mqtt_config(
        topic=topic,
        client_id=f"qa-recovery-{uuid4().hex[:8]}",
        reconnect_base=0.2,
        reconnect_max=0.6,
    )
    gen = TelemetryGenerator(interval=10.0, seed=7)
    target = gen.next_event(devices[0], datetime.now(UTC))

    real_save = mqtt_subscriber.save_telemetry
    attempts = {"count": 0}
    failed_once = threading.Event()

    def flaky_save(event: TelemetryEvent) -> bool:
        if event.event_id == target.event_id:
            attempts["count"] += 1
            if attempts["count"] == 1:
                failed_once.set()
                raise psycopg.OperationalError("injected transient db failure")
        return real_save(event)

    orig_save = mqtt_subscriber.save_telemetry
    mqtt_subscriber.save_telemetry = flaky_save
    try:
        with _running_subscriber(cfg) as sub_errors:
            _wait_subscriber_ready(cfg, clean_db, devices[0])
            with publisher(cfg) as pub:
                publish(pub, topic, target)

            assert failed_once.wait(timeout=5.0), "Transient failure was not triggered"
            _wait_until(
                lambda: clean_db.execute(
                    "SELECT count(*) FROM public.telemetry WHERE event_id = %s",
                    (target.event_id,),
                ).fetchone()[0] == 1,
                timeout=10.0,
                msg="Subscriber did not recover and persist redelivered QoS 1 event",
            )
    finally:
        mqtt_subscriber.save_telemetry = orig_save

    assert sub_errors == []
    assert attempts["count"] >= 2
    assert clean_db.execute(
        "SELECT count(*) FROM public.event_deduplication WHERE event_id = %s",
        (target.event_id,),
    ).fetchone()[0] == 1


def test_sustained_100_device_workload_300_events_zero_loss(
    clean_db: psycopg.Connection,
) -> None:
    devices = load_devices()
    assert len(devices) == 100
    topic = f"nexuscore/qa/workload/{uuid4().hex[:8]}"
    cfg = _make_mqtt_config(topic=topic, client_id=f"qa-workload-{uuid4().hex[:8]}")
    gen = TelemetryGenerator(interval=10.0, seed=123)
    stop = threading.Event()

    with _running_subscriber(cfg) as sub_errors:
        _wait_subscriber_ready(cfg, clean_db, devices[0])
        # Reset sentinel state before timed workload.
        _clean_all_telemetry(clean_db)
        start = time.monotonic()
        with publisher(cfg) as pub:
            published = simulate(pub, topic, devices, gen, stop, cycles=3)
        publish_elapsed = time.monotonic() - start

        assert published == 300
        _wait_until(
            lambda: clean_db.execute("SELECT count(*) FROM public.telemetry").fetchone()[0] == 300,
            timeout=15.0,
            msg="Not all 300 sustained-workload events were persisted",
        )
        total_elapsed = time.monotonic() - start

    assert sub_errors == []
    persisted = clean_db.execute("SELECT count(*) FROM public.telemetry").fetchone()[0]
    dedup = clean_db.execute("SELECT count(*) FROM public.event_deduplication").fetchone()[0]
    online = clean_db.execute(
        "SELECT count(*) FROM public.device_state WHERE connectivity_status = 'online'"
    ).fetchone()[0]
    quarantined = clean_db.execute("SELECT count(*) FROM public.telemetry_quarantine").fetchone()[0]

    print(
        f"QA-011 workload: published={published} persisted={persisted} "
        f"publish_s={publish_elapsed:.2f} total_s={total_elapsed:.2f} "
        f"rate_eps={persisted / total_elapsed:.2f}"
    )
    assert persisted == 300
    assert dedup == 300
    assert online == 100
    assert quarantined == 0
