from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, Mock
from uuid import UUID

import pytest

from analytics.readings import (
    DEFAULT_FRESHNESS_SECONDS,
    MAX_LIMIT,
    MEASUREMENT_UNITS,
    FreshnessStatus,
    classify_freshness,
    query_historical_readings,
    query_latest_readings,
)


TENANT = UUID("550e8400-e29b-41d4-a716-446655440010")
OTHER_TENANT = UUID("550e8400-e29b-41d4-a716-446655440011")
SITE = UUID("550e8400-e29b-41d4-a716-446655440020")
BUILDING = UUID("550e8400-e29b-41d4-a716-446655440030")
FLOOR = UUID("550e8400-e29b-41d4-a716-446655440040")
ROOM = UUID("550e8400-e29b-41d4-a716-446655440050")
DEVICE = UUID("550e8400-e29b-41d4-a716-446655440001")
EVENT_1 = UUID("550e8400-e29b-41d4-a716-446655440101")
EVENT_2 = UUID("550e8400-e29b-41d4-a716-446655440102")
NOW = datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC)


def _mock_conn(rows):
    conn = MagicMock()
    cursor = Mock()
    cursor.fetchall.return_value = rows
    conn.execute.side_effect = [Mock(), Mock(), cursor]
    return conn


def test_freshness_classification_covers_never_seen_fresh_stale_and_future():
    assert classify_freshness(None, NOW) == (FreshnessStatus.NEVER_SEEN, None)
    assert classify_freshness(NOW - timedelta(seconds=30), NOW) == (
        FreshnessStatus.FRESH,
        30.0,
    )
    assert classify_freshness(NOW - timedelta(seconds=31), NOW) == (
        FreshnessStatus.STALE,
        31.0,
    )
    # Future timestamp must never be classified as fresh.
    status, age = classify_freshness(NOW + timedelta(seconds=5), NOW)
    assert status is FreshnessStatus.CLOCK_ANOMALY
    assert age == -5.0
    assert DEFAULT_FRESHNESS_SECONDS == 30.0


def test_freshness_rejects_naive_or_invalid_threshold():
    with pytest.raises(ValueError, match="timezone-aware"):
        classify_freshness(NOW, datetime(2026, 12, 14, 12, 0, 0))
    with pytest.raises(ValueError, match="positive"):
        classify_freshness(NOW, NOW, freshness_threshold_seconds=0)
    with pytest.raises(ValueError, match="positive"):
        classify_freshness(NOW, NOW, freshness_threshold_seconds=float("nan"))


def test_historical_query_enforces_read_only_joins_bounds_and_keyset_pagination():
    row1 = (
        EVENT_2,
        DEVICE,
        "TEMP-001",
        TENANT,
        SITE,
        BUILDING,
        FLOOR,
        ROOM,
        "environmental_sensor",
        NOW - timedelta(seconds=10),
        NOW - timedelta(seconds=5),
        2,
        {"temperature": 23.1, "humidity": 45.0, "air_quality": 500},
    )
    row2 = (
        EVENT_1,
        DEVICE,
        "TEMP-001",
        TENANT,
        SITE,
        BUILDING,
        FLOOR,
        ROOM,
        "environmental_sensor",
        NOW - timedelta(seconds=20),
        NOW - timedelta(seconds=19),
        1,
        {"temperature": 23.0, "humidity": 45.1, "air_quality": 495},
    )
    conn = _mock_conn([row1, row2])

    page = query_historical_readings(
        conn,
        tenant_id=TENANT,
        start_time=NOW - timedelta(hours=1),
        end_time=NOW,
        site_id=SITE,
        building_id=BUILDING,
        floor_id=FLOOR,
        room_id=ROOM,
        device_id=DEVICE,
        device_type="environmental_sensor",
        limit=1,
    )

    assert len(page.items) == 1
    assert page.items[0].event_id == EVENT_2
    assert page.items[0].units == {
        "temperature": "celsius",
        "humidity": "%RH",
        "air_quality": "unknown",
    }
    assert page.next_cursor is not None

    assert conn.execute.call_args_list[0].args == ("SET TRANSACTION READ ONLY",)
    assert "statement_timeout" in conn.execute.call_args_list[1].args[0]
    sql, params = conn.execute.call_args_list[2].args
    assert "JOIN public.devices AS d" in sql
    assert "JOIN public.rooms AS r" in sql
    assert "r.building_id = %s" in sql
    assert "r.floor_id = %s" in sql
    assert "d.tenant_id = %s" in sql
    assert "t.timestamp >= %s AND t.timestamp < %s" in sql
    assert "ORDER BY t.timestamp DESC, t.event_id DESC" in sql
    assert params[-1] == 2  # limit + 1

    # Reusing cursor with matching filters adds tuple keyset predicate.
    conn2 = _mock_conn([row2])
    page2 = query_historical_readings(
        conn2,
        tenant_id=TENANT,
        start_time=NOW - timedelta(hours=1),
        end_time=NOW,
        site_id=SITE,
        building_id=BUILDING,
        floor_id=FLOOR,
        room_id=ROOM,
        device_id=DEVICE,
        device_type="environmental_sensor",
        limit=1,
        cursor=page.next_cursor,
    )
    assert len(page2.items) == 1
    assert page2.next_cursor is None
    sql2, _ = conn2.execute.call_args_list[2].args
    assert "(t.timestamp, t.event_id) < (%s, %s)" in sql2

    # Cursor bound to filters must fail if replayed with a different tenant.
    with pytest.raises(ValueError, match="does not match current query filters"):
        query_historical_readings(
            _mock_conn([]),
            tenant_id=OTHER_TENANT,
            start_time=NOW - timedelta(hours=1),
            end_time=NOW,
            cursor=page.next_cursor,
        )


def test_historical_query_rejects_invalid_bounds_and_cursors():
    conn = MagicMock()
    with pytest.raises(ValueError, match="timezone-aware"):
        query_historical_readings(
            conn,
            tenant_id=TENANT,
            start_time=datetime(2026, 12, 14, 11, 0, 0),
            end_time=NOW,
        )
    with pytest.raises(ValueError, match="strictly before"):
        query_historical_readings(conn, tenant_id=TENANT, start_time=NOW, end_time=NOW)
    with pytest.raises(ValueError, match="90 days"):
        query_historical_readings(
            conn,
            tenant_id=TENANT,
            start_time=NOW - timedelta(days=91),
            end_time=NOW,
        )
    with pytest.raises(ValueError, match=f"between 1 and {MAX_LIMIT}"):
        query_historical_readings(
            conn,
            tenant_id=TENANT,
            start_time=NOW - timedelta(hours=1),
            end_time=NOW,
            limit=MAX_LIMIT + 1,
        )
    with pytest.raises(ValueError, match="Invalid pagination cursor"):
        query_historical_readings(
            conn,
            tenant_id=TENANT,
            start_time=NOW - timedelta(hours=1),
            end_time=NOW,
            cursor="not-valid-cursor",
        )
    conn.execute.assert_not_called()


def test_latest_readings_computes_freshness_and_preserves_units():
    rows = [
        (
            DEVICE,
            "ENERGY-001",
            TENANT,
            SITE,
            BUILDING,
            FLOOR,
            ROOM,
            "energy_meter",
            "active",
            "online",
            NOW - timedelta(seconds=12),
            NOW - timedelta(seconds=11),
            {"power": 2100.0, "voltage": 230.0, "current": 9.13, "energy": 1.25},
        ),
        (
            UUID("550e8400-e29b-41d4-a716-446655440002"),
            "TEMP-001",
            TENANT,
            SITE,
            BUILDING,
            FLOOR,
            ROOM,
            "environmental_sensor",
            "active",
            "online",
            NOW - timedelta(seconds=90),
            NOW - timedelta(seconds=89),
            {"temperature": 22.5, "humidity": 46.0, "air_quality": 480},
        ),
        (
            UUID("550e8400-e29b-41d4-a716-446655440003"),
            "HVAC-001",
            TENANT,
            SITE,
            BUILDING,
            FLOOR,
            ROOM,
            "hvac",
            "active",
            "offline",
            None,
            None,
            None,
        ),
        (
            UUID("550e8400-e29b-41d4-a716-446655440004"),
            "LIGHT-001",
            TENANT,
            SITE,
            BUILDING,
            FLOOR,
            ROOM,
            "smart_lighting",
            "active",
            "online",
            NOW + timedelta(seconds=15),
            NOW,
            {"brightness": 80, "light_status": True, "power": 9.6},
        ),
    ]
    conn = _mock_conn(rows)

    readings = query_latest_readings(
        conn,
        tenant_id=TENANT,
        building_id=BUILDING,
        reference_time=NOW,
        freshness_threshold_seconds=30.0,
    )

    assert [r.freshness_status for r in readings] == [
        FreshnessStatus.FRESH,
        FreshnessStatus.STALE,
        FreshnessStatus.NEVER_SEEN,
        FreshnessStatus.CLOCK_ANOMALY,
    ]
    assert readings[0].units == MEASUREMENT_UNITS["energy_meter"]
    assert readings[1].units["air_quality"] == "unknown"
    assert conn.execute.call_args_list[0].args == ("SET TRANSACTION READ ONLY",)
    sql, params = conn.execute.call_args_list[2].args
    assert "JOIN public.device_state AS ds" in sql
    assert "d.tenant_id = %s" in sql
    assert "r.building_id = %s" in sql
    assert params == (TENANT, BUILDING, 100)
