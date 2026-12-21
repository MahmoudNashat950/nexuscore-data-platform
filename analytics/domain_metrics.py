"""Read-only POC domain analytics: energy, climate, HVAC, occupancy, and coverage (ANA-003..010)."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import psycopg

from analytics.readings import DEFAULT_STATEMENT_TIMEOUT_MS, MAX_WINDOW


MAX_SCOPED_TELEMETRY_ROWS = 5000


def _require_window(start_time: datetime, end_time: datetime) -> tuple[datetime, datetime]:
    if start_time.tzinfo is None or start_time.utcoffset() is None:
        raise ValueError("start_time must be timezone-aware")
    if end_time.tzinfo is None or end_time.utcoffset() is None:
        raise ValueError("end_time must be timezone-aware")
    start = start_time.astimezone(UTC)
    end = end_time.astimezone(UTC)
    if start >= end:
        raise ValueError("start_time must be strictly before end_time")
    if end - start > MAX_WINDOW:
        raise ValueError("Query window cannot exceed 90 days")
    return start, end


def _require_timeout(statement_timeout_ms: int) -> int:
    if (
        isinstance(statement_timeout_ms, bool)
        or not isinstance(statement_timeout_ms, int)
        or statement_timeout_ms <= 0
    ):
        raise ValueError("statement_timeout_ms must be a positive integer")
    return statement_timeout_ms


def _is_num(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def compute_reset_safe_energy_kwh(
    samples: Sequence[tuple[datetime, float]],
) -> tuple[float, int]:
    """Sum non-negative cumulative kWh increments while counting counter resets."""
    if len(samples) < 2:
        return 0.0, 0
    ordered = sorted(samples, key=lambda item: item[0].astimezone(UTC))
    total = 0.0
    resets = 0
    prev = float(ordered[0][1])
    for _, raw in ordered[1:]:
        curr = float(raw)
        if curr < prev:
            resets += 1
            # Treat post-reset reading as energy accumulated since reset to 0.
            if curr >= 0:
                total += curr
        else:
            total += curr - prev
        prev = curr
    return round(total, 6), resets


def detect_downtime_gaps(
    timestamps: Sequence[datetime],
    *,
    expected_interval_seconds: float = 10.0,
    gap_multiplier: float = 3.0,
) -> list[dict[str, Any]]:
    """Return consecutive event gaps exceeding expected_interval_seconds * gap_multiplier."""
    if expected_interval_seconds <= 0 or not math.isfinite(expected_interval_seconds):
        raise ValueError("expected_interval_seconds must be finite and positive")
    if gap_multiplier <= 1.0 or not math.isfinite(gap_multiplier):
        raise ValueError("gap_multiplier must be finite and > 1.0")
    if len(timestamps) < 2:
        return []
    threshold = expected_interval_seconds * gap_multiplier
    ordered = sorted(ts.astimezone(UTC) for ts in timestamps)
    gaps: list[dict[str, Any]] = []
    for start, end in zip(ordered, ordered[1:], strict=False):
        duration = (end - start).total_seconds()
        if duration > threshold:
            gaps.append(
                {
                    "gap_start": start.isoformat(),
                    "gap_end": end.isoformat(),
                    "duration_seconds": round(duration, 2),
                }
            )
    return gaps


def _fetch_scoped_telemetry(
    conn: psycopg.Connection,
    *,
    tenant_id: UUID,
    start_time: datetime,
    end_time: datetime,
    device_types: Sequence[str],
    site_ids: tuple[UUID, ...] | None = None,
    building_id: UUID | None = None,
    room_id: UUID | None = None,
    max_rows: int = MAX_SCOPED_TELEMETRY_ROWS,
    statement_timeout_ms: int = DEFAULT_STATEMENT_TIMEOUT_MS,
) -> list[tuple]:
    start, end = _require_window(start_time, end_time)
    timeout_ms = _require_timeout(statement_timeout_ms)
    if (
        isinstance(max_rows, bool)
        or not isinstance(max_rows, int)
        or max_rows < 1
        or max_rows > MAX_SCOPED_TELEMETRY_ROWS
    ):
        raise ValueError(f"max_rows must be an integer between 1 and {MAX_SCOPED_TELEMETRY_ROWS}")
    clauses = [
        "d.tenant_id = %s",
        "t.timestamp >= %s",
        "t.timestamp < %s",
        "t.device_type = ANY(%s)",
    ]
    params: list[Any] = [tenant_id, start, end, list(device_types)]
    if site_ids is not None:
        clauses.append("d.site_id = ANY(%s)")
        params.append(list(site_ids))
    if building_id is not None:
        clauses.append("r.building_id = %s")
        params.append(building_id)
    if room_id is not None:
        clauses.append("d.room_id = %s")
        params.append(room_id)
    params.append(max_rows + 1)

    sql = f"""
        SELECT
            t.device_id,
            d.device_code,
            d.room_id,
            r.name,
            r.room_type,
            r.building_id,
            t.device_type,
            t.timestamp,
            t.measurements
        FROM public.telemetry AS t
        JOIN public.devices AS d ON d.device_id = t.device_id
        JOIN public.rooms AS r
          ON r.room_id = d.room_id
         AND r.tenant_id = d.tenant_id
         AND r.site_id = d.site_id
        WHERE {' AND '.join(clauses)}
        ORDER BY t.timestamp ASC, t.event_id ASC
        LIMIT %s
    """
    with conn.transaction():
        conn.execute("SET TRANSACTION READ ONLY")
        conn.execute(
            "SELECT set_config('statement_timeout', %s, true)",
            (f"{timeout_ms}ms",),
        )
        return conn.execute(sql, tuple(params)).fetchall()


def query_energy_analytics(
    conn: psycopg.Connection,
    *,
    tenant_id: UUID,
    start_time: datetime,
    end_time: datetime,
    site_ids: tuple[UUID, ...] | None = None,
    building_id: UUID | None = None,
    room_id: UUID | None = None,
    max_rows: int = MAX_SCOPED_TELEMETRY_ROWS,
    statement_timeout_ms: int = DEFAULT_STATEMENT_TIMEOUT_MS,
) -> dict[str, Any]:
    """Compute reset-safe energy deltas and power statistics (feeder vs end-use separated)."""
    raw_rows = _fetch_scoped_telemetry(
        conn,
        tenant_id=tenant_id,
        start_time=start_time,
        end_time=end_time,
        device_types=("energy_meter", "hvac", "smart_lighting"),
        site_ids=site_ids,
        building_id=building_id,
        room_id=room_id,
        max_rows=max_rows,
        statement_timeout_ms=statement_timeout_ms,
    )
    truncated = len(raw_rows) > max_rows
    rows = raw_rows[:max_rows]

    meter_energy: dict[UUID, list[tuple[datetime, float]]] = defaultdict(list)
    meter_power: dict[UUID, list[float]] = defaultdict(list)
    meter_meta: dict[UUID, dict[str, Any]] = {}
    end_use_power: dict[str, list[float]] = defaultdict(list)

    for dev_id, code, r_id, r_name, r_type, b_id, dtype, ts, meas in rows:
        m = meas or {}
        pwr = m.get("power")
        if dtype == "energy_meter":
            meter_meta[dev_id] = {
                "device_id": str(dev_id),
                "device_code": code,
                "room_id": str(r_id),
                "room_name": r_name,
                "room_type": r_type,
                "building_id": str(b_id),
            }
            if _is_num(pwr):
                meter_power[dev_id].append(float(pwr))
            eng = m.get("energy")
            if _is_num(eng):
                meter_energy[dev_id].append((ts, float(eng)))
        elif dtype in ("hvac", "smart_lighting") and _is_num(pwr):
            end_use_power[dtype].append(float(pwr))

    meters_out = []
    total_kwh = 0.0
    total_resets = 0
    for dev_id, meta in sorted(meter_meta.items(), key=lambda kv: kv[1]["device_code"]):
        kwh, resets = compute_reset_safe_energy_kwh(meter_energy[dev_id])
        pvals = meter_power[dev_id]
        total_kwh += kwh
        total_resets += resets
        meters_out.append(
            {
                **meta,
                "delta_energy_kwh": kwh,
                "counter_resets": resets,
                "avg_power_w": round(sum(pvals) / len(pvals), 2) if pvals else None,
                "peak_power_w": round(max(pvals), 2) if pvals else None,
                "samples": len(pvals),
            }
        )

    return {
        "window_start": start_time.astimezone(UTC).isoformat(),
        "window_end": end_time.astimezone(UTC).isoformat(),
        "truncated": truncated,
        "row_limit": max_rows,
        "total_feeder_energy_kwh": round(total_kwh, 6),
        "total_counter_resets": total_resets,
        "meters": meters_out,
        "end_use": {
            "hvac_avg_power_w": (
                round(sum(end_use_power["hvac"]) / len(end_use_power["hvac"]), 2)
                if end_use_power["hvac"]
                else None
            ),
            "hvac_peak_power_w": (
                round(max(end_use_power["hvac"]), 2) if end_use_power["hvac"] else None
            ),
            "lighting_avg_power_w": (
                round(sum(end_use_power["smart_lighting"]) / len(end_use_power["smart_lighting"]), 2)
                if end_use_power["smart_lighting"]
                else None
            ),
            "lighting_peak_power_w": (
                round(max(end_use_power["smart_lighting"]), 2)
                if end_use_power["smart_lighting"]
                else None
            ),
        },
        "attribution_note": (
            "POC assumes 1:1 device-to-room mapping; feeder energy_meter totals are "
            "reported separately from HVAC and lighting end-use loads to avoid double-counting. "
            "Multi-room operational attribution awaits DEC-SW-06."
        ),
    }


def query_environment_hvac_analytics(
    conn: psycopg.Connection,
    *,
    tenant_id: UUID,
    start_time: datetime,
    end_time: datetime,
    site_ids: tuple[UUID, ...] | None = None,
    building_id: UUID | None = None,
    room_id: UUID | None = None,
    server_temp_threshold_c: float = 22.0,
    max_rows: int = MAX_SCOPED_TELEMETRY_ROWS,
    statement_timeout_ms: int = DEFAULT_STATEMENT_TIMEOUT_MS,
) -> dict[str, Any]:
    """Compute climate statistics, unratified air quality, and HVAC cooling duty cycle."""
    raw_rows = _fetch_scoped_telemetry(
        conn,
        tenant_id=tenant_id,
        start_time=start_time,
        end_time=end_time,
        device_types=("environmental_sensor", "hvac"),
        site_ids=site_ids,
        building_id=building_id,
        room_id=room_id,
        max_rows=max_rows,
        statement_timeout_ms=statement_timeout_ms,
    )
    truncated = len(raw_rows) > max_rows
    rows = raw_rows[:max_rows]

    temps: list[float] = []
    hums: list[float] = []
    aqs: list[float] = []
    hvac_total = 0
    hvac_cooling = 0
    server_exceedances = 0
    by_room: dict[UUID, dict[str, Any]] = {}

    for _dev_id, _code, r_id, r_name, r_type, _b_id, dtype, _ts, meas in rows:
        m = meas or {}
        slot = by_room.setdefault(
            r_id,
            {
                "room_id": str(r_id),
                "room_name": r_name,
                "room_type": r_type,
                "temps": [],
                "hums": [],
                "aqs": [],
                "hvac_total": 0,
                "hvac_cooling": 0,
                "server_exceedances": 0,
            },
        )
        t_val = m.get("temperature")
        if _is_num(t_val):
            tf = float(t_val)
            temps.append(tf)
            slot["temps"].append(tf)
            if r_type == "server_room" and tf >= server_temp_threshold_c:
                server_exceedances += 1
                slot["server_exceedances"] += 1
        h_val = m.get("humidity")
        if _is_num(h_val):
            hf = float(h_val)
            hums.append(hf)
            slot["hums"].append(hf)
        aq_val = m.get("air_quality")
        if _is_num(aq_val):
            af = float(aq_val)
            aqs.append(af)
            slot["aqs"].append(af)
        if dtype == "hvac" and isinstance(m.get("mode"), str):
            hvac_total += 1
            slot["hvac_total"] += 1
            if m["mode"] == "cool":
                hvac_cooling += 1
                slot["hvac_cooling"] += 1

    rooms_out = []
    for slot in sorted(by_room.values(), key=lambda s: s["room_name"]):
        rooms_out.append(
            {
                "room_id": slot["room_id"],
                "room_name": slot["room_name"],
                "room_type": slot["room_type"],
                "avg_temp_c": round(sum(slot["temps"]) / len(slot["temps"]), 2) if slot["temps"] else None,
                "min_temp_c": round(min(slot["temps"]), 2) if slot["temps"] else None,
                "max_temp_c": round(max(slot["temps"]), 2) if slot["temps"] else None,
                "avg_humidity_pct": round(sum(slot["hums"]) / len(slot["hums"]), 2) if slot["hums"] else None,
                "avg_air_quality": round(sum(slot["aqs"]) / len(slot["aqs"]), 1) if slot["aqs"] else None,
                "hvac_cooling_duty_pct": (
                    round(100.0 * slot["hvac_cooling"] / slot["hvac_total"], 2)
                    if slot["hvac_total"] > 0
                    else None
                ),
                "server_temp_exceedances": slot["server_exceedances"],
            }
        )

    return {
        "window_start": start_time.astimezone(UTC).isoformat(),
        "window_end": end_time.astimezone(UTC).isoformat(),
        "truncated": truncated,
        "row_limit": max_rows,
        "avg_temp_c": round(sum(temps) / len(temps), 2) if temps else None,
        "min_temp_c": round(min(temps), 2) if temps else None,
        "max_temp_c": round(max(temps), 2) if temps else None,
        "avg_humidity_pct": round(sum(hums) / len(hums), 2) if hums else None,
        "avg_air_quality": round(sum(aqs) / len(aqs), 1) if aqs else None,
        "air_quality_unit": "unknown",
        "hvac_cooling_duty_pct": (
            round(100.0 * hvac_cooling / hvac_total, 2) if hvac_total > 0 else None
        ),
        "server_temp_threshold_c": server_temp_threshold_c,
        "server_temp_exceedances": server_exceedances,
        "rooms": rooms_out,
    }


def query_occupancy_and_coverage(
    conn: psycopg.Connection,
    *,
    tenant_id: UUID,
    start_time: datetime,
    end_time: datetime,
    bucket_minutes: int = 5,
    expected_interval_seconds: float = 10.0,
    site_ids: tuple[UUID, ...] | None = None,
    building_id: UUID | None = None,
    max_rows: int = MAX_SCOPED_TELEMETRY_ROWS,
    statement_timeout_ms: int = DEFAULT_STATEMENT_TIMEOUT_MS,
) -> dict[str, Any]:
    """Compute room-deduplicated occupancy rate, per-device coverage, and downtime gaps."""
    if isinstance(bucket_minutes, bool) or not isinstance(bucket_minutes, int) or bucket_minutes < 1:
        raise ValueError("bucket_minutes must be a positive integer")
    if expected_interval_seconds <= 0 or not math.isfinite(expected_interval_seconds):
        raise ValueError("expected_interval_seconds must be finite and positive")

    start, end = _require_window(start_time, end_time)
    window_seconds = (end - start).total_seconds()
    expected_per_device = max(1.0, window_seconds / expected_interval_seconds)

    raw_rows = _fetch_scoped_telemetry(
        conn,
        tenant_id=tenant_id,
        start_time=start,
        end_time=end,
        device_types=(
            "environmental_sensor",
            "energy_meter",
            "occupancy_sensor",
            "smart_lighting",
            "hvac",
        ),
        site_ids=site_ids,
        building_id=building_id,
        max_rows=max_rows,
        statement_timeout_ms=statement_timeout_ms,
    )
    truncated = len(raw_rows) > max_rows
    rows = raw_rows[:max_rows]

    bucket_sec = bucket_minutes * 60
    room_buckets: dict[tuple[UUID, int], bool] = {}
    dev_timestamps: dict[UUID, list[datetime]] = defaultdict(list)
    dev_codes: dict[UUID, str] = {}

    for dev_id, code, r_id, _r_name, _r_type, _b_id, dtype, ts, meas in rows:
        dev_codes[dev_id] = code
        dev_timestamps[dev_id].append(ts)
        if dtype == "occupancy_sensor" and isinstance((meas or {}).get("occupancy"), bool):
            bkey = (int(ts.astimezone(UTC).timestamp()) // bucket_sec) * bucket_sec
            key = (r_id, bkey)
            # OR across multiple occupancy sensors in the same room-bucket avoids overcounting.
            room_buckets[key] = room_buckets.get(key, False) or meas["occupancy"]

    occupied_room_buckets = sum(1 for v in room_buckets.values() if v)
    total_room_buckets = len(room_buckets)
    occupancy_rate_pct = (
        round(100.0 * occupied_room_buckets / total_room_buckets, 2)
        if total_room_buckets > 0
        else None
    )

    device_coverage = []
    total_gaps = 0
    for dev_id, ts_list in sorted(dev_timestamps.items(), key=lambda kv: dev_codes[kv[0]]):
        gaps = detect_downtime_gaps(
            ts_list, expected_interval_seconds=expected_interval_seconds
        )
        total_gaps += len(gaps)
        device_coverage.append(
            {
                "device_id": str(dev_id),
                "device_code": dev_codes[dev_id],
                "observed_events": len(ts_list),
                "expected_events": round(expected_per_device, 1),
                "coverage_ratio": round(min(1.0, len(ts_list) / expected_per_device), 4),
                "gap_count": len(gaps),
                "gaps": gaps,
            }
        )

    return {
        "window_start": start.isoformat(),
        "window_end": end.isoformat(),
        "truncated": truncated,
        "row_limit": max_rows,
        "bucket_minutes": bucket_minutes,
        "room_buckets_observed": total_room_buckets,
        "room_buckets_occupied": occupied_room_buckets,
        "deduplicated_occupancy_rate_pct": occupancy_rate_pct,
        "total_downtime_gaps": total_gaps,
        "devices": device_coverage,
    }
