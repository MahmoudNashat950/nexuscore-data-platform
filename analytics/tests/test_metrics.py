from datetime import UTC, datetime, timedelta
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest

from analytics import metrics
from analytics.readings import FreshnessStatus, LatestDeviceReading


TENANT_ID = uuid4()
REF_TIME = datetime(2026, 5, 6, 12, 0, 0, tzinfo=UTC)


def _mock_conn(side_effect):
    conn = Mock()
    tx = Mock()
    tx.__enter__ = Mock(return_value=tx)
    tx.__exit__ = Mock(return_value=False)
    conn.transaction.return_value = tx
    conn.execute.side_effect = side_effect
    return conn


def _latest(status: FreshnessStatus) -> LatestDeviceReading:
    return LatestDeviceReading(
        device_id=uuid4(),
        device_code="DEV-001",
        tenant_id=TENANT_ID,
        site_id=uuid4(),
        building_id=uuid4(),
        floor_id=uuid4(),
        room_id=uuid4(),
        device_type="environmental_sensor",
        lifecycle_status="active",
        connectivity_status="online",
        last_event_timestamp=None if status is FreshnessStatus.NEVER_SEEN else REF_TIME - timedelta(seconds=5),
        last_newer_event_ingested_at=None if status is FreshnessStatus.NEVER_SEEN else REF_TIME,
        latest_measurements={} if status is not FreshnessStatus.NEVER_SEEN else None,
        units={},
        freshness_status=status,
        age_seconds=None if status is FreshnessStatus.NEVER_SEEN else 5.0,
    )


def test_query_ingestion_health_enforces_read_only_and_counter_consistency():
    cur_lag = Mock(fetchone=Mock(return_value=(95, 0.42, 1.85, 4.10, 1)))
    cur_dedup = Mock(fetchone=Mock(return_value=(95,)))
    cur_reasons = Mock(fetchall=Mock(return_value=[("duplicate_json_key", 3), ("unknown_device", 2)]))
    conn = _mock_conn([Mock(), Mock(), cur_lag, cur_dedup, cur_reasons])

    latest = [
        _latest(FreshnessStatus.FRESH),
        _latest(FreshnessStatus.FRESH),
        _latest(FreshnessStatus.STALE),
        _latest(FreshnessStatus.NEVER_SEEN),
        _latest(FreshnessStatus.CLOCK_ANOMALY),
    ]
    with patch.object(metrics, "query_latest_readings", return_value=latest):
        report = metrics.query_ingestion_health(
            conn, tenant_id=TENANT_ID, window_hours=24, reference_time=REF_TIME
        )

    sqls = [c.args[0] for c in conn.execute.call_args_list]
    assert sqls[0] == "SET TRANSACTION READ ONLY"
    assert "statement_timeout" in sqls[1]
    assert report.persisted_telemetry_count == 95
    assert report.dedup_processed_count == 95
    assert report.tenant_or_unattributed_quarantined_count == 5
    assert report.total_handled_count == 100
    assert report.acceptance_rate_pct == 95.0
    assert report.rejection_rate_pct == 5.0
    assert report.acceptance_rate_pct + report.rejection_rate_pct == 100.0
    assert report.p50_lag_seconds == 0.42
    assert report.p95_lag_seconds == 1.85
    assert report.max_lag_seconds == 4.1
    assert report.negative_lag_count == 1
    assert report.fleet_total == 5
    assert report.fleet_fresh == 2
    assert report.fleet_stale == 1
    assert report.fleet_never_seen == 1
    assert report.fleet_clock_anomaly == 1
    assert report.fleet_reporting_ratio == 0.4


def test_query_ingestion_health_handles_zero_events_safely():
    cur_lag = Mock(fetchone=Mock(return_value=(0, None, None, None, 0)))
    cur_dedup = Mock(fetchone=Mock(return_value=(0,)))
    cur_reasons = Mock(fetchall=Mock(return_value=[]))
    conn = _mock_conn([Mock(), Mock(), cur_lag, cur_dedup, cur_reasons])

    with patch.object(metrics, "query_latest_readings", return_value=[]):
        report = metrics.query_ingestion_health(
            conn, tenant_id=TENANT_ID, window_hours=6, reference_time=REF_TIME
        )

    assert report.total_handled_count == 0
    assert report.acceptance_rate_pct is None
    assert report.rejection_rate_pct is None
    assert report.p50_lag_seconds is None
    assert report.fleet_reporting_ratio is None


def test_query_ingestion_health_validates_window_and_timeout():
    with pytest.raises(ValueError, match="window_hours"):
        metrics.query_ingestion_health(Mock(), tenant_id=TENANT_ID, window_hours=0)
    with pytest.raises(ValueError, match="window_hours"):
        metrics.query_ingestion_health(Mock(), tenant_id=TENANT_ID, window_hours=200)
    with pytest.raises(ValueError, match="statement_timeout_ms"):
        metrics.query_ingestion_health(Mock(), tenant_id=TENANT_ID, statement_timeout_ms=-1)
