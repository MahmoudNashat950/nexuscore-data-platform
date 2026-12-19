"""Live PostgreSQL/TimescaleDB integration tests for read-only analytics (DE-02)."""

from __future__ import annotations

import os
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import errors

from analytics.readings import (
    FreshnessStatus,
    query_historical_readings,
    query_latest_readings,
)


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


def _open_conn(*, autocommit: bool = True) -> psycopg.Connection:
    url = _assert_safe_disposable_env()
    conn = psycopg.connect(url, connect_timeout=5, autocommit=autocommit)
    if conn.info.hostaddr != "127.0.0.1" or conn.info.port != 5432:
        conn.close()
        pytest.fail(
            f"Unexpected connection target hostaddr={conn.info.hostaddr!r} port={conn.info.port!r}"
        )
    target = conn.execute("SELECT current_database(), current_schema()").fetchone()
    if target != ("nexuscore", "public"):
        conn.close()
        pytest.fail(f"Unexpected database target {target!r}")
    return conn


def _reset_devices(conn: psycopg.Connection, device_ids: list[UUID]) -> None:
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


@pytest.fixture()
def conn():
    with _open_conn() as connection:
        yield connection


def test_historical_readings_tenant_isolation_filters_bounds_and_keyset_pagination(
    conn: psycopg.Connection,
) -> None:
    rows = conn.execute(
        """
        SELECT d.device_id, d.tenant_id, d.site_id, r.building_id, r.floor_id, d.room_id, d.device_type
        FROM public.devices AS d
        JOIN public.rooms AS r
          ON r.room_id = d.room_id
         AND r.tenant_id = d.tenant_id
         AND r.site_id = d.site_id
        WHERE d.device_type = 'environmental_sensor'
        ORDER BY d.device_code ASC
        LIMIT 2
        """
    ).fetchall()
    assert len(rows) == 2
    d1, d2 = rows
    device_ids = [d1[0], d2[0]]
    tenant_id = d1[1]
    base_ts = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    _reset_devices(conn, device_ids)

    samples = [
        (uuid4(), d1[0], base_ts, 1, '{"temperature": 20.0, "air_quality": 10}'),
        (uuid4(), d1[0], base_ts + timedelta(seconds=10), 2, '{"temperature": 21.0}'),
        (uuid4(), d2[0], base_ts + timedelta(seconds=10), 1, '{"temperature": 22.0}'),
        (uuid4(), d1[0], base_ts + timedelta(seconds=20), 3, '{"temperature": 23.0}'),
        (uuid4(), d1[0], base_ts + timedelta(seconds=30), 4, '{"temperature": 24.0}'),
    ]
    try:
        with conn.transaction():
            for eid, did, ts, seq, m in samples:
                conn.execute(
                    """
                    INSERT INTO public.telemetry (
                        event_id, device_id, timestamp, sequence_number, device_type, measurements
                    ) VALUES (%s, %s, %s, %s, 'environmental_sensor', %s::jsonb)
                    """,
                    (eid, did, ts, seq, m),
                )

        # Tenant isolation: unrelated tenant sees zero rows.
        empty_page = query_historical_readings(
            conn,
            tenant_id=uuid4(),
            start_time=base_ts,
            end_time=base_ts + timedelta(minutes=1),
        )
        assert empty_page.items == []
        assert empty_page.next_cursor is None

        # Half-open [start_time, end_time): row at base_ts + 30s is excluded.
        bounded = query_historical_readings(
            conn,
            tenant_id=tenant_id,
            start_time=base_ts,
            end_time=base_ts + timedelta(seconds=30),
        )
        assert len(bounded.items) == 4
        assert bounded.items[0].units["air_quality"] == "unknown"
        assert bounded.items[0].units["temperature"] == "celsius"

        # Descending keyset pagination with tied timestamps (limit=2).
        collected_desc: list[UUID] = []
        cursor = None
        pages_desc = 0
        while True:
            page = query_historical_readings(
                conn,
                tenant_id=tenant_id,
                start_time=base_ts,
                end_time=base_ts + timedelta(minutes=1),
                limit=2,
                cursor=cursor,
                ascending=False,
            )
            pages_desc += 1
            collected_desc.extend(item.event_id for item in page.items)
            cursor = page.next_cursor
            if cursor is None:
                break
        assert pages_desc == 3
        expected_desc = [
            s[0]
            for s in sorted(samples, key=lambda r: (r[2], r[0]), reverse=True)
        ]
        assert collected_desc == expected_desc

        # Ascending pagination + cursor filter-mismatch rejection.
        page_asc = query_historical_readings(
            conn,
            tenant_id=tenant_id,
            start_time=base_ts,
            end_time=base_ts + timedelta(minutes=1),
            limit=2,
            ascending=True,
        )
        assert page_asc.next_cursor is not None
        with pytest.raises(ValueError, match="Cursor does not match current query filters"):
            query_historical_readings(
                conn,
                tenant_id=tenant_id,
                site_id=d1[2],
                start_time=base_ts,
                end_time=base_ts + timedelta(minutes=1),
                limit=2,
                cursor=page_asc.next_cursor,
                ascending=True,
            )

        # Device filter isolates only d2.
        d2_page = query_historical_readings(
            conn,
            tenant_id=tenant_id,
            device_id=d2[0],
            start_time=base_ts,
            end_time=base_ts + timedelta(minutes=1),
        )
        assert [item.event_id for item in d2_page.items] == [samples[2][0]]
    finally:
        _reset_devices(conn, device_ids)


def test_latest_readings_freshness_statuses_on_live_state(conn: psycopg.Connection) -> None:
    rows = conn.execute(
        """
        SELECT device_id, tenant_id FROM public.devices
        ORDER BY device_code ASC
        LIMIT 4
        """
    ).fetchall()
    assert len(rows) == 4
    device_ids = [r[0] for r in rows]
    tenant_id = rows[0][1]
    ref_time = datetime(2026, 6, 2, 12, 0, 0, tzinfo=UTC)
    _reset_devices(conn, device_ids)
    try:
        with conn.transaction():
            # Fresh (10s old <= 30s threshold)
            conn.execute(
                """
                UPDATE public.device_state
                SET connectivity_status = 'online',
                    last_seen_at = %s,
                    last_event_timestamp = %s,
                    latest_measurements = '{"power": 500}'::jsonb
                WHERE device_id = %s
                """,
                (ref_time - timedelta(seconds=5), ref_time - timedelta(seconds=10), device_ids[0]),
            )
            # Stale (90s old > 30s threshold)
            conn.execute(
                """
                UPDATE public.device_state
                SET connectivity_status = 'online',
                    last_seen_at = %s,
                    last_event_timestamp = %s,
                    latest_measurements = '{"power": 400}'::jsonb
                WHERE device_id = %s
                """,
                (ref_time - timedelta(seconds=80), ref_time - timedelta(seconds=90), device_ids[1]),
            )
            # Clock anomaly (future timestamp)
            conn.execute(
                """
                UPDATE public.device_state
                SET connectivity_status = 'online',
                    last_seen_at = %s,
                    last_event_timestamp = %s,
                    latest_measurements = '{"power": 300}'::jsonb
                WHERE device_id = %s
                """,
                (ref_time, ref_time + timedelta(seconds=45), device_ids[2]),
            )
            # device_ids[3] remains never_seen.

        by_id = {
            r.device_id: r
            for r in query_latest_readings(
                conn,
                tenant_id=tenant_id,
                reference_time=ref_time,
                freshness_threshold_seconds=30.0,
                limit=100,
            )
        }
        assert by_id[device_ids[0]].freshness_status is FreshnessStatus.FRESH
        assert by_id[device_ids[0]].age_seconds == 10.0
        assert by_id[device_ids[0]].last_newer_event_ingested_at == ref_time - timedelta(seconds=5)
        assert by_id[device_ids[1]].freshness_status is FreshnessStatus.STALE
        assert by_id[device_ids[1]].age_seconds == 90.0
        assert by_id[device_ids[2]].freshness_status is FreshnessStatus.CLOCK_ANOMALY
        assert by_id[device_ids[2]].age_seconds == -45.0
        assert by_id[device_ids[3]].freshness_status is FreshnessStatus.NEVER_SEEN
        assert by_id[device_ids[3]].age_seconds is None
    finally:
        _reset_devices(conn, device_ids)


def test_read_only_transaction_enforcement(conn: psycopg.Connection) -> None:
    tenant_id = conn.execute("SELECT tenant_id FROM public.tenants LIMIT 1").fetchone()[0]
    with pytest.raises(errors.ReadOnlySqlTransaction):
        with conn.transaction():
            conn.execute("SET TRANSACTION READ ONLY")
            conn.execute(
                "INSERT INTO public.telemetry_quarantine (original_payload, rejection_reason) "
                "VALUES ('{}'::jsonb, 'should-fail')"
            )

    before_counts = {
        table: conn.execute(f"SELECT count(*) FROM public.{table}").fetchone()[0]
        for table in ("telemetry", "device_state", "devices")
    }
    query_historical_readings(
        conn,
        tenant_id=tenant_id,
        start_time=datetime(2026, 6, 1, 0, 0, 0, tzinfo=UTC),
        end_time=datetime(2026, 6, 2, 0, 0, 0, tzinfo=UTC),
    )
    query_latest_readings(conn, tenant_id=tenant_id, limit=10)
    after_counts = {
        table: conn.execute(f"SELECT count(*) FROM public.{table}").fetchone()[0]
        for table in ("telemetry", "device_state", "devices")
    }
    assert after_counts == before_counts


def test_statement_timeout_enforcement_on_historical_and_latest_queries() -> None:
    with _open_conn() as lock_conn:
        tenant_id = lock_conn.execute("SELECT tenant_id FROM public.tenants LIMIT 1").fetchone()[0]

        for table_name, action in (
            (
                "telemetry",
                lambda c: query_historical_readings(
                    c,
                    tenant_id=tenant_id,
                    start_time=datetime(2026, 6, 1, 0, 0, 0, tzinfo=UTC),
                    end_time=datetime(2026, 6, 2, 0, 0, 0, tzinfo=UTC),
                    statement_timeout_ms=100,
                ),
            ),
            (
                "device_state",
                lambda c: query_latest_readings(
                    c,
                    tenant_id=tenant_id,
                    limit=10,
                    statement_timeout_ms=100,
                ),
            ),
        ):
            outcome: dict[str, BaseException | None] = {"error": None}
            done = threading.Event()

            def run_query() -> None:
                try:
                    with _open_conn() as reader:
                        reader.execute("SET lock_timeout = '0'")
                        action(reader)
                except BaseException as exc:  # noqa: BLE001
                    outcome["error"] = exc
                finally:
                    done.set()

            with lock_conn.transaction():
                lock_conn.execute(f"LOCK TABLE public.{table_name} IN ACCESS EXCLUSIVE MODE")
                thread = threading.Thread(target=run_query)
                start = time.monotonic()
                thread.start()
                assert done.wait(timeout=5.0), f"Query on {table_name} did not time out"
                elapsed = time.monotonic() - start
                thread.join(timeout=2.0)

            assert isinstance(outcome["error"], errors.QueryCanceled), (
                f"Expected QueryCanceled on {table_name}, got {outcome['error']!r}"
            )
            assert elapsed < 3.0
