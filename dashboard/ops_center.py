"""Engineering Operations Center read-only queries (Phase 1: Troubleshooting, Commissioning, Export).

All queries execute inside ``SET TRANSACTION READ ONLY`` with explicit
``statement_timeout``, mandatory ``tenant_id`` scoping, and bounded row limits.
Missing telemetry is surfaced explicitly as UNKNOWN (never healthy), and zero
hardware fault or predictive failure claims are fabricated.
"""

from __future__ import annotations

import csv
import io
import json
import math
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import psycopg

from analytics.domain_metrics import detect_downtime_gaps
from analytics.readings import (
    DEFAULT_FRESHNESS_SECONDS,
    DEFAULT_STATEMENT_TIMEOUT_MS,
    MAX_LIMIT,
    MAX_WINDOW,
    MEASUREMENT_UNITS,
    FreshnessStatus,
    classify_freshness,
    query_historical_readings,
    query_latest_readings,
)
from dashboard import queries


MAX_DEVICE_DETAIL_HOURS = 24
MAX_DEVICE_HISTORY_ROWS = 2000
MAX_TREND_POINTS = 96
MAX_RECENT_READINGS = 15
MAX_DEVICE_QUARANTINE_ROWS = 15
MAX_EXPORT_ROWS = 5000
MAX_EXPORT_WINDOW_DAYS = 90

PRIMARY_METRIC_BY_TYPE: dict[str, tuple[str, str]] = {
    "energy_meter": ("power", "W"),
    "hvac": ("power", "W"),
    "smart_lighting": ("power", "W"),
    "environmental_sensor": ("temperature", "°C"),
    "occupancy_sensor": ("occupancy", "bool"),
}

HARDWARE_FAULT_UNKNOWN_NOTE = (
    "Physical hardware fault or imminent failure state is UNKNOWN — POC telemetry contains no "
    "hardware breakdown or maintenance work-order ground truth (predictive failure is not claimed)."
)


def _is_finite_number(val: object) -> bool:
    return (
        isinstance(val, (int, float))
        and not isinstance(val, bool)
        and math.isfinite(float(val))
    )


def _downsample_points(points: list[dict[str, Any]], max_points: int) -> list[dict[str, Any]]:
    if len(points) <= max_points:
        return points
    step = (len(points) - 1) / (max_points - 1)
    selected = [points[round(i * step)] for i in range(max_points)]
    return selected


def fetch_device_troubleshooting(
    conn: psycopg.Connection,
    *,
    tenant_id: UUID,
    device_id: UUID,
    site_ids: tuple[UUID, ...] | None = None,
    hours: int = 24,
    reference_time: datetime | None = None,
    freshness_threshold_seconds: float = DEFAULT_FRESHNESS_SECONDS,
    statement_timeout_ms: int = DEFAULT_STATEMENT_TIMEOUT_MS,
) -> dict[str, Any]:
    """Return bounded, tenant-scoped troubleshooting evidence for one provisioned device."""
    window_hours = queries._require_positive_int("hours", hours, MAX_DEVICE_DETAIL_HOURS)
    if (
        not isinstance(freshness_threshold_seconds, (int, float))
        or isinstance(freshness_threshold_seconds, bool)
        or not math.isfinite(float(freshness_threshold_seconds))
        or float(freshness_threshold_seconds) <= 0
    ):
        raise ValueError("freshness_threshold_seconds must be finite and positive")

    if reference_time is not None and (
        reference_time.tzinfo is None or reference_time.utcoffset() is None
    ):
        raise ValueError("reference_time must be timezone-aware")
    ref_time = (
        reference_time.astimezone(UTC)
        if reference_time is not None
        else datetime.now(UTC)
    )
    start_time = ref_time - timedelta(hours=window_hours)

    with queries._read_only_tx(conn, statement_timeout_ms):
        site_clause = " AND d.site_id = ANY(%s)" if site_ids is not None else ""
        dev_row = conn.execute(
            f"""
            SELECT
                d.device_id,
                d.device_code,
                d.tenant_id,
                d.site_id,
                r.building_id,
                b.name AS building_name,
                r.floor_id,
                f.name AS floor_name,
                f.floor_number,
                d.room_id,
                r.name AS room_name,
                r.room_type,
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
            JOIN public.buildings AS b
              ON b.building_id = r.building_id
             AND b.tenant_id = d.tenant_id
             AND b.site_id = d.site_id
            JOIN public.floors AS f
              ON f.floor_id = r.floor_id
             AND f.tenant_id = d.tenant_id
             AND f.building_id = r.building_id
            LEFT JOIN public.device_state AS ds
              ON ds.device_id = d.device_id
            WHERE d.tenant_id = %s
              AND d.device_id = %s{site_clause}
            """,
            (tenant_id, device_id, list(site_ids)) if site_ids is not None else (tenant_id, device_id),
        ).fetchone()

        if dev_row is None:
            raise LookupError(f"Device '{device_id}' not found in tenant scope")

        history_rows = conn.execute(
            """
            SELECT event_id, timestamp, ingested_at, sequence_number, measurements
            FROM public.telemetry
            WHERE device_id = %s
              AND timestamp >= %s
              AND timestamp < %s
            ORDER BY timestamp DESC, event_id DESC
            LIMIT %s
            """,
            (device_id, start_time, ref_time, MAX_DEVICE_HISTORY_ROWS + 1),
        ).fetchall()

        # Safe tenant attribution: strictly filter to this exact tenant-verified device_id.
        # Unattributed (device_id IS NULL) quarantine rows are never returned here.
        quarantine_rows = conn.execute(
            """
            SELECT quarantine_id, event_id, rejection_reason, ingested_at
            FROM public.telemetry_quarantine
            WHERE device_id = %s
              AND ingested_at >= %s
              AND ingested_at < %s
            ORDER BY ingested_at DESC, quarantine_id DESC
            LIMIT %s
            """,
            (device_id, start_time, ref_time, MAX_DEVICE_QUARANTINE_ROWS),
        ).fetchall()

    (
        dev_uuid,
        device_code,
        t_uuid,
        s_uuid,
        b_uuid,
        building_name,
        fl_uuid,
        floor_name,
        floor_number,
        r_uuid,
        room_name,
        room_type,
        device_type,
        lifecycle_status,
        connectivity_status,
        last_event_ts,
        last_seen_at,
        latest_meas,
    ) = dev_row

    freshness, age_seconds = classify_freshness(
        last_event_ts,
        reference_time=ref_time,
        freshness_threshold_seconds=float(freshness_threshold_seconds),
    )

    units = dict(MEASUREMENT_UNITS.get(device_type, {}))
    if "air_quality" in units:
        units["air_quality"] = queries.AIR_QUALITY_UNIT_LABEL

    truncated = len(history_rows) > MAX_DEVICE_HISTORY_ROWS
    bounded_desc = history_rows[:MAX_DEVICE_HISTORY_ROWS]
    recent_readings = [
        {
            "event_id": str(ev_id),
            "timestamp": ts.astimezone(UTC).isoformat(),
            "ingested_at": ing.astimezone(UTC).isoformat(),
            "sequence_number": seq,
            "measurements": meas or {},
        }
        for ev_id, ts, ing, seq, meas in bounded_desc[:MAX_RECENT_READINGS]
    ]

    ordered_asc = list(reversed(bounded_desc))
    primary_metric, primary_unit = PRIMARY_METRIC_BY_TYPE.get(device_type, ("power", ""))
    raw_points: list[dict[str, Any]] = []
    timestamps_asc: list[datetime] = []
    numeric_series: list[float] = []

    for _ev_id, ts, _ing, _seq, meas in ordered_asc:
        utc_ts = ts.astimezone(UTC)
        timestamps_asc.append(utc_ts)
        m = meas or {}
        raw_val = m.get(primary_metric)
        if primary_metric == "occupancy" and isinstance(raw_val, bool):
            val: float | None = 1.0 if raw_val else 0.0
        elif _is_finite_number(raw_val):
            val = round(float(raw_val), 3)
            numeric_series.append(val)
        else:
            val = None
        raw_points.append(
            {
                "timestamp": utc_ts.isoformat(),
                "value": val,
            }
        )

    trend_points = _downsample_points(raw_points, MAX_TREND_POINTS)
    gaps = detect_downtime_gaps(timestamps_asc, expected_interval_seconds=10.0)
    expected_events = round(max(1.0, (window_hours * 3600.0) / 10.0), 1)
    coverage_ratio = (
        round(min(1.0, len(timestamps_asc) / expected_events), 4)
        if timestamps_asc
        else 0.0
    )

    quarantine_items = [
        {
            "quarantine_id": str(qid),
            "event_id": str(ev_id) if ev_id is not None else None,
            "rejection_reason": reason,
            "quarantined_at": q_at.astimezone(UTC).isoformat(),
        }
        for qid, ev_id, reason, q_at in quarantine_rows
    ]

    # ---- Separate Observed Facts, Rule-Based Anomalies, Unknown Conditions & Steps ----
    observed_facts: list[str] = [
        f"Provisioned as {device_type} (lifecycle: {lifecycle_status}) in {building_name} · {floor_name} · {room_name} ({room_type}).",
        f"Event-time freshness classification: {freshness.value} against {int(freshness_threshold_seconds)}s SLA.",
        f"Observed {len(timestamps_asc)} telemetry event(s) in the last {window_hours}h window (coverage ratio {(coverage_ratio * 100):.1f}%).",
    ]
    if last_event_ts is not None:
        observed_facts.append(
            f"Last persisted event timestamp: {last_event_ts.astimezone(UTC).isoformat()} (age {round(age_seconds or 0.0, 1)}s)."
        )
    else:
        observed_facts.append("No telemetry event has ever been persisted for this device (last_event_timestamp is NULL).")

    if quarantine_items:
        observed_facts.append(
            f"{len(quarantine_items)} device-attributed payload(s) were quarantined in the last {window_hours}h."
        )

    rule_based_anomalies: list[dict[str, str]] = []
    unknown_conditions: list[str] = [HARDWARE_FAULT_UNKNOWN_NOTE]
    recommended_steps: list[dict[str, str]] = []

    if freshness is FreshnessStatus.NEVER_SEEN:
        unknown_conditions.append(
            "Current physical telemetry and device health are UNKNOWN — no reading has ever arrived (never_seen is NOT healthy)."
        )
        rule_based_anomalies.append(
            {
                "code": "never_seen_device",
                "severity": "high",
                "summary": "Provisioned device has never reported telemetry.",
                "basis": "Deterministic freshness rule (DEC-DE-05) — non-AI",
            }
        )
        recommended_steps.append(
            {
                "priority": "high",
                "step": "Verify physical power, commissioning state, and MQTT/gateway device_id registration.",
                "evidence": f"Device {device_code} is provisioned active in {room_name} with 0 persisted readings.",
            }
        )
    elif freshness is FreshnessStatus.STALE:
        unknown_conditions.append(
            f"Current physical state since {last_event_ts.astimezone(UTC).isoformat()} is UNKNOWN — telemetry exceeded the {int(freshness_threshold_seconds)}s SLA."
        )
        rule_based_anomalies.append(
            {
                "code": "stale_telemetry",
                "severity": "high",
                "summary": f"Telemetry is stale ({round(age_seconds or 0.0, 1)}s since last event vs {int(freshness_threshold_seconds)}s SLA).",
                "basis": "Deterministic freshness rule (DEC-DE-05) — non-AI",
            }
        )
        recommended_steps.append(
            {
                "priority": "high",
                "step": "Check local power, upstream gateway connectivity, and room-level sibling devices to isolate single-device vs zone drop.",
                "evidence": f"Last event was {round(age_seconds or 0.0, 1)}s ago; {len(gaps)} downtime gap(s) in the last {window_hours}h.",
            }
        )
    elif freshness is FreshnessStatus.CLOCK_ANOMALY:
        unknown_conditions.append(
            "True physical event timestamp is UNKNOWN — device event timestamp is ahead of server UTC time."
        )
        rule_based_anomalies.append(
            {
                "code": "clock_skew_future_timestamp",
                "severity": "high",
                "summary": f"Device timestamp is in the future (age {round(age_seconds or 0.0, 1)}s).",
                "basis": "Deterministic clock-skew guard (DEC-DE-05) — non-AI",
            }
        )
        recommended_steps.append(
            {
                "priority": "high",
                "step": "Synchronize NTP/RTC clock on the device or edge gateway and verify timezone encoding (UTC).",
                "evidence": f"Latest event timestamp {last_event_ts.astimezone(UTC).isoformat()} exceeds server reference time.",
            }
        )

    if not latest_meas:
        unknown_conditions.append(
            "Latest measurement payload is empty/NULL — sensor readings cannot be confirmed."
        )

    if device_type == "environmental_sensor":
        unknown_conditions.append(
            "air_quality measurement unit is unknown (unratified) — do not interpret as calibrated CO2 ppm."
        )
        temp_val = (latest_meas or {}).get("temperature")
        if room_type == "server_room" and _is_finite_number(temp_val) and float(temp_val) >= 22.0:
            rule_based_anomalies.append(
                {
                    "code": "server_room_thermal_exceedance",
                    "severity": "critical",
                    "summary": f"Server room temperature is {round(float(temp_val), 1)}°C (threshold 22.0°C).",
                    "basis": "Deterministic thermal threshold rule — non-AI",
                }
            )
            recommended_steps.append(
                {
                    "priority": "critical",
                    "step": "Inspect server-room cooling setpoint, airflow dampers, and CRAC/HVAC operation immediately.",
                    "evidence": f"{device_code} in {room_name} measured {round(float(temp_val), 1)}°C.",
                }
            )

    if len(gaps) > 0:
        rule_based_anomalies.append(
            {
                "code": "downtime_gaps_detected",
                "severity": "medium",
                "summary": f"Detected {len(gaps)} telemetry gap(s) exceeding 30s (3× expected 10s cadence).",
                "basis": "Deterministic gap detector (ANA-010) — non-AI",
            }
        )
        if freshness is FreshnessStatus.FRESH:
            recommended_steps.append(
                {
                    "priority": "medium",
                    "step": "Review intermittent network or MQTT reconnect drops during the recorded gap windows.",
                    "evidence": f"{len(gaps)} gap(s) recorded across {len(timestamps_asc)} events in {window_hours}h.",
                }
            )

    if len(numeric_series) >= 6:
        tail6 = numeric_series[-6:]
        if max(tail6) - min(tail6) < 1e-6 and abs(tail6[0]) > 1e-6:
            rule_based_anomalies.append(
                {
                    "code": "flatline_suspect",
                    "severity": "medium",
                    "summary": f"Last 6 consecutive {primary_metric} readings are identical ({tail6[0]} {primary_unit}).",
                    "basis": "Deterministic flatline rule — non-AI (verify whether sensor is stuck or load is genuinely constant)",
                }
            )
            recommended_steps.append(
                {
                    "priority": "medium",
                    "step": "Verify sensor sampling/polling loop to confirm reading is not frozen at a cached value.",
                    "evidence": f"6 consecutive {primary_metric} observations equal {tail6[0]} {primary_unit}.",
                }
            )

    if quarantine_items:
        top_reason = quarantine_items[0]["rejection_reason"]
        rule_based_anomalies.append(
            {
                "code": "device_quarantine_rejections",
                "severity": "medium",
                "summary": f"{len(quarantine_items)} payload(s) from this device were quarantined (latest: {top_reason}).",
                "basis": "Durable quarantine audit — non-AI",
            }
        )
        recommended_steps.append(
            {
                "priority": "medium",
                "step": "Inspect upstream publisher payload formatting and schema compliance for this device.",
                "evidence": f"Latest quarantined rejection_reason='{top_reason}' at {quarantine_items[0]['quarantined_at']}.",
            }
        )

    if not recommended_steps:
        recommended_steps.append(
            {
                "priority": "info",
                "step": "Device is reporting within freshness SLA with no rule-based anomalies; continue routine monitoring.",
                "evidence": f"Freshness={freshness.value}, 0 downtime gaps, 0 device-attributed quarantine rejections.",
            }
        )

    return {
        "generated_at": ref_time.isoformat(),
        "window_hours": window_hours,
        "freshness_threshold_seconds": float(freshness_threshold_seconds),
        "device": {
            "device_id": str(dev_uuid),
            "device_code": device_code,
            "tenant_id": str(t_uuid),
            "site_id": str(s_uuid),
            "building_id": str(b_uuid),
            "building_name": building_name,
            "floor_id": str(fl_uuid),
            "floor_name": floor_name,
            "floor_number": floor_number,
            "room_id": str(r_uuid),
            "room_name": room_name,
            "room_type": room_type,
            "device_type": device_type,
            "lifecycle_status": lifecycle_status,
            "connectivity_status": connectivity_status or "unknown",
            "freshness_status": freshness.value,
            "age_seconds": queries._round_opt(age_seconds, 1),
            "last_event_timestamp": queries._iso_opt(last_event_ts),
            "last_newer_event_ingested_at": queries._iso_opt(last_seen_at),
            "latest_measurements": latest_meas,
            "units": units,
        },
        "observed_facts": observed_facts,
        "rule_based_anomalies": rule_based_anomalies,
        "unknown_conditions": unknown_conditions,
        "recommended_steps": recommended_steps,
        "history_trend": {
            "primary_metric": primary_metric,
            "primary_unit": primary_unit,
            "total_points_in_window": len(timestamps_asc),
            "truncated": truncated,
            "points": trend_points,
        },
        "downtime_gaps": {
            "observed_events": len(timestamps_asc),
            "expected_events": expected_events,
            "coverage_ratio": coverage_ratio,
            "gap_count": len(gaps),
            "gaps": gaps[-20:],
        },
        "recent_readings": recent_readings,
        "quarantine_evidence": {
            "total_in_window": len(quarantine_items),
            "unattributed_quarantine_excluded": True,
            "note": (
                "Shows only quarantine rows explicitly attributed to this tenant-verified device_id. "
                "Unattributed payloads (device_id IS NULL) are excluded to preserve tenant isolation."
            ),
            "items": quarantine_items,
        },
        "provenance": queries.DEMO_PROVENANCE,
    }


def fetch_commissioning_readiness(
    conn: psycopg.Connection,
    *,
    tenant_id: UUID,
    site_ids: tuple[UUID, ...] | None = None,
    building_id: UUID | None = None,
    reference_time: datetime | None = None,
    freshness_threshold_seconds: float = DEFAULT_FRESHNESS_SECONDS,
    statement_timeout_ms: int = DEFAULT_STATEMENT_TIMEOUT_MS,
) -> dict[str, Any]:
    """Compare provisioned vs reporting devices by building, floor, and room (read-only).

    Uses only devices actually provisioned in ``public.devices`` — never invents
    external project BOMs or customer inventories.
    """
    if reference_time is not None and (
        reference_time.tzinfo is None or reference_time.utcoffset() is None
    ):
        raise ValueError("reference_time must be timezone-aware")
    ref_time = (
        reference_time.astimezone(UTC)
        if reference_time is not None
        else datetime.now(UTC)
    )

    hierarchy = queries.fetch_hierarchy(
        conn, tenant_id=tenant_id, site_ids=site_ids, statement_timeout_ms=statement_timeout_ms
    )
    latest = query_latest_readings(
        conn,
        tenant_id=tenant_id,
        site_ids=site_ids,
        building_id=building_id,
        limit=1000,
        reference_time=ref_time,
        freshness_threshold_seconds=freshness_threshold_seconds,
        statement_timeout_ms=statement_timeout_ms,
    )

    rooms_meta = hierarchy["rooms"]
    floors_meta = hierarchy["floors"]
    buildings_meta = hierarchy["buildings"]

    def _empty_bucket() -> dict[str, Any]:
        return {
            "provisioned": 0,
            "fresh": 0,
            "stale": 0,
            "never_seen": 0,
            "clock_anomaly": 0,
        }

    def _finalize(slot: dict[str, Any]) -> dict[str, Any]:
        prov = slot["provisioned"]
        ever = prov - slot["never_seen"]
        live_pct = round(100.0 * slot["fresh"] / prov, 1) if prov > 0 else 0.0
        seen_pct = round(100.0 * ever / prov, 1) if prov > 0 else 0.0
        status = (
            "complete"
            if prov > 0 and slot["fresh"] == prov
            else ("attention" if slot["never_seen"] > 0 or slot["clock_anomaly"] > 0 else "partial")
        )
        return {
            **slot,
            "ever_reported": ever,
            "live_reporting_pct": live_pct,
            "commissioning_seen_pct": seen_pct,
            "status": status,
        }

    overall = _empty_bucket()
    by_building: dict[UUID, dict[str, Any]] = {}
    by_floor: dict[UUID, dict[str, Any]] = {}
    by_room: dict[UUID, dict[str, Any]] = {}

    for r in latest:
        status_key = r.freshness_status.value
        overall["provisioned"] += 1
        overall[status_key] += 1

        b_slot = by_building.setdefault(
            r.building_id,
            {
                "building_id": str(r.building_id),
                "building_name": buildings_meta.get(r.building_id, {}).get(
                    "building_name", str(r.building_id)
                ),
                **_empty_bucket(),
            },
        )
        b_slot["provisioned"] += 1
        b_slot[status_key] += 1

        fl_info = floors_meta.get(r.floor_id, {})
        f_slot = by_floor.setdefault(
            r.floor_id,
            {
                "floor_id": str(r.floor_id),
                "building_id": str(r.building_id),
                "building_name": b_slot["building_name"],
                "floor_name": fl_info.get("floor_name", str(r.floor_id)),
                "floor_number": fl_info.get("floor_number", 0),
                **_empty_bucket(),
            },
        )
        f_slot["provisioned"] += 1
        f_slot[status_key] += 1

        rm_info = rooms_meta.get(r.room_id, {})
        rm_slot = by_room.setdefault(
            r.room_id,
            {
                "room_id": str(r.room_id),
                "building_id": str(r.building_id),
                "building_name": b_slot["building_name"],
                "floor_id": str(r.floor_id),
                "floor_name": f_slot["floor_name"],
                "floor_number": f_slot["floor_number"],
                "room_name": rm_info.get("room_name", str(r.room_id)),
                "room_type": rm_info.get("room_type", "unknown"),
                "attention_devices": [],
                **_empty_bucket(),
            },
        )
        rm_slot["provisioned"] += 1
        rm_slot[status_key] += 1
        if r.freshness_status is not FreshnessStatus.FRESH:
            rm_slot["attention_devices"].append(
                {
                    "device_id": str(r.device_id),
                    "device_code": r.device_code,
                    "device_type": r.device_type,
                    "freshness_status": status_key,
                }
            )

    buildings_out = [
        _finalize(slot)
        for slot in sorted(by_building.values(), key=lambda x: x["building_name"])
    ]
    floors_out = [
        _finalize(slot)
        for slot in sorted(
            by_floor.values(), key=lambda x: (x["building_name"], x["floor_number"])
        )
    ]
    rooms_out = [
        _finalize(slot)
        for slot in sorted(
            by_room.values(),
            key=lambda x: (x["building_name"], x["floor_number"], x["room_name"]),
        )
    ]

    ready_rooms = sum(1 for rm in rooms_out if rm["status"] == "complete")
    summary = {
        **_finalize(overall),
        "total_rooms": len(rooms_out),
        "ready_rooms": ready_rooms,
        "incomplete_rooms": len(rooms_out) - ready_rooms,
    }

    return {
        "generated_at": ref_time.isoformat(),
        "building_id": str(building_id) if building_id is not None else None,
        "freshness_threshold_seconds": float(freshness_threshold_seconds),
        "inventory_basis": "simulated_poc_provisioned",
        "inventory_disclaimer": (
            "SIMULATED / PROVISIONED POC INVENTORY ONLY — reflects deterministic devices "
            "provisioned in public.devices. Does not represent an external Digitalcom project BOM."
        ),
        "summary": summary,
        "buildings": buildings_out,
        "floors": floors_out,
        "rooms": rooms_out,
        "provenance": queries.DEMO_PROVENANCE,
    }


def _safe_csv_cell(value: str) -> str:
    if value and value[0] in ("=", "+", "-", "@"):
        return f"'{value}"
    return value


def export_bounded_telemetry(
    conn: psycopg.Connection,
    *,
    tenant_id: UUID,
    start_time: datetime,
    end_time: datetime,
    fmt: str = "csv",
    site_ids: tuple[UUID, ...] | None = None,
    building_id: UUID | None = None,
    device_id: UUID | None = None,
    device_type: str | None = None,
    limit: int = 1000,
    statement_timeout_ms: int = DEFAULT_STATEMENT_TIMEOUT_MS,
) -> dict[str, Any]:
    """Export bounded, tenant-scoped historical telemetry in CSV or JSON (max 90d, max 5000 rows)."""
    export_fmt = fmt.strip().lower()
    if export_fmt not in ("csv", "json"):
        raise ValueError("format must be 'csv' or 'json'")
    row_limit = queries._require_positive_int("limit", limit, MAX_EXPORT_ROWS)

    if start_time.tzinfo is None or start_time.utcoffset() is None:
        raise ValueError("start_time must be timezone-aware")
    if end_time.tzinfo is None or end_time.utcoffset() is None:
        raise ValueError("end_time must be timezone-aware")
    start_utc = start_time.astimezone(UTC)
    end_utc = end_time.astimezone(UTC)
    if start_utc >= end_utc:
        raise ValueError("start_time must be strictly before end_time")
    if end_utc - start_utc > MAX_WINDOW:
        raise ValueError(f"Export window cannot exceed {MAX_EXPORT_WINDOW_DAYS} days")

    collected = []
    cursor: str | None = None
    truncated = False
    while len(collected) < row_limit:
        remaining = row_limit - len(collected)
        page_size = min(MAX_LIMIT, remaining)
        page = query_historical_readings(
            conn,
            tenant_id=tenant_id,
            start_time=start_utc,
            end_time=end_utc,
            site_ids=site_ids,
            building_id=building_id,
            device_id=device_id,
            device_type=device_type,
            limit=page_size,
            cursor=cursor,
            ascending=False,
            statement_timeout_ms=statement_timeout_ms,
        )
        collected.extend(page.items)
        if not page.next_cursor:
            break
        cursor = page.next_cursor
        if len(collected) >= row_limit:
            truncated = True
            break

    rows_serialized = []
    for item in collected:
        units = dict(item.units)
        if "air_quality" in units:
            units["air_quality"] = queries.AIR_QUALITY_UNIT_LABEL
        rows_serialized.append(
            {
                "event_id": str(item.event_id),
                "timestamp_utc": item.timestamp.astimezone(UTC).isoformat(),
                "ingested_at_utc": item.ingested_at.astimezone(UTC).isoformat(),
                "device_id": str(item.device_id),
                "device_code": item.device_code,
                "device_type": item.device_type,
                "building_id": str(item.building_id),
                "floor_id": str(item.floor_id),
                "room_id": str(item.room_id),
                "sequence_number": item.sequence_number,
                "measurements": item.measurements,
                "units": units,
                "provenance_mode": queries.DEMO_PROVENANCE["mode"],
            }
        )

    if export_fmt == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerow(
            [
                "event_id",
                "timestamp_utc",
                "ingested_at_utc",
                "device_id",
                "device_code",
                "device_type",
                "building_id",
                "floor_id",
                "room_id",
                "sequence_number",
                "measurements_json",
                "units_json",
                "provenance_mode",
            ]
        )
        for row in rows_serialized:
            writer.writerow(
                [
                    row["event_id"],
                    row["timestamp_utc"],
                    row["ingested_at_utc"],
                    row["device_id"],
                    _safe_csv_cell(row["device_code"]),
                    _safe_csv_cell(row["device_type"]),
                    row["building_id"],
                    row["floor_id"],
                    row["room_id"],
                    row["sequence_number"],
                    json.dumps(row["measurements"], sort_keys=True, separators=(",", ":")),
                    json.dumps(row["units"], sort_keys=True, separators=(",", ":")),
                    row["provenance_mode"],
                ]
            )
        body = buf.getvalue().encode("utf-8")
        content_type = "text/csv; charset=utf-8"
        filename = "nexuscore_simulated_telemetry_export.csv"
    else:
        payload = {
            "export_bounds": {
                "start_time": start_utc.isoformat(),
                "end_time": end_utc.isoformat(),
                "max_window_days": MAX_EXPORT_WINDOW_DAYS,
                "row_limit": row_limit,
                "max_row_limit": MAX_EXPORT_ROWS,
                "returned_rows": len(rows_serialized),
                "truncated": truncated,
            },
            "provenance": queries.DEMO_PROVENANCE,
            "items": rows_serialized,
        }
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        content_type = "application/json; charset=utf-8"
        filename = "nexuscore_simulated_telemetry_export.json"

    return {
        "body": body,
        "content_type": content_type,
        "filename": filename,
        "returned_rows": len(rows_serialized),
        "truncated": truncated,
    }
