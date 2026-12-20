from datetime import UTC, datetime, timedelta
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest

from analytics import domain_metrics


TENANT_ID = uuid4()
BLDG_A = uuid4()
ROOM_OFFICE = uuid4()
ROOM_SERVER = uuid4()
T0 = datetime(2026, 5, 6, 10, 0, 0, tzinfo=UTC)


def test_compute_reset_safe_energy_kwh_handles_resets():
    samples = [
        (T0, 10.0),
        (T0 + timedelta(minutes=5), 12.5),
        (T0 + timedelta(minutes=10), 1.2),  # reset to 0, then +1.2
        (T0 + timedelta(minutes=15), 2.0),
    ]
    total, resets = domain_metrics.compute_reset_safe_energy_kwh(samples)
    assert resets == 1
    assert total == 4.5  # (12.5 - 10.0) + 1.2 + (2.0 - 1.2)


def test_detect_downtime_gaps_identifies_missing_intervals():
    timestamps = [
        T0,
        T0 + timedelta(seconds=10),
        T0 + timedelta(seconds=60),  # 50s gap > 30s threshold
        T0 + timedelta(seconds=70),
    ]
    gaps = domain_metrics.detect_downtime_gaps(
        timestamps, expected_interval_seconds=10.0, gap_multiplier=3.0
    )
    assert len(gaps) == 1
    assert gaps[0]["duration_seconds"] == 50.0


def test_query_energy_analytics_separates_feeder_and_end_use():
    m1 = uuid4()
    rows = [
        (m1, "ENERGY-001", ROOM_OFFICE, "A101", "office", BLDG_A, "energy_meter", T0, {"power": 2000.0, "energy": 5.0}),
        (m1, "ENERGY-001", ROOM_OFFICE, "A101", "office", BLDG_A, "energy_meter", T0 + timedelta(minutes=5), {"power": 2400.0, "energy": 5.5}),
        (uuid4(), "HVAC-001", ROOM_OFFICE, "A101", "office", BLDG_A, "hvac", T0, {"power": 900.0}),
        (uuid4(), "LIGHT-001", ROOM_OFFICE, "A101", "office", BLDG_A, "smart_lighting", T0, {"power": 12.0}),
    ]
    with patch.object(domain_metrics, "_fetch_scoped_telemetry", return_value=rows):
        res = domain_metrics.query_energy_analytics(
            Mock(), tenant_id=TENANT_ID, start_time=T0, end_time=T0 + timedelta(hours=1)
        )
    assert res["total_feeder_energy_kwh"] == 0.5
    assert res["meters"][0]["avg_power_w"] == 2200.0
    assert res["meters"][0]["peak_power_w"] == 2400.0
    assert res["end_use"]["hvac_avg_power_w"] == 900.0
    assert res["end_use"]["lighting_avg_power_w"] == 12.0


def test_query_environment_hvac_analytics_marks_air_quality_unknown():
    rows = [
        (uuid4(), "TEMP-001", ROOM_SERVER, "A105 Server", "server_room", BLDG_A, "environmental_sensor", T0, {"temperature": 22.8, "humidity": 44.0, "air_quality": 450}),
        (uuid4(), "HVAC-001", ROOM_SERVER, "A105 Server", "server_room", BLDG_A, "hvac", T0, {"mode": "cool", "temperature": 21.5}),
        (uuid4(), "HVAC-002", ROOM_OFFICE, "A101 Office", "office", BLDG_A, "hvac", T0, {"mode": "off", "temperature": 24.0}),
    ]
    with patch.object(domain_metrics, "_fetch_scoped_telemetry", return_value=rows):
        res = domain_metrics.query_environment_hvac_analytics(
            Mock(), tenant_id=TENANT_ID, start_time=T0, end_time=T0 + timedelta(hours=1)
        )
    assert res["air_quality_unit"] == "unknown"
    assert res["server_temp_exceedances"] == 1
    assert res["hvac_cooling_duty_pct"] == 50.0


def test_query_occupancy_deduplicates_multiple_sensors_per_room_bucket():
    occ1 = uuid4()
    occ2 = uuid4()
    rows = [
        # Two sensors in ROOM_OFFICE in the same 5-minute bucket -> counts as 1 occupied bucket.
        (occ1, "OCC-001", ROOM_OFFICE, "A101", "office", BLDG_A, "occupancy_sensor", T0, {"occupancy": True}),
        (occ2, "OCC-002", ROOM_OFFICE, "A101", "office", BLDG_A, "occupancy_sensor", T0 + timedelta(seconds=10), {"occupancy": False}),
        # Next bucket empty.
        (occ1, "OCC-001", ROOM_OFFICE, "A101", "office", BLDG_A, "occupancy_sensor", T0 + timedelta(minutes=5), {"occupancy": False}),
    ]
    with patch.object(domain_metrics, "_fetch_scoped_telemetry", return_value=rows):
        res = domain_metrics.query_occupancy_and_coverage(
            Mock(),
            tenant_id=TENANT_ID,
            start_time=T0,
            end_time=T0 + timedelta(minutes=10),
            bucket_minutes=5,
            expected_interval_seconds=10.0,
        )
    assert res["room_buckets_observed"] == 2
    assert res["room_buckets_occupied"] == 1
    assert res["deduplicated_occupancy_rate_pct"] == 50.0
    assert res["total_downtime_gaps"] == 1  # occ1 jumped 300s > 30s


def test_window_validation_rejects_naive_or_oversized_bounds():
    naive = datetime(2026, 5, 6, 10, 0, 0)
    with pytest.raises(ValueError, match="timezone-aware"):
        domain_metrics._require_window(naive, T0)
    with pytest.raises(ValueError, match="90 days"):
        domain_metrics._require_window(T0, T0 + timedelta(days=91))
