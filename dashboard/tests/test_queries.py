from datetime import UTC, datetime, timedelta
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest

from analytics.readings import (
    FreshnessStatus,
    HistoricalPage,
    HistoricalReading,
    LatestDeviceReading,
)
from dashboard import queries


TENANT_ID = uuid4()
SITE_ID = uuid4()
BLDG_A = uuid4()
FLOOR_1 = uuid4()
ROOM_OFFICE = uuid4()
ROOM_SERVER = uuid4()
REF_TIME = datetime(2026, 5, 6, 12, 0, 0, tzinfo=UTC)


def _rooms_map():
    return {
        ROOM_OFFICE: {
            "room_id": ROOM_OFFICE,
            "site_id": SITE_ID,
            "building_id": BLDG_A,
            "building_name": "Building A",
            "floor_id": FLOOR_1,
            "floor_name": "Floor 1",
            "floor_number": 1,
            "room_name": "A101 Office",
            "room_type": "office",
        },
        ROOM_SERVER: {
            "room_id": ROOM_SERVER,
            "site_id": SITE_ID,
            "building_id": BLDG_A,
            "building_name": "Building A",
            "floor_id": FLOOR_1,
            "floor_name": "Floor 1",
            "floor_number": 1,
            "room_name": "A105 Server Room",
            "room_type": "server_room",
        },
    }


def _reading(
    code: str,
    device_type: str,
    room_id,
    freshness: FreshnessStatus,
    measurements: dict | None,
    age: float | None = 5.0,
) -> LatestDeviceReading:
    ts = None if freshness is FreshnessStatus.NEVER_SEEN else REF_TIME - timedelta(seconds=age or 0)
    return LatestDeviceReading(
        device_id=uuid4(),
        device_code=code,
        tenant_id=TENANT_ID,
        site_id=SITE_ID,
        building_id=BLDG_A,
        floor_id=FLOOR_1,
        room_id=room_id,
        device_type=device_type,
        lifecycle_status="active",
        connectivity_status="online" if ts else "offline",
        last_event_timestamp=ts,
        last_newer_event_ingested_at=ts,
        latest_measurements=measurements,
        units={"air_quality": "unknown"} if device_type == "environmental_sensor" else {},
        freshness_status=freshness,
        age_seconds=age,
    )


def _mock_conn(side_effect=None):
    conn = Mock()
    tx = Mock()
    tx.__enter__ = Mock(return_value=tx)
    tx.__exit__ = Mock(return_value=False)
    conn.transaction.return_value = tx
    if side_effect is not None:
        conn.execute.side_effect = side_effect
    return conn


def test_fetch_quarantine_summary_uses_read_only_tx_and_computes_rate():
    qid = uuid4()
    cur_reasons = Mock(fetchall=Mock(return_value=[("duplicate_json_key", 3), ("unknown_device", 1)]))
    cur_recent = Mock(
        fetchall=Mock(
            return_value=[(qid, None, None, "duplicate_json_key", REF_TIME - timedelta(minutes=2))]
        )
    )
    cur_accepted = Mock(fetchone=Mock(return_value=(96,)))
    conn = _mock_conn(
        side_effect=[Mock(), Mock(), cur_reasons, cur_recent, cur_accepted]
    )

    result = queries.fetch_quarantine_summary(
        conn, tenant_id=TENANT_ID, hours=24, limit=10, reference_time=REF_TIME
    )

    executed = [c.args[0] for c in conn.execute.call_args_list]
    assert executed[0] == "SET TRANSACTION READ ONLY"
    assert "statement_timeout" in executed[1]
    assert "d.tenant_id = %s" in executed[2]
    assert result["total_quarantined"] == 4
    assert result["total_accepted"] == 96
    assert result["acceptance_rate_pct"] == 96.0
    assert result["provenance"]["simulated"] is True
    assert result["recent"][0]["quarantine_id"] == str(qid)

    conn_unscoped = _mock_conn()
    with pytest.raises(ValueError, match="tenant_id is required"):
        queries.fetch_quarantine_summary(conn_unscoped, hours=24, limit=10, reference_time=REF_TIME)
    conn_unscoped.execute.assert_not_called()


def test_fetch_overview_separates_feeder_and_end_use_and_labels_air_quality():
    latest = [
        _reading("ENERGY-001", "energy_meter", ROOM_OFFICE, FreshnessStatus.FRESH, {"power": 2000.0, "energy": 1.25}),
        _reading("HVAC-001", "hvac", ROOM_OFFICE, FreshnessStatus.FRESH, {"power": 900.0, "mode": "cool", "temperature": 22.0}),
        _reading("LIGHT-001", "smart_lighting", ROOM_OFFICE, FreshnessStatus.FRESH, {"power": 10.0, "light_status": True}),
        _reading("OCC-001", "occupancy_sensor", ROOM_OFFICE, FreshnessStatus.FRESH, {"occupancy": False, "motion_detected": False}),
        _reading("TEMP-001", "environmental_sensor", ROOM_SERVER, FreshnessStatus.FRESH, {"temperature": 23.4, "humidity": 45.0, "air_quality": 500}),
        _reading("TEMP-002", "environmental_sensor", ROOM_OFFICE, FreshnessStatus.STALE, {"temperature": 29.0}, age=120.0),
        _reading("TEMP-003", "environmental_sensor", ROOM_OFFICE, FreshnessStatus.NEVER_SEEN, None, age=None),
        _reading("TEMP-004", "environmental_sensor", ROOM_OFFICE, FreshnessStatus.CLOCK_ANOMALY, {"temperature": 20.0}, age=-30.0),
    ]
    hierarchy = {
        "tenant": {"tenant_id": str(TENANT_ID), "name": "NexusCore POC"},
        "sites": [{"site_id": str(SITE_ID), "name": "Main Campus", "address": None}],
        "buildings": {BLDG_A: {"building_id": BLDG_A, "site_id": SITE_ID, "building_name": "Building A"}},
        "floors": {},
        "rooms": _rooms_map(),
    }
    q_summary = {
        "window_hours": 24,
        "total_quarantined": 2,
        "total_accepted": 98,
        "acceptance_rate_pct": 98.0,
        "by_reason": [{"rejection_reason": "duplicate_json_key", "count": 2}],
        "recent": [],
        "provenance": queries.DEMO_PROVENANCE,
    }

    with (
        patch.object(queries, "fetch_hierarchy", return_value=hierarchy),
        patch.object(queries, "query_latest_readings", return_value=latest),
        patch.object(queries, "fetch_quarantine_summary", return_value=q_summary),
    ):
        overview = queries.fetch_overview(Mock(), tenant_id=TENANT_ID, reference_time=REF_TIME)

    assert overview["fleet"] == {
        "total": 8,
        "fresh": 5,
        "stale": 1,
        "never_seen": 1,
        "clock_anomaly": 1,
        "reporting_pct": 62.5,
    }
    # Feeder is NOT summed with HVAC/lighting (no double-counting).
    assert overview["energy"]["feeder_power_w"] == 2000.0
    assert overview["energy"]["hvac_power_w"] == 900.0
    assert overview["energy"]["lighting_power_w"] == 10.0
    assert overview["energy"]["cumulative_energy_kwh"] == 1.25
    assert overview["environment"]["air_quality_unit"] == "unknown (unratified)"
    assert overview["environment"]["server_room_max_temp_c"] == 23.4
    assert overview["occupancy"] == {
        "monitored_rooms": 1,
        "occupied_rooms": 0,
        "occupancy_rate_pct": 0.0,
    }
    assert overview["provenance"]["ai_enabled"] is False
    insight_ids = {i["id"] for i in overview["insights"]}
    assert insight_ids == {
        "stale-devices",
        "never-seen-devices",
        "clock-anomaly-devices",
        "server-room-thermal",
        "unoccupied-energy-waste",
        "quarantine-incidents",
    }
    assert all(i["rule_based"] is True and i["ai_generated"] is False for i in overview["insights"])


def test_fetch_trends_averages_per_device_before_summing_bucket_power():
    dev_m1 = uuid4()
    dev_m2 = uuid4()
    t0 = datetime(2026, 5, 6, 11, 50, 0, tzinfo=UTC)
    items = [
        HistoricalReading(
            event_id=uuid4(), device_id=dev_m1, device_code="ENERGY-001",
            tenant_id=TENANT_ID, site_id=SITE_ID, building_id=BLDG_A, floor_id=FLOOR_1,
            room_id=ROOM_OFFICE, device_type="energy_meter", timestamp=t0,
            ingested_at=t0, sequence_number=1, measurements={"power": 1000.0}, units={},
        ),
        HistoricalReading(
            event_id=uuid4(), device_id=dev_m1, device_code="ENERGY-001",
            tenant_id=TENANT_ID, site_id=SITE_ID, building_id=BLDG_A, floor_id=FLOOR_1,
            room_id=ROOM_OFFICE, device_type="energy_meter", timestamp=t0 + timedelta(seconds=30),
            ingested_at=t0, sequence_number=2, measurements={"power": 1200.0}, units={},
        ),
        HistoricalReading(
            event_id=uuid4(), device_id=dev_m2, device_code="ENERGY-002",
            tenant_id=TENANT_ID, site_id=SITE_ID, building_id=BLDG_A, floor_id=FLOOR_1,
            room_id=ROOM_SERVER, device_type="energy_meter", timestamp=t0 + timedelta(seconds=30),
            ingested_at=t0, sequence_number=1, measurements={"power": 3000.0}, units={},
        ),
    ]
    hierarchy = {"rooms": _rooms_map(), "buildings": {}, "floors": {}, "sites": [], "tenant": None}
    with (
        patch.object(queries, "fetch_hierarchy", return_value=hierarchy),
        patch.object(queries, "query_historical_readings", return_value=HistoricalPage(items=items, next_cursor=None)),
    ):
        trends = queries.fetch_trends(
            Mock(), tenant_id=TENANT_ID, hours=2, bucket_minutes=5, reference_time=REF_TIME
        )

    assert len(trends["series"]) == 1
    # mean(1000, 1200) + mean(3000) = 4100.0 (not 5200.0)
    assert trends["series"][0]["feeder_power_w"] == 4100.0
    assert trends["sampled_events"] == 3


def test_fetch_devices_filters_by_freshness_and_search():
    latest = [
        _reading("TEMP-001", "environmental_sensor", ROOM_SERVER, FreshnessStatus.FRESH, {"temperature": 21.5, "air_quality": 430}),
        _reading("TEMP-002", "environmental_sensor", ROOM_OFFICE, FreshnessStatus.STALE, {"temperature": 23.0, "air_quality": 600}, age=90.0),
    ]
    hierarchy = {"rooms": _rooms_map(), "buildings": {}, "floors": {}, "sites": [], "tenant": None}
    with (
        patch.object(queries, "fetch_hierarchy", return_value=hierarchy),
        patch.object(queries, "query_latest_readings", return_value=latest),
    ):
        res = queries.fetch_devices(
            Mock(), tenant_id=TENANT_ID, freshness="stale", search="office", reference_time=REF_TIME
        )
    assert res["total"] == 1
    assert res["devices"][0]["device_code"] == "TEMP-002"
    assert res["devices"][0]["units"]["air_quality"] == "unknown (unratified)"

    with pytest.raises(ValueError, match="Unsupported freshness filter"):
        queries.fetch_devices(Mock(), tenant_id=TENANT_ID, freshness="bogus")


def test_fetch_advanced_analytics_combines_health_and_domain_metrics():
    from analytics.metrics import IngestionHealthReport

    fake_health = IngestionHealthReport(
        tenant_id=TENANT_ID,
        window_hours=2,
        window_start=REF_TIME - timedelta(hours=2),
        window_end=REF_TIME,
        persisted_telemetry_count=720,
        dedup_processed_count=720,
        tenant_or_unattributed_quarantined_count=6,
        total_handled_count=726,
        acceptance_rate_pct=99.174,
        rejection_rate_pct=0.826,
        quarantine_by_reason=(("duplicate_json_key", 4), ("unknown_device", 2)),
        p50_lag_seconds=0.04,
        p95_lag_seconds=0.11,
        max_lag_seconds=0.25,
        negative_lag_count=0,
        fleet_total=100,
        fleet_fresh=91,
        fleet_stale=6,
        fleet_never_seen=3,
        fleet_clock_anomaly=0,
        fleet_reporting_ratio=0.91,
    )
    fake_energy = {"total_feeder_energy_kwh": 42.5, "total_counter_resets": 0, "meters": []}
    fake_env = {"avg_temp_c": 22.1, "air_quality_unit": "unknown", "hvac_cooling_duty_pct": 60.0}
    fake_occ = {"deduplicated_occupancy_rate_pct": 55.0, "total_downtime_gaps": 2, "devices": []}

    with (
        patch.object(queries, "query_ingestion_health", return_value=fake_health),
        patch.object(queries, "query_energy_analytics", return_value=fake_energy),
        patch.object(queries, "query_environment_hvac_analytics", return_value=fake_env),
        patch.object(queries, "query_occupancy_and_coverage", return_value=fake_occ),
    ):
        res = queries.fetch_advanced_analytics(
            Mock(),
            tenant_id=TENANT_ID,
            building_id=BLDG_A,
            hours=2,
            reference_time=REF_TIME,
        )

    assert res["window_hours"] == 2
    assert res["building_id"] == str(BLDG_A)
    assert res["ingestion_health"]["scope"] == "tenant_wide"
    assert res["ingestion_health"]["p95_lag_seconds"] == 0.11
    assert res["ingestion_health"]["quarantine_by_reason"][0] == {
        "rejection_reason": "duplicate_json_key",
        "count": 4,
    }
    assert res["energy"]["total_feeder_energy_kwh"] == 42.5
    assert res["environment_hvac"]["air_quality_unit"] == "unknown (unratified)"
    assert res["occupancy_coverage"]["deduplicated_occupancy_rate_pct"] == 55.0
    assert res["provenance"]["mode"] == "simulated_demo"
    assert res["provenance"]["ai_enabled"] is False

    with pytest.raises(ValueError, match="hours must be an integer between 1 and 24"):
        queries.fetch_advanced_analytics(Mock(), tenant_id=TENANT_ID, hours=48)
