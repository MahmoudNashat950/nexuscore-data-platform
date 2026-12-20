"""Live PostgreSQL/TimescaleDB integration tests for OPS-004 and ANA-003..010."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

import psycopg
import pytest

from analytics.domain_metrics import (
    query_energy_analytics,
    query_environment_hvac_analytics,
    query_occupancy_and_coverage,
)
from analytics.metrics import query_ingestion_health
from nexuscore_ingestion import migrations


def _live_tests_enabled() -> bool:
    return (
        os.getenv("NEXUSCORE_RUN_LIVE_DB_TESTS") == "1"
        and os.getenv("NEXUSCORE_QA_DISPOSABLE") == "1"
    )


pytestmark = pytest.mark.skipif(
    not _live_tests_enabled(),
    reason="Live disposable PostgreSQL integration tests require NEXUSCORE_RUN_LIVE_DB_TESTS=1 and NEXUSCORE_QA_DISPOSABLE=1",
)


def _open_conn() -> psycopg.Connection:
    if not Path("/.dockerenv").exists():
        pytest.fail("Refusing to run live DB tests outside a disposable Docker container")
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
    conn = psycopg.connect(raw_url, connect_timeout=5, autocommit=True)
    try:
        if conn.info.hostaddr != "127.0.0.1" or conn.info.port != 5432:
            pytest.fail("Unexpected PostgreSQL hostaddr/port")
        target = conn.execute("SELECT current_database(), current_schema()").fetchone()
        if target != ("nexuscore", "public"):
            pytest.fail(f"Unexpected target {target!r}")
    except BaseException:
        conn.close()
        raise
    return conn


def test_live_ingestion_health_and_domain_metrics() -> None:
    with _open_conn() as conn:
        migrations.require_initialized(conn)
        devs = conn.execute(
            """
            SELECT device_id, tenant_id, device_type
            FROM public.devices
            WHERE device_type IN ('energy_meter', 'environmental_sensor', 'occupancy_sensor', 'hvac')
            ORDER BY device_code ASC
            """
        ).fetchall()
        by_type = {}
        for did, tid, dtype in devs:
            by_type.setdefault(dtype, (did, tid))
        meter_id, tenant_id = by_type["energy_meter"]
        env_id, _ = by_type["environmental_sensor"]
        occ_id, _ = by_type["occupancy_sensor"]
        hvac_id, _ = by_type["hvac"]
        used_ids = [meter_id, env_id, occ_id, hvac_id]
        now = datetime.now(UTC)
        t0 = now - timedelta(minutes=10)
        q_reason = f"qa-metrics-{uuid4().hex}"

        try:
            with conn.transaction():
                for eid, did, dtype, ts, m in (
                    (uuid4(), meter_id, "energy_meter", t0, '{"power": 1500.0, "energy": 10.0}'),
                    (uuid4(), meter_id, "energy_meter", t0 + timedelta(minutes=5), '{"power": 1800.0, "energy": 10.5}'),
                    (uuid4(), env_id, "environmental_sensor", t0, '{"temperature": 22.1, "humidity": 45.0, "air_quality": 440}'),
                    (uuid4(), occ_id, "occupancy_sensor", t0, '{"occupancy": true}'),
                    (uuid4(), hvac_id, "hvac", t0, '{"mode": "cool", "power": 900.0, "temperature": 21.5}'),
                ):
                    conn.execute(
                        "INSERT INTO public.event_deduplication (event_id, device_id, event_timestamp) VALUES (%s, %s, %s)",
                        (eid, did, ts),
                    )
                    conn.execute(
                        "INSERT INTO public.telemetry (event_id, device_id, timestamp, sequence_number, device_type, measurements) VALUES (%s, %s, %s, 1, %s, %s::jsonb)",
                        (eid, did, ts, dtype, m),
                    )
                conn.execute(
                    "INSERT INTO public.telemetry_quarantine (event_id, device_id, original_payload, rejection_reason) VALUES (NULL, NULL, '{}'::jsonb, %s)",
                    (q_reason,),
                )

            health = query_ingestion_health(conn, tenant_id=tenant_id, window_hours=1, reference_time=now + timedelta(seconds=1))
            assert health.persisted_telemetry_count >= 5
            assert health.tenant_or_unattributed_quarantined_count >= 1
            assert health.acceptance_rate_pct is not None
            assert round(health.acceptance_rate_pct + health.rejection_rate_pct, 2) == 100.0

            energy = query_energy_analytics(conn, tenant_id=tenant_id, start_time=t0 - timedelta(minutes=1), end_time=now)
            assert energy["total_feeder_energy_kwh"] == 0.5
            assert energy["end_use"]["hvac_avg_power_w"] == 900.0

            climate = query_environment_hvac_analytics(conn, tenant_id=tenant_id, start_time=t0 - timedelta(minutes=1), end_time=now)
            assert climate["air_quality_unit"] == "unknown"
            assert climate["hvac_cooling_duty_pct"] == 100.0

            occ = query_occupancy_and_coverage(conn, tenant_id=tenant_id, start_time=t0 - timedelta(minutes=1), end_time=now, bucket_minutes=5)
            assert occ["room_buckets_occupied"] == 1
            assert occ["deduplicated_occupancy_rate_pct"] == 100.0
        finally:
            with conn.transaction():
                conn.execute("DELETE FROM public.telemetry WHERE device_id = ANY(%s)", (used_ids,))
                conn.execute("DELETE FROM public.event_deduplication WHERE device_id = ANY(%s)", (used_ids,))
                conn.execute("DELETE FROM public.telemetry_quarantine WHERE rejection_reason = %s", (q_reason,))
