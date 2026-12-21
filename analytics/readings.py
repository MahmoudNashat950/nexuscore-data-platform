"""Read-only historical and latest telemetry queries (ANA-001 / ANA-002)."""

import base64
import hashlib
import json
import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any
from uuid import UUID

import psycopg


DEFAULT_LIMIT = 100
MAX_LIMIT = 1000
MAX_WINDOW = timedelta(days=90)
DEFAULT_FRESHNESS_SECONDS = 30.0
DEFAULT_STATEMENT_TIMEOUT_MS = 5000

# Ratified POC simulator units (DEC-DE-06); air_quality remains simulator-specific/unknown.
MEASUREMENT_UNITS: dict[str, dict[str, str]] = {
    "environmental_sensor": {
        "temperature": "celsius",
        "humidity": "%RH",
        "air_quality": "unknown",
    },
    "energy_meter": {
        "power": "W",
        "voltage": "V",
        "current": "A",
        "energy": "kWh_cumulative",
    },
    "occupancy_sensor": {
        "occupancy": "boolean",
        "motion_detected": "boolean",
    },
    "smart_lighting": {
        "brightness": "%",
        "light_status": "boolean",
        "power": "W",
    },
    "hvac": {
        "temperature": "celsius",
        "mode": "enum",
        "fan_speed": "%",
        "power": "W",
    },
}


class FreshnessStatus(StrEnum):
    NEVER_SEEN = "never_seen"
    FRESH = "fresh"
    STALE = "stale"
    CLOCK_ANOMALY = "clock_anomaly"


@dataclass(frozen=True)
class HistoricalReading:
    event_id: UUID
    device_id: UUID
    device_code: str
    tenant_id: UUID
    site_id: UUID
    building_id: UUID
    floor_id: UUID
    room_id: UUID
    device_type: str
    timestamp: datetime
    ingested_at: datetime
    sequence_number: int
    measurements: dict[str, Any]
    units: dict[str, str]


@dataclass(frozen=True)
class HistoricalPage:
    items: list[HistoricalReading]
    next_cursor: str | None


@dataclass(frozen=True)
class LatestDeviceReading:
    device_id: UUID
    device_code: str
    tenant_id: UUID
    site_id: UUID
    building_id: UUID
    floor_id: UUID
    room_id: UUID
    device_type: str
    lifecycle_status: str
    connectivity_status: str
    last_event_timestamp: datetime | None
    last_newer_event_ingested_at: datetime | None
    latest_measurements: dict[str, Any] | None
    units: dict[str, str]
    freshness_status: FreshnessStatus
    age_seconds: float | None


def _require_aware_datetime(name: str, value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return value


def _require_limit(limit: int) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > MAX_LIMIT:
        raise ValueError(f"limit must be an integer between 1 and {MAX_LIMIT}")
    return limit


def _require_positive_timeout_ms(timeout_ms: int) -> int:
    if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int) or timeout_ms <= 0:
        raise ValueError("statement_timeout_ms must be a positive integer")
    return timeout_ms


def _filter_fingerprint(
    *,
    tenant_id: UUID,
    site_id: UUID | None,
    site_ids: tuple[UUID, ...] | None = None,
    building_id: UUID | None,
    floor_id: UUID | None,
    room_id: UUID | None,
    device_id: UUID | None,
    device_type: str | None,
    start_time: datetime,
    end_time: datetime,
    ascending: bool,
) -> str:
    payload = json.dumps(
        {
            "tenant_id": str(tenant_id),
            "site_id": str(site_id) if site_id else None,
            "site_ids": sorted(str(s) for s in site_ids) if site_ids is not None else None,
            "building_id": str(building_id) if building_id else None,
            "floor_id": str(floor_id) if floor_id else None,
            "room_id": str(room_id) if room_id else None,
            "device_id": str(device_id) if device_id else None,
            "device_type": device_type,
            "start_time": start_time.astimezone(UTC).isoformat(),
            "end_time": end_time.astimezone(UTC).isoformat(),
            "ascending": ascending,
        },
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def encode_cursor(timestamp: datetime, event_id: UUID, fingerprint: str) -> str:
    raw = json.dumps(
        {
            "ts": timestamp.astimezone(UTC).isoformat(),
            "id": str(event_id),
            "fp": fingerprint,
        },
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def decode_cursor(cursor: str, expected_fingerprint: str) -> tuple[datetime, UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii"))
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict) or set(data.keys()) != {"ts", "id", "fp"}:
            raise ValueError("Invalid pagination cursor")
        if data["fp"] != expected_fingerprint:
            raise ValueError("Cursor does not match current query filters")
        ts = _require_aware_datetime("cursor timestamp", datetime.fromisoformat(data["ts"]))
        eid = UUID(data["id"])
        return ts, eid
    except ValueError as exc:
        if str(exc) == "Cursor does not match current query filters":
            raise
        raise ValueError("Invalid pagination cursor") from exc
    except Exception as exc:
        raise ValueError("Invalid pagination cursor") from exc


def classify_freshness(
    last_event_timestamp: datetime | None,
    reference_time: datetime,
    freshness_threshold_seconds: float = DEFAULT_FRESHNESS_SECONDS,
) -> tuple[FreshnessStatus, float | None]:
    """Classify freshness against event-time reference; future timestamps are anomalies."""
    ref = _require_aware_datetime("reference_time", reference_time)
    if (
        isinstance(freshness_threshold_seconds, bool)
        or not isinstance(freshness_threshold_seconds, (int, float))
        or not math.isfinite(freshness_threshold_seconds)
        or freshness_threshold_seconds <= 0
    ):
        raise ValueError("freshness_threshold_seconds must be finite and positive")

    if last_event_timestamp is None:
        return FreshnessStatus.NEVER_SEEN, None

    ts = _require_aware_datetime("last_event_timestamp", last_event_timestamp)
    age = (ref - ts).total_seconds()
    if age < 0:
        return FreshnessStatus.CLOCK_ANOMALY, age
    if age <= freshness_threshold_seconds:
        return FreshnessStatus.FRESH, age
    return FreshnessStatus.STALE, age


def query_historical_readings(
    conn: psycopg.Connection,
    *,
    tenant_id: UUID,
    start_time: datetime,
    end_time: datetime,
    site_id: UUID | None = None,
    site_ids: tuple[UUID, ...] | None = None,
    building_id: UUID | None = None,
    floor_id: UUID | None = None,
    room_id: UUID | None = None,
    device_id: UUID | None = None,
    device_type: str | None = None,
    limit: int = DEFAULT_LIMIT,
    cursor: str | None = None,
    ascending: bool = False,
    statement_timeout_ms: int = DEFAULT_STATEMENT_TIMEOUT_MS,
) -> HistoricalPage:
    """Query bounded, tenant-scoped historical telemetry in a read-only transaction."""
    start = _require_aware_datetime("start_time", start_time)
    end = _require_aware_datetime("end_time", end_time)
    if start >= end:
        raise ValueError("start_time must be strictly before end_time")
    if end - start > MAX_WINDOW:
        raise ValueError("Query window cannot exceed 90 days")
    page_limit = _require_limit(limit)
    timeout_ms = _require_positive_timeout_ms(statement_timeout_ms)

    fingerprint = _filter_fingerprint(
        tenant_id=tenant_id,
        site_id=site_id,
        site_ids=site_ids,
        building_id=building_id,
        floor_id=floor_id,
        room_id=room_id,
        device_id=device_id,
        device_type=device_type,
        start_time=start,
        end_time=end,
        ascending=ascending,
    )
    cursor_pair = decode_cursor(cursor, fingerprint) if cursor is not None else None

    clauses = [
        "d.tenant_id = %s",
        "t.timestamp >= %s",
        "t.timestamp < %s",
    ]
    params: list[Any] = [tenant_id, start, end]

    if site_id is not None:
        clauses.append("d.site_id = %s")
        params.append(site_id)
    if site_ids is not None:
        clauses.append("d.site_id = ANY(%s)")
        params.append(list(site_ids))
    if building_id is not None:
        clauses.append("r.building_id = %s")
        params.append(building_id)
    if floor_id is not None:
        clauses.append("r.floor_id = %s")
        params.append(floor_id)
    if room_id is not None:
        clauses.append("d.room_id = %s")
        params.append(room_id)
    if device_id is not None:
        clauses.append("t.device_id = %s")
        params.append(device_id)
    if device_type is not None:
        clauses.append("t.device_type = %s")
        params.append(device_type)

    if cursor_pair is not None:
        op = ">" if ascending else "<"
        clauses.append(f"(t.timestamp, t.event_id) {op} (%s, %s)")
        params.extend(cursor_pair)

    direction = "ASC" if ascending else "DESC"
    sql = f"""
        SELECT
            t.event_id,
            t.device_id,
            d.device_code,
            d.tenant_id,
            d.site_id,
            r.building_id,
            r.floor_id,
            d.room_id,
            t.device_type,
            t.timestamp,
            t.ingested_at,
            t.sequence_number,
            t.measurements
        FROM public.telemetry AS t
        JOIN public.devices AS d
            ON d.device_id = t.device_id
        JOIN public.rooms AS r
            ON r.room_id = d.room_id
           AND r.tenant_id = d.tenant_id
           AND r.site_id = d.site_id
        WHERE {' AND '.join(clauses)}
        ORDER BY t.timestamp {direction}, t.event_id {direction}
        LIMIT %s
    """
    params.append(page_limit + 1)

    with conn.transaction():
        conn.execute("SET TRANSACTION READ ONLY")
        conn.execute(
            "SELECT set_config('statement_timeout', %s, true)",
            (f"{timeout_ms}ms",),
        )
        rows = conn.execute(sql, tuple(params)).fetchall()

    has_more = len(rows) > page_limit
    page_rows = rows[:page_limit]
    items = [
        HistoricalReading(
            event_id=row[0],
            device_id=row[1],
            device_code=row[2],
            tenant_id=row[3],
            site_id=row[4],
            building_id=row[5],
            floor_id=row[6],
            room_id=row[7],
            device_type=row[8],
            timestamp=row[9],
            ingested_at=row[10],
            sequence_number=row[11],
            measurements=row[12],
            units=dict(MEASUREMENT_UNITS.get(row[8], {})),
        )
        for row in page_rows
    ]
    next_cursor = (
        encode_cursor(items[-1].timestamp, items[-1].event_id, fingerprint)
        if has_more and items
        else None
    )
    return HistoricalPage(items=items, next_cursor=next_cursor)


def query_latest_readings(
    conn: psycopg.Connection,
    *,
    tenant_id: UUID,
    site_id: UUID | None = None,
    site_ids: tuple[UUID, ...] | None = None,
    building_id: UUID | None = None,
    floor_id: UUID | None = None,
    room_id: UUID | None = None,
    device_id: UUID | None = None,
    device_type: str | None = None,
    lifecycle_status: str | None = None,
    limit: int = DEFAULT_LIMIT,
    reference_time: datetime | None = None,
    freshness_threshold_seconds: float = DEFAULT_FRESHNESS_SECONDS,
    statement_timeout_ms: int = DEFAULT_STATEMENT_TIMEOUT_MS,
) -> list[LatestDeviceReading]:
    """Query latest per-device state and computed event-time freshness (read-only)."""
    page_limit = _require_limit(limit)
    timeout_ms = _require_positive_timeout_ms(statement_timeout_ms)
    ref_time = (
        _require_aware_datetime("reference_time", reference_time)
        if reference_time is not None
        else datetime.now(UTC)
    )
    # Validate threshold upfront before opening a transaction.
    classify_freshness(None, ref_time, freshness_threshold_seconds)

    clauses = ["d.tenant_id = %s"]
    params: list[Any] = [tenant_id]

    if site_id is not None:
        clauses.append("d.site_id = %s")
        params.append(site_id)
    if site_ids is not None:
        clauses.append("d.site_id = ANY(%s)")
        params.append(list(site_ids))
    if building_id is not None:
        clauses.append("r.building_id = %s")
        params.append(building_id)
    if floor_id is not None:
        clauses.append("r.floor_id = %s")
        params.append(floor_id)
    if room_id is not None:
        clauses.append("d.room_id = %s")
        params.append(room_id)
    if device_id is not None:
        clauses.append("d.device_id = %s")
        params.append(device_id)
    if device_type is not None:
        clauses.append("d.device_type = %s")
        params.append(device_type)
    if lifecycle_status is not None:
        clauses.append("d.lifecycle_status = %s")
        params.append(lifecycle_status)

    sql = f"""
        SELECT
            d.device_id,
            d.device_code,
            d.tenant_id,
            d.site_id,
            r.building_id,
            r.floor_id,
            d.room_id,
            d.device_type,
            d.lifecycle_status,
            ds.connectivity_status,
            ds.last_event_timestamp,
            ds.last_seen_at,
            ds.latest_measurements
        FROM public.devices AS d
        JOIN public.rooms AS r
            ON r.room_id = d.room_id
           AND r.tenant_id = d.tenant_id
           AND r.site_id = d.site_id
        JOIN public.device_state AS ds
            ON ds.device_id = d.device_id
        WHERE {' AND '.join(clauses)}
        ORDER BY d.device_code ASC, d.device_id ASC
        LIMIT %s
    """
    params.append(page_limit)

    with conn.transaction():
        conn.execute("SET TRANSACTION READ ONLY")
        conn.execute(
            "SELECT set_config('statement_timeout', %s, true)",
            (f"{timeout_ms}ms",),
        )
        rows = conn.execute(sql, tuple(params)).fetchall()

    results: list[LatestDeviceReading] = []
    for row in rows:
        freshness, age = classify_freshness(
            row[10], ref_time, freshness_threshold_seconds
        )
        results.append(
            LatestDeviceReading(
                device_id=row[0],
                device_code=row[1],
                tenant_id=row[2],
                site_id=row[3],
                building_id=row[4],
                floor_id=row[5],
                room_id=row[6],
                device_type=row[7],
                lifecycle_status=row[8],
                connectivity_status=row[9],
                last_event_timestamp=row[10],
                last_newer_event_ingested_at=row[11],
                latest_measurements=row[12],
                units=dict(MEASUREMENT_UNITS.get(row[7], {})),
                freshness_status=freshness,
                age_seconds=age,
            )
        )
    return results
