"""Unit tests for Phase 1 Engineering Operations Center (Feature 1: Device Troubleshooting)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import Mock
from uuid import uuid4

import pytest

from dashboard import ops_center


TENANT_ID = uuid4()
SITE_ID = uuid4()
BLDG_ID = uuid4()
FLOOR_ID = uuid4()
ROOM_ID = uuid4()
DEV_ID = uuid4()
REF_TIME = datetime(2026, 5, 6, 12, 0, 0, tzinfo=UTC)


def _mock_conn(dev_row, history_rows, quarantine_rows):
    conn = Mock()
    tx = Mock()
    tx.__enter__ = Mock(return_value=tx)
    tx.__exit__ = Mock(return_value=False)
    conn.transaction.return_value = tx

    c_ro = Mock()
    c_to = Mock()
    c_dev = Mock(fetchone=Mock(return_value=dev_row))
    c_hist = Mock(fetchall=Mock(return_value=history_rows))
    c_quar = Mock(fetchall=Mock(return_value=quarantine_rows))
    conn.execute.side_effect = [c_ro, c_to, c_dev, c_hist, c_quar]
    return conn


def _dev_row(
    *,
    device_type: str = "environmental_sensor",
    room_type: str = "office",
    last_event_ts: datetime | None = REF_TIME - timedelta(seconds=5),
    latest_meas: dict | None = None,
    connectivity: str | None = "online",
):
    return (
        DEV_ID,
        "TEMP-001",
        TENANT_ID,
        SITE_ID,
        BLDG_ID,
        "Building A",
        FLOOR_ID,
        "Floor 1",
        1,
        ROOM_ID,
        "A101 Office",
        room_type,
        device_type,
        "active",
        connectivity,
        last_event_ts,
        last_event_ts,
        latest_meas,
    )


def test_device_troubleshooting_fresh_normal_device() -> None:
    hist = [
        (uuid4(), REF_TIME - timedelta(seconds=5), REF_TIME - timedelta(seconds=4), 3, {"temperature": 21.8}),
        (uuid4(), REF_TIME - timedelta(seconds=15), REF_TIME - timedelta(seconds=14), 2, {"temperature": 21.7}),
        (uuid4(), REF_TIME - timedelta(seconds=25), REF_TIME - timedelta(seconds=24), 1, {"temperature": 21.6}),
    ]
    conn = _mock_conn(
        _dev_row(latest_meas={"temperature": 21.8, "humidity": 45.0, "air_quality": 420}),
        hist,
        [],
    )
    res = ops_center.fetch_device_troubleshooting(
        conn, tenant_id=TENANT_ID, device_id=DEV_ID, hours=24, reference_time=REF_TIME
    )

    executed_sql = [c.args[0] for c in conn.execute.call_args_list]
    assert executed_sql[0] == "SET TRANSACTION READ ONLY"
    assert "statement_timeout" in executed_sql[1]
    assert "WHERE device_id = %s" in executed_sql[4]
    assert res["device"]["freshness_status"] == "fresh"
    assert res["device"]["units"]["air_quality"] == "unknown (unratified)"
    assert res["rule_based_anomalies"] == []
    assert res["history_trend"]["total_points_in_window"] == 3
    assert res["downtime_gaps"]["gap_count"] == 0
    assert res["quarantine_evidence"]["unattributed_quarantine_excluded"] is True
    assert any("predictive failure is not claimed" in u.lower() for u in res["unknown_conditions"])
    assert res["provenance"]["simulated"] is True


def test_device_troubleshooting_stale_with_gaps_and_quarantine() -> None:
    stale_ts = REF_TIME - timedelta(seconds=180)
    hist = [
        (uuid4(), stale_ts, stale_ts + timedelta(seconds=1), 2, {"power": 1200.0}),
        (uuid4(), stale_ts - timedelta(seconds=120), stale_ts - timedelta(seconds=119), 1, {"power": 1150.0}),
    ]
    quar = [(uuid4(), uuid4(), "schema_validation_failed", REF_TIME - timedelta(minutes=10))]
    conn = _mock_conn(
        _dev_row(
            device_type="energy_meter",
            last_event_ts=stale_ts,
            latest_meas={"power": 1200.0, "energy": 5.2},
        ),
        hist,
        quar,
    )
    res = ops_center.fetch_device_troubleshooting(
        conn, tenant_id=TENANT_ID, device_id=DEV_ID, hours=24, reference_time=REF_TIME
    )

    assert res["device"]["freshness_status"] == "stale"
    codes = {a["code"] for a in res["rule_based_anomalies"]}
    assert {"stale_telemetry", "downtime_gaps_detected", "device_quarantine_rejections"} <= codes
    assert res["downtime_gaps"]["gap_count"] == 1
    assert res["quarantine_evidence"]["total_in_window"] == 1
    assert any("unknown" in u.lower() and "exceeded" in u.lower() for u in res["unknown_conditions"])


def test_device_troubleshooting_never_seen_marks_missing_data_unknown() -> None:
    conn = _mock_conn(
        _dev_row(last_event_ts=None, latest_meas=None, connectivity=None),
        [],
        [],
    )
    res = ops_center.fetch_device_troubleshooting(
        conn, tenant_id=TENANT_ID, device_id=DEV_ID, hours=24, reference_time=REF_TIME
    )

    assert res["device"]["freshness_status"] == "never_seen"
    assert res["device"]["connectivity_status"] == "unknown"
    assert res["history_trend"]["total_points_in_window"] == 0
    assert res["downtime_gaps"]["coverage_ratio"] == 0.0
    assert any(a["code"] == "never_seen_device" for a in res["rule_based_anomalies"])
    assert any("never_seen is not healthy" in u.lower() for u in res["unknown_conditions"])
    assert any("empty/null" in u.lower() for u in res["unknown_conditions"])


def test_device_troubleshooting_clock_anomaly_flags_future_timestamp() -> None:
    future_ts = REF_TIME + timedelta(seconds=95)
    conn = _mock_conn(
        _dev_row(last_event_ts=future_ts, latest_meas={"temperature": 22.0}),
        [(uuid4(), future_ts, REF_TIME, 1, {"temperature": 22.0})],
        [],
    )
    res = ops_center.fetch_device_troubleshooting(
        conn, tenant_id=TENANT_ID, device_id=DEV_ID, hours=24, reference_time=REF_TIME
    )

    assert res["device"]["freshness_status"] == "clock_anomaly"
    assert any(a["code"] == "clock_skew_future_timestamp" for a in res["rule_based_anomalies"])
    assert any("ahead of server utc time" in u.lower() for u in res["unknown_conditions"])
    assert any("ntp" in s["step"].lower() for s in res["recommended_steps"])


def test_device_troubleshooting_missing_device_raises_lookup_error() -> None:
    conn = _mock_conn(None, [], [])
    with pytest.raises(LookupError, match="not found in tenant scope"):
        ops_center.fetch_device_troubleshooting(
            conn, tenant_id=TENANT_ID, device_id=DEV_ID, hours=24, reference_time=REF_TIME
        )


def test_commissioning_readiness_groups_by_building_floor_room_and_labels_poc() -> None:
    from unittest.mock import patch

    from analytics.readings import FreshnessStatus, LatestDeviceReading
    from dashboard import queries

    b_a = uuid4()
    fl_1 = uuid4()
    rm_1 = uuid4()
    rm_2 = uuid4()
    hierarchy = {
        "buildings": {b_a: {"building_name": "Building A"}},
        "floors": {fl_1: {"floor_name": "Floor 1", "floor_number": 1}},
        "rooms": {
            rm_1: {"room_name": "A101 Office", "room_type": "office"},
            rm_2: {"room_name": "A102 Office", "room_type": "office"},
        },
    }
    latest = [
        LatestDeviceReading(
            device_id=uuid4(), device_code="TEMP-001", tenant_id=TENANT_ID, site_id=SITE_ID,
            building_id=b_a, floor_id=fl_1, room_id=rm_1, device_type="environmental_sensor",
            lifecycle_status="active", connectivity_status="online",
            last_event_timestamp=REF_TIME - timedelta(seconds=5),
            last_newer_event_ingested_at=REF_TIME, latest_measurements={"temperature": 22.0},
            units={}, freshness_status=FreshnessStatus.FRESH, age_seconds=5.0,
        ),
        LatestDeviceReading(
            device_id=uuid4(), device_code="HVAC-001", tenant_id=TENANT_ID, site_id=SITE_ID,
            building_id=b_a, floor_id=fl_1, room_id=rm_2, device_type="hvac",
            lifecycle_status="active", connectivity_status="offline",
            last_event_timestamp=None, last_newer_event_ingested_at=None,
            latest_measurements=None, units={}, freshness_status=FreshnessStatus.NEVER_SEEN,
            age_seconds=None,
        ),
    ]
    with (
        patch.object(queries, "fetch_hierarchy", return_value=hierarchy),
        patch.object(ops_center, "query_latest_readings", return_value=latest),
    ):
        res = ops_center.fetch_commissioning_readiness(
            Mock(), tenant_id=TENANT_ID, reference_time=REF_TIME
        )

    assert res["inventory_basis"] == "simulated_poc_provisioned"
    assert "simulated" in res["inventory_disclaimer"].lower()
    assert res["summary"]["provisioned"] == 2
    assert res["summary"]["fresh"] == 1
    assert res["summary"]["never_seen"] == 1
    assert res["summary"]["ready_rooms"] == 1
    assert res["summary"]["incomplete_rooms"] == 1
    assert len(res["buildings"]) == 1
    assert len(res["floors"]) == 1
    assert len(res["rooms"]) == 2
    rm2_out = next(r for r in res["rooms"] if r["room_name"] == "A102 Office")
    assert rm2_out["status"] == "attention"
    assert rm2_out["attention_devices"][0]["device_code"] == "HVAC-001"


def test_export_bounded_telemetry_csv_json_and_guardrails() -> None:
    import json
    from unittest.mock import patch

    from analytics.readings import HistoricalPage, HistoricalReading

    item = HistoricalReading(
        event_id=uuid4(),
        device_id=DEV_ID,
        device_code="=CMD-001",  # Tests CSV formula-injection neutralization
        tenant_id=TENANT_ID,
        site_id=SITE_ID,
        building_id=BLDG_ID,
        floor_id=FLOOR_ID,
        room_id=ROOM_ID,
        device_type="environmental_sensor",
        timestamp=REF_TIME - timedelta(minutes=5),
        ingested_at=REF_TIME - timedelta(minutes=4),
        sequence_number=7,
        measurements={"temperature": 22.1, "air_quality": 450},
        units={"temperature": "celsius", "air_quality": "unknown"},
    )
    page = HistoricalPage(items=[item], next_cursor="opaque-next")

    with patch.object(ops_center, "query_historical_readings", return_value=page):
        csv_out = ops_center.export_bounded_telemetry(
            Mock(),
            tenant_id=TENANT_ID,
            start_time=REF_TIME - timedelta(hours=2),
            end_time=REF_TIME,
            fmt="csv",
            limit=1,
        )
        assert csv_out["returned_rows"] == 1
        assert csv_out["truncated"] is True
        csv_text = csv_out["body"].decode("utf-8")
        assert "'=CMD-001" in csv_text
        assert "simulated_demo" in csv_text

        json_out = ops_center.export_bounded_telemetry(
            Mock(),
            tenant_id=TENANT_ID,
            start_time=REF_TIME - timedelta(hours=2),
            end_time=REF_TIME,
            fmt="json",
            limit=1,
        )
        parsed = json.loads(json_out["body"].decode("utf-8"))
        assert parsed["export_bounds"]["max_window_days"] == 90
        assert parsed["export_bounds"]["truncated"] is True
        assert parsed["items"][0]["units"]["air_quality"] == "unknown (unratified)"

    # Guardrails: >90 days, >5000 rows, invalid format rejected
    with pytest.raises(ValueError, match="90 days"):
        ops_center.export_bounded_telemetry(
            Mock(),
            tenant_id=TENANT_ID,
            start_time=REF_TIME - timedelta(days=91),
            end_time=REF_TIME,
        )
    with pytest.raises(ValueError, match="between 1 and 5000"):
        ops_center.export_bounded_telemetry(
            Mock(),
            tenant_id=TENANT_ID,
            start_time=REF_TIME - timedelta(hours=1),
            end_time=REF_TIME,
            limit=5001,
        )
    with pytest.raises(ValueError, match="format"):
        ops_center.export_bounded_telemetry(
            Mock(),
            tenant_id=TENANT_ID,
            start_time=REF_TIME - timedelta(hours=1),
            end_time=REF_TIME,
            fmt="xlsx",
        )
