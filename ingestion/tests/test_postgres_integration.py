"""Live PostgreSQL/TimescaleDB integration tests for DE-02 (disposable QA stack only)."""

from __future__ import annotations

import base64
import hashlib
import os
import re
import tempfile
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import errors
from psycopg_pool import ConnectionPool

from nexuscore_ingestion import migrations, provision
from nexuscore_ingestion.config import settings
from nexuscore_ingestion.database import _configure_connection
from nexuscore_ingestion.repositories import quarantine as quarantine_repo
from nexuscore_ingestion.repositories import telemetry as telemetry_repo
from nexuscore_ingestion.schemas import TelemetryEvent


def _live_tests_enabled() -> bool:
    return (
        os.getenv("NEXUSCORE_RUN_LIVE_DB_TESTS") == "1"
        and os.getenv("NEXUSCORE_QA_DISPOSABLE") == "1"
    )


pytestmark = pytest.mark.skipif(
    not _live_tests_enabled(),
    reason="Live disposable PostgreSQL integration tests require NEXUSCORE_RUN_LIVE_DB_TESTS=1 and NEXUSCORE_QA_DISPOSABLE=1",
)


def _assert_safe_disposable_env() -> str:
    if not Path("/.dockerenv").exists():
        pytest.fail("Refusing to run live DB tests outside a disposable Docker container")
    if os.getenv("PYTHON_DOTENV_DISABLED") != "1":
        pytest.fail("PYTHON_DOTENV_DISABLED must equal '1' for live QA DB tests")
    raw_url = os.getenv("DATABASE_URL")
    if not raw_url:
        pytest.fail("DATABASE_URL must be explicitly set for live QA DB tests")
    parsed = urlparse(raw_url)
    if (
        parsed.scheme not in ("postgresql", "postgres")
        or parsed.hostname != "127.0.0.1"
        or parsed.port != 5432
        or parsed.path != "/nexuscore"
    ):
        pytest.fail("DATABASE_URL must target disposable 127.0.0.1:5432/nexuscore")
    return raw_url


def _assert_safe_connection(conn: psycopg.Connection) -> None:
    if conn.info.hostaddr != "127.0.0.1" or conn.info.port != 5432:
        pytest.fail(
            f"Unexpected connection target hostaddr={conn.info.hostaddr!r} port={conn.info.port!r}"
        )
    target = conn.execute("SELECT current_database(), current_schema()").fetchone()
    if target != ("nexuscore", "public"):
        pytest.fail(f"Unexpected database target {target!r}")


def _open_conn(*, autocommit: bool = True) -> psycopg.Connection:
    url = _assert_safe_disposable_env()
    conn = psycopg.connect(url, connect_timeout=5, autocommit=autocommit)
    try:
        _assert_safe_connection(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def _pick_devices_by_type(conn: psycopg.Connection, device_type: str, count: int = 1) -> list[dict]:
    rows = conn.execute(
        """
        SELECT device_id, tenant_id, site_id, device_type, device_code
        FROM public.devices
        WHERE device_type = %s AND lifecycle_status = 'active'
        ORDER BY device_code ASC
        LIMIT %s
        """,
        (device_type, count),
    ).fetchall()
    assert len(rows) == count, f"Expected at least {count} active {device_type} devices"
    return [
        {
            "device_id": row[0],
            "tenant_id": row[1],
            "site_id": row[2],
            "device_type": row[3],
            "device_code": row[4],
        }
        for row in rows
    ]


def _make_event(
    device: dict,
    *,
    event_id: UUID | None = None,
    timestamp: datetime | None = None,
    sequence_number: int = 1,
    measurements: dict | None = None,
    device_type: str | None = None,
    tenant_id: str | None = None,
    site_id: str | None = None,
) -> TelemetryEvent:
    default_measurements = {
        "environmental_sensor": {"temperature": 22.5, "humidity": 48.0, "air_quality": 42},
        "energy_meter": {"power": 1200.5, "voltage": 230.0, "current": 5.2, "energy": 100.75},
    }
    dtype = device_type or device["device_type"]
    return TelemetryEvent(
        event_id=event_id or uuid4(),
        device_id=device["device_id"],
        tenant_id=tenant_id or str(device["tenant_id"]),
        site_id=site_id or str(device["site_id"]),
        timestamp=timestamp or datetime(2026, 5, 1, 12, 0, 0, tzinfo=UTC),
        sequence_number=sequence_number,
        device_type=dtype,
        measurements=measurements if measurements is not None else default_measurements[dtype],
    )


def _reset_device_rows(conn: psycopg.Connection, device_ids: list[UUID]) -> None:
    if not device_ids:
        return
    with conn.transaction():
        conn.execute("DELETE FROM public.telemetry WHERE device_id = ANY(%s)", (device_ids,))
        conn.execute(
            "DELETE FROM public.event_deduplication WHERE device_id = ANY(%s)",
            (device_ids,),
        )
        conn.execute(
            """
            UPDATE public.devices
            SET lifecycle_status = 'active'
            WHERE device_id = ANY(%s)
            """,
            (device_ids,),
        )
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
            WHERE device_id = ANY(%s)
            """,
            (device_ids,),
        )


@pytest.fixture(scope="module")
def qa_pool():
    url = _assert_safe_disposable_env()
    test_pool = ConnectionPool(
        conninfo=url,
        min_size=2,
        max_size=6,
        timeout=settings.db_pool_timeout,
        open=False,
        kwargs={"connect_timeout": settings.db_connect_timeout},
        configure=_configure_connection,
    )
    test_pool.open(wait=True, timeout=settings.db_pool_timeout)
    orig_tel_pool = telemetry_repo.pool
    orig_q_pool = quarantine_repo.pool
    telemetry_repo.pool = test_pool
    quarantine_repo.pool = test_pool
    try:
        with test_pool.connection() as conn:
            _assert_safe_connection(conn)
            migrations.require_initialized(conn)
        yield test_pool
    finally:
        telemetry_repo.pool = orig_tel_pool
        quarantine_repo.pool = orig_q_pool
        test_pool.close()


@pytest.fixture()
def conn():
    with _open_conn() as connection:
        yield connection


def test_disposable_timescaledb_runtime_and_session_timeouts(qa_pool) -> None:
    with qa_pool.connection() as c:
        _assert_safe_connection(c)
        ext = c.execute(
            "SELECT extname, extversion FROM pg_extension WHERE extname = 'timescaledb'"
        ).fetchone()
        assert ext is not None and ext[0] == "timescaledb"

        ht = c.execute(
            """
            SELECT 1 FROM timescaledb_information.hypertables
            WHERE hypertable_schema = 'public' AND hypertable_name = 'telemetry'
            """
        ).fetchone()
        assert ht is not None

        lock_setting = c.execute(
            "SELECT setting::int, unit FROM pg_settings WHERE name = 'lock_timeout'"
        ).fetchone()
        stmt_setting = c.execute(
            "SELECT setting::int, unit FROM pg_settings WHERE name = 'statement_timeout'"
        ).fetchone()
        assert lock_setting == (settings.db_lock_timeout_ms, "ms")
        assert stmt_setting == (settings.db_statement_timeout_ms, "ms")


def test_migrations_installed_and_idempotent_rerun(conn: psycopg.Connection) -> None:
    migrations.require_initialized(conn)
    history = tuple(
        conn.execute(
            "SELECT filename, sha256 FROM public.schema_migrations ORDER BY filename"
        ).fetchall()
    )
    assert history == migrations.BASELINE_MIGRATIONS

    tables = {
        row[0]
        for row in conn.execute(
            """
            SELECT relname FROM pg_class
            WHERE relnamespace = 'public'::regnamespace
              AND relkind = 'r' AND relpersistence = 'p'
            """
        ).fetchall()
    }
    assert tables == migrations.TABLES

    trigger_enabled = conn.execute(
        """
        SELECT tgenabled FROM pg_trigger
        WHERE tgrelid = 'public.devices'::regclass
          AND tgname = 'trg_create_initial_device_state'
        """
    ).fetchone()
    assert trigger_enabled is not None and trigger_enabled[0] in ("O", "A")

    assert migrations.initialize(conn) is False


def test_migrations_incremental_fixture_atomic_rollback(conn: psycopg.Connection) -> None:
    src_dir = Path("database/migrations")
    with tempfile.TemporaryDirectory() as directory:
        tmp_dir = Path(directory)
        specs = list(migrations.BASELINE_MIGRATIONS)
        for filename, _ in migrations.BASELINE_MIGRATIONS:
            (tmp_dir / filename).write_text(
                (src_dir / filename).read_text(encoding="utf-8"),
                encoding="utf-8",
            )

        m4_name = "004_qa_rollback_probe.sql"
        m4_sql = "CREATE TABLE public.qa_rollback_probe (id integer PRIMARY KEY);\n"
        (tmp_dir / m4_name).write_text(m4_sql, encoding="utf-8")
        specs.append((m4_name, hashlib.sha256(m4_sql.encode()).hexdigest()))

        m5_name = "005_qa_intentional_failure.sql"
        m5_sql = "CREATE TABLE public.qa_bad (id nonexistent_type_xyz);\n"
        (tmp_dir / m5_name).write_text(m5_sql, encoding="utf-8")
        specs.append((m5_name, hashlib.sha256(m5_sql.encode()).hexdigest()))

        with pytest.raises(RuntimeError, match=m5_name):
            migrations.initialize(
                conn,
                migration_specs=tuple(specs),
                expected_tables=migrations.TABLES | {"qa_rollback_probe", "qa_bad"},
                migrations_dir=tmp_dir,
            )

    probe = conn.execute("SELECT to_regclass('public.qa_rollback_probe')").fetchone()[0]
    assert probe is None
    bad = conn.execute("SELECT to_regclass('public.qa_bad')").fetchone()[0]
    assert bad is None
    migrations.require_initialized(conn)


def test_provisioning_counts_and_idempotent_rerun(conn: psycopg.Connection) -> None:
    counts = {
        table: conn.execute(f"SELECT count(*) FROM public.{table}").fetchone()[0]
        for table in (
            "tenants",
            "sites",
            "buildings",
            "floors",
            "rooms",
            "devices",
            "device_state",
        )
    }
    assert counts == {
        "tenants": 1,
        "sites": 1,
        "buildings": 2,
        "floors": 6,
        "rooms": 30,
        "devices": 100,
        "device_state": 100,
    }
    assert provision.provision(conn) == 0


def test_advisory_lock_contention_migrations_and_provision() -> None:
    with _open_conn() as conn_a, _open_conn() as conn_b:
        conn_b.execute("SET lock_timeout = '150ms'")

        # Migration runner advisory lock (61001, 3)
        with conn_a.transaction():
            conn_a.execute("SELECT pg_advisory_xact_lock(61001, 3)")
            with pytest.raises(errors.LockNotAvailable):
                migrations.initialize(conn_b)
        assert migrations.initialize(conn_b) is False

        # Provisioner advisory lock (61001, 7)
        with conn_a.transaction():
            conn_a.execute("SELECT pg_advisory_xact_lock(61001, 7)")
            with pytest.raises(errors.LockNotAvailable):
                provision.provision(conn_b)
        assert provision.provision(conn_b) == 0


def test_transaction_rollback_leaves_no_partial_state(conn: psycopg.Connection) -> None:
    device = _pick_devices_by_type(conn, "environmental_sensor", 1)[0]
    event_id = uuid4()
    ts = datetime(2026, 5, 2, 10, 0, 0, tzinfo=UTC)
    _reset_device_rows(conn, [device["device_id"]])
    try:
        # 1. Explicit application error mid-transaction rolls back all writes.
        with pytest.raises(RuntimeError, match="forced rollback"):
            with conn.transaction():
                conn.execute(
                    """
                    INSERT INTO public.event_deduplication (event_id, device_id, event_timestamp)
                    VALUES (%s, %s, %s)
                    """,
                    (event_id, device["device_id"], ts),
                )
                conn.execute(
                    """
                    INSERT INTO public.telemetry (
                        event_id, device_id, timestamp, sequence_number, device_type, measurements
                    ) VALUES (%s, %s, %s, %s, %s, %s::jsonb)
                    """,
                    (event_id, device["device_id"], ts, 1, "environmental_sensor", '{"temperature": 21}'),
                )
                conn.execute(
                    "UPDATE public.device_state SET connectivity_status = 'online' WHERE device_id = %s",
                    (device["device_id"],),
                )
                raise RuntimeError("forced rollback")

        assert conn.execute(
            "SELECT count(*) FROM public.event_deduplication WHERE event_id = %s",
            (event_id,),
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT count(*) FROM public.telemetry WHERE event_id = %s",
            (event_id,),
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT connectivity_status FROM public.device_state WHERE device_id = %s",
            (device["device_id"],),
        ).fetchone()[0] == "offline"

        # 2. Check constraint failure (chk_telemetry_device_type) rolls back dedup insert too.
        with pytest.raises(errors.CheckViolation) as exc_info:
            with conn.transaction():
                conn.execute(
                    """
                    INSERT INTO public.event_deduplication (event_id, device_id, event_timestamp)
                    VALUES (%s, %s, %s)
                    """,
                    (event_id, device["device_id"], ts),
                )
                conn.execute(
                    """
                    INSERT INTO public.telemetry (
                        event_id, device_id, timestamp, sequence_number, device_type, measurements
                    ) VALUES (%s, %s, %s, %s, %s, %s::jsonb)
                    """,
                    (event_id, device["device_id"], ts, 1, "invalid_type", '{"temperature": 21}'),
                )
        assert exc_info.value.diag.constraint_name == "chk_telemetry_device_type"
        assert conn.execute(
            "SELECT count(*) FROM public.event_deduplication WHERE event_id = %s",
            (event_id,),
        ).fetchone()[0] == 0
    finally:
        _reset_device_rows(conn, [device["device_id"]])


def test_save_telemetry_persists_deduplicates_rejects_cross_device_and_monotonic_state(
    qa_pool, conn: psycopg.Connection
) -> None:
    d1, d2 = _pick_devices_by_type(conn, "environmental_sensor", 2)
    _reset_device_rows(conn, [d1["device_id"], d2["device_id"]])
    t_new = datetime(2026, 5, 3, 12, 0, 0, tzinfo=UTC)
    t_old = datetime(2026, 5, 3, 11, 55, 0, tzinfo=UTC)
    e1 = _make_event(d1, timestamp=t_new, sequence_number=10, measurements={"temperature": 23.4, "humidity": 50.0, "air_quality": 45})
    e_dup_other = _make_event(d2, event_id=e1.event_id, timestamp=t_new, sequence_number=1)
    e_old = _make_event(d1, timestamp=t_old, sequence_number=9, measurements={"temperature": 19.0, "humidity": 60.0, "air_quality": 30})
    try:
        assert telemetry_repo.save_telemetry(e1) is True

        state = conn.execute(
            """
            SELECT connectivity_status, last_event_timestamp, latest_measurements,
                   recovered_at, offline_since
            FROM public.device_state
            WHERE device_id = %s
            """,
            (d1["device_id"],),
        ).fetchone()
        assert state[0] == "online"
        assert state[1] == t_new
        assert state[2] == {"temperature": 23.4, "humidity": 50.0, "air_quality": 45}
        assert state[3] is not None
        assert state[4] is None

        # Same-device duplicate is idempotent.
        assert telemetry_repo.save_telemetry(e1) is False
        assert conn.execute(
            "SELECT count(*) FROM public.telemetry WHERE event_id = %s",
            (e1.event_id,),
        ).fetchone()[0] == 1

        # Cross-device collision with same event_id raises DeviceRegistryError.
        with pytest.raises(telemetry_repo.DeviceRegistryError, match="conflicts with registered device"):
            telemetry_repo.save_telemetry(e_dup_other)

        # Out-of-order older event is stored in telemetry but does not regress device_state.
        assert telemetry_repo.save_telemetry(e_old) is True
        assert conn.execute(
            "SELECT count(*) FROM public.telemetry WHERE device_id = %s",
            (d1["device_id"],),
        ).fetchone()[0] == 2
        state_after = conn.execute(
            "SELECT last_event_timestamp, latest_measurements FROM public.device_state WHERE device_id = %s",
            (d1["device_id"],),
        ).fetchone()
        assert state_after[0] == t_new
        assert state_after[1] == {"temperature": 23.4, "humidity": 50.0, "air_quality": 45}
    finally:
        _reset_device_rows(conn, [d1["device_id"], d2["device_id"]])


def test_foreign_key_constraints_and_device_registry_rejections(
    qa_pool, conn: psycopg.Connection
) -> None:
    env_dev = _pick_devices_by_type(conn, "environmental_sensor", 1)[0]
    unknown_id = uuid4()
    ts = datetime(2026, 5, 4, 12, 0, 0, tzinfo=UTC)
    _reset_device_rows(conn, [env_dev["device_id"]])
    try:
        # Direct FK violation on telemetry.
        with pytest.raises(errors.ForeignKeyViolation) as tel_exc:
            with conn.transaction():
                conn.execute(
                    """
                    INSERT INTO public.telemetry (
                        event_id, device_id, timestamp, sequence_number, device_type, measurements
                    ) VALUES (%s, %s, %s, %s, %s, %s::jsonb)
                    """,
                    (uuid4(), unknown_id, ts, 1, "environmental_sensor", '{"temperature": 20}'),
                )
        # TimescaleDB hypertable chunks prefix cloned FK names with "<hypertable_id>_<chunk_id>_".
        tel_constraint = tel_exc.value.diag.constraint_name or ""
        assert re.fullmatch(r"(?:\d+_\d+_)?fk_telemetry_device", tel_constraint), (
            f"Unexpected telemetry FK constraint name: {tel_constraint!r}"
        )
        assert telemetry_repo._is_device_fk_constraint(tel_constraint) is True

        # Direct FK violation on event_deduplication.
        with pytest.raises(errors.ForeignKeyViolation) as dedup_exc:
            with conn.transaction():
                conn.execute(
                    """
                    INSERT INTO public.event_deduplication (event_id, device_id, event_timestamp)
                    VALUES (%s, %s, %s)
                    """,
                    (uuid4(), unknown_id, ts),
                )
        assert dedup_exc.value.diag.constraint_name == "fk_event_deduplication_device"
        assert telemetry_repo._is_device_fk_constraint(dedup_exc.value.diag.constraint_name) is True

        # Deleting a device referenced by telemetry/event_deduplication is rejected by FK.
        assert telemetry_repo.save_telemetry(_make_event(env_dev, timestamp=ts)) is True
        with pytest.raises(errors.ForeignKeyViolation) as del_exc:
            with conn.transaction():
                conn.execute(
                    "DELETE FROM public.devices WHERE device_id = %s",
                    (env_dev["device_id"],),
                )
        assert del_exc.value.diag.constraint_name in {
            "fk_telemetry_device",
            "fk_event_deduplication_device",
        }

        # Even after removing telemetry rows, ON DELETE RESTRICT on event_deduplication blocks delete.
        with conn.transaction():
            conn.execute(
                "DELETE FROM public.telemetry WHERE device_id = %s",
                (env_dev["device_id"],),
            )
        with pytest.raises(errors.ForeignKeyViolation) as dedup_del_exc:
            with conn.transaction():
                conn.execute(
                    "DELETE FROM public.devices WHERE device_id = %s",
                    (env_dev["device_id"],),
                )
        assert dedup_del_exc.value.diag.constraint_name == "fk_event_deduplication_device"

        # Repository rejections: unknown, scope mismatch, device_type mismatch, disabled, retired.
        unknown_event = _make_event({**env_dev, "device_id": unknown_id}, timestamp=ts)
        with pytest.raises(telemetry_repo.DeviceRegistryError, match="Unknown device_id"):
            telemetry_repo.save_telemetry(unknown_event)

        wrong_tenant = _make_event(env_dev, tenant_id=str(uuid4()), timestamp=ts)
        with pytest.raises(telemetry_repo.DeviceRegistryError, match="scope mismatch"):
            telemetry_repo.save_telemetry(wrong_tenant)

        wrong_site = _make_event(env_dev, site_id=str(uuid4()), timestamp=ts)
        with pytest.raises(telemetry_repo.DeviceRegistryError, match="scope mismatch"):
            telemetry_repo.save_telemetry(wrong_site)

        wrong_type = _make_event(env_dev, device_type="energy_meter", timestamp=ts)
        with pytest.raises(telemetry_repo.DeviceRegistryError, match="Device type mismatch"):
            telemetry_repo.save_telemetry(wrong_type)

        for status in ("disabled", "retired"):
            with conn.transaction():
                conn.execute(
                    "UPDATE public.devices SET lifecycle_status = %s WHERE device_id = %s",
                    (status, env_dev["device_id"]),
                )
            with pytest.raises(telemetry_repo.DeviceRegistryError, match=f"lifecycle_status={status}"):
                telemetry_repo.save_telemetry(_make_event(env_dev, timestamp=ts))
    finally:
        _reset_device_rows(conn, [env_dev["device_id"]])


def test_concurrent_device_validation_for_share_and_toctou_prevention(
    qa_pool,
) -> None:
    with _open_conn() as conn_a:
        device = _pick_devices_by_type(conn_a, "environmental_sensor", 1)[0]
        device_id = device["device_id"]
        _reset_device_rows(conn_a, [device_id])
        try:
            # 1. FOR SHARE allows concurrent ingestion on the same active device.
            with conn_a.transaction():
                row = conn_a.execute(
                    """
                    SELECT lifecycle_status FROM public.devices
                    WHERE device_id = %s FOR SHARE
                    """,
                    (device_id,),
                ).fetchone()
                assert row == ("active",)
                assert telemetry_repo.save_telemetry(
                    _make_event(device, timestamp=datetime(2026, 5, 5, 12, 0, 0, tzinfo=UTC))
                ) is True

            # 2. Uncommitted lifecycle_status update blocks save_telemetry's FOR SHARE;
            #    after commit, save_telemetry wakes up and rejects the newly disabled device.
            outcome: dict[str, BaseException | bool | None] = {"result": None, "error": None}
            worker_started = threading.Event()
            toctou_event = _make_event(
                device, timestamp=datetime(2026, 5, 5, 12, 5, 0, tzinfo=UTC)
            )

            def worker() -> None:
                worker_started.set()
                try:
                    outcome["result"] = telemetry_repo.save_telemetry(toctou_event)
                except BaseException as exc:  # noqa: BLE001
                    outcome["error"] = exc

            with conn_a.transaction():
                conn_a.execute(
                    "UPDATE public.devices SET lifecycle_status = 'disabled' WHERE device_id = %s",
                    (device_id,),
                )
                thread = threading.Thread(target=worker)
                thread.start()
                assert worker_started.wait(timeout=2.0)

                # Wait deterministically until PostgreSQL reports the worker waiting on a lock.
                waiting = False
                with _open_conn(autocommit=True) as observer:
                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline:
                        hit = observer.execute(
                            """
                            SELECT 1 FROM pg_stat_activity
                            WHERE datname = 'nexuscore'
                              AND wait_event_type = 'Lock'
                              AND query ILIKE '%FOR SHARE%'
                            LIMIT 1
                            """
                        ).fetchone()
                        if hit is not None:
                            waiting = True
                            break
                        time.sleep(0.02)
                assert waiting, "Worker did not block on FOR SHARE against uncommitted UPDATE"
                assert thread.is_alive()

            thread.join(timeout=5.0)
            assert not thread.is_alive()
            assert isinstance(outcome["error"], telemetry_repo.DeviceRegistryError)
            assert "lifecycle_status=disabled" in str(outcome["error"])
            assert conn_a.execute(
                "SELECT count(*) FROM public.telemetry WHERE event_id = %s",
                (toctou_event.event_id,),
            ).fetchone()[0] == 0
        finally:
            _reset_device_rows(conn_a, [device_id])


def test_jsonb_round_trip_telemetry_and_quarantine(qa_pool, conn: psycopg.Connection) -> None:
    device = _pick_devices_by_type(conn, "environmental_sensor", 1)[0]
    _reset_device_rows(conn, [device["device_id"]])
    reason_prefix = f"qa-jsonb-{uuid4().hex}"
    try:
        # Telemetry JSONB round-trip.
        event = _make_event(
            device,
            timestamp=datetime(2026, 5, 6, 12, 0, 0, tzinfo=UTC),
            measurements={"temperature": 21.75, "humidity": 44, "air_quality": 18.5},
        )
        assert telemetry_repo.save_telemetry(event) is True
        stored_m = conn.execute(
            "SELECT measurements FROM public.telemetry WHERE event_id = %s",
            (event.event_id,),
        ).fetchone()[0]
        assert stored_m == {"temperature": 21.75, "humidity": 44, "air_quality": 18.5}

        # Valid JSON quarantine round-trip.
        qid_event = uuid4()
        valid_payload = (
            f'{{"event_id":"{qid_event}","device_id":"{device["device_id"]}","nested":{{"ok":true,"n":null}}}}'
        ).encode("utf-8")
        assert quarantine_repo.save_quarantine(valid_payload, f"{reason_prefix}-valid") is True
        row = conn.execute(
            """
            SELECT event_id, device_id, original_payload
            FROM public.telemetry_quarantine
            WHERE rejection_reason = %s
            """,
            (f"{reason_prefix}-valid",),
        ).fetchone()
        assert row[0] == qid_event
        assert row[1] == device["device_id"]
        assert quarantine_repo.decode_quarantine_payload(row[2]) == {
            "event_id": str(qid_event),
            "device_id": str(device["device_id"]),
            "nested": {"ok": True, "n": None},
        }

        # Duplicate JSON key quarantine: NULL metadata UUIDs + exact raw bytes.
        dup_payload = (
            f'{{"event_id":"{uuid4()}","device_id":"{device["device_id"]}","temperature":1,"temperature":2}}'
        ).encode("utf-8")
        assert quarantine_repo.save_quarantine(dup_payload, f"{reason_prefix}-dup") is True
        dup_row = conn.execute(
            """
            SELECT event_id, device_id, original_payload
            FROM public.telemetry_quarantine
            WHERE rejection_reason = %s
            """,
            (f"{reason_prefix}-dup",),
        ).fetchone()
        assert dup_row[0] is None
        assert dup_row[1] is None
        assert quarantine_repo.decode_quarantine_payload(dup_row[2]) == dup_payload

        # Invalid UTF-8, NUL escape, literal Base64 wrapper collision, force_raw=True.
        literal_b64 = b'{"encoding":"base64","data":"' + base64.b64encode(b"hi") + b'"}'
        cases = [
            ("utf8", b"\xff\xfe\x00invalid"),
            ("nul", b'{"msg":"a\\u0000b"}'),
            ("wrapper", literal_b64),
            ("forced", b'{"plain":"bytes"}'),
        ]
        for label, payload in cases:
            reason = f"{reason_prefix}-{label}"
            assert quarantine_repo.save_quarantine(
                payload, reason, force_raw=(label == "forced")
            ) is True
            stored = conn.execute(
                "SELECT original_payload FROM public.telemetry_quarantine WHERE rejection_reason = %s",
                (reason,),
            ).fetchone()[0]
            assert quarantine_repo.decode_quarantine_payload(stored) == payload

        # PostgreSQL JSONB input-error savepoint fallback (numeric overflow rejected by PG ::jsonb).
        pg_overflow = b'{"value": 1e999999}'
        reason_pg = f"{reason_prefix}-pg-overflow"
        assert quarantine_repo.save_quarantine(pg_overflow, reason_pg) is True
        stored_pg = conn.execute(
            "SELECT original_payload FROM public.telemetry_quarantine WHERE rejection_reason = %s",
            (reason_pg,),
        ).fetchone()[0]
        assert stored_pg.keys() == {"encoding", "data"}
        assert stored_pg["encoding"] == "base64"
        assert quarantine_repo.decode_quarantine_payload(stored_pg) == pg_overflow
    finally:
        with conn.transaction():
            conn.execute(
                "DELETE FROM public.telemetry_quarantine WHERE rejection_reason LIKE %s",
                (f"{reason_prefix}%",),
            )
        _reset_device_rows(conn, [device["device_id"]])


def test_timescaledb_hypertable_chunks_and_pruning(qa_pool, conn: psycopg.Connection) -> None:
    device = _pick_devices_by_type(conn, "environmental_sensor", 1)[0]
    t1 = datetime(2025, 2, 1, 12, 0, 0, tzinfo=UTC)
    t2 = t1 + timedelta(days=20)
    e1 = _make_event(device, timestamp=t1, sequence_number=1)
    e2 = _make_event(device, timestamp=t2, sequence_number=2)
    try:
        assert telemetry_repo.save_telemetry(e1) is True
        assert telemetry_repo.save_telemetry(e2) is True

        chunk_names = [
            row[0]
            for row in conn.execute(
                """
                SELECT chunk_name FROM timescaledb_information.chunks
                WHERE hypertable_schema = 'public' AND hypertable_name = 'telemetry'
                """
            ).fetchall()
        ]
        assert len(chunk_names) >= 2

        explain_lines = [
            row[0]
            for row in conn.execute(
                """
                EXPLAIN (FORMAT TEXT)
                SELECT event_id FROM public.telemetry
                WHERE timestamp >= %s AND timestamp < %s
                """,
                (t1 - timedelta(hours=1), t1 + timedelta(hours=1)),
            ).fetchall()
        ]
        plan = "\n".join(explain_lines)
        scanned_chunks = [name for name in chunk_names if name in plan]
        assert len(scanned_chunks) == 1
        assert len(scanned_chunks) < len(chunk_names)
    finally:
        _reset_device_rows(conn, [device["device_id"]])
