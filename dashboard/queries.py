"""Read-only dashboard queries, KPI rollups, and deterministic operational insights."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import psycopg

from analytics.domain_metrics import (
    query_energy_analytics,
    query_environment_hvac_analytics,
    query_occupancy_and_coverage,
)
from analytics.metrics import query_ingestion_health
from analytics.readings import (
    DEFAULT_FRESHNESS_SECONDS,
    DEFAULT_STATEMENT_TIMEOUT_MS,
    MEASUREMENT_UNITS,
    FreshnessStatus,
    LatestDeviceReading,
    query_historical_readings,
    query_latest_readings,
)


MAX_TREND_HOURS = 24
MAX_TREND_ROWS = 5000
MAX_QUARANTINE_HOURS = 168
MAX_QUARANTINE_LIMIT = 100
AIR_QUALITY_UNIT_LABEL = "unknown (unratified)"

DEMO_PROVENANCE: dict[str, Any] = {
    "mode": "simulated_demo",
    "simulated": True,
    "disclaimer": (
        "SIMULATED DEMO DATA — NexusCore POC topology only. "
        "No live Software Backend or physical hardware integration."
    ),
    "ai_enabled": False,
}


def _require_positive_int(name: str, value: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1 or value > maximum:
        raise ValueError(f"{name} must be an integer between 1 and {maximum}")
    return value


def _round_opt(value: float | None, digits: int = 2) -> float | None:
    return round(value, digits) if value is not None else None


def _mean_opt(values: list[float], digits: int = 2) -> float | None:
    return round(sum(values) / len(values), digits) if values else None


def _iso_opt(value: datetime | None) -> str | None:
    return value.astimezone(UTC).isoformat() if value is not None else None


def _read_only_tx(conn: psycopg.Connection, statement_timeout_ms: int):
    timeout_ms = _require_positive_int("statement_timeout_ms", statement_timeout_ms, 60_000)

    class _Ctx:
        def __enter__(self_inner):
            self_inner._tx = conn.transaction()
            self_inner._tx.__enter__()
            conn.execute("SET TRANSACTION READ ONLY")
            conn.execute(
                "SELECT set_config('statement_timeout', %s, true)",
                (f"{timeout_ms}ms",),
            )
            return conn

        def __exit__(self_inner, exc_type, exc, tb):
            return self_inner._tx.__exit__(exc_type, exc, tb)

    return _Ctx()


def fetch_hierarchy(
    conn: psycopg.Connection,
    *,
    tenant_id: UUID,
    site_ids: tuple[UUID, ...] | None = None,
    statement_timeout_ms: int = DEFAULT_STATEMENT_TIMEOUT_MS,
) -> dict[str, Any]:
    """Fetch tenant-scoped (and optionally site-scoped) hierarchy names (read-only)."""
    site_filter_sites = " AND site_id = ANY(%s)" if site_ids is not None else ""
    site_filter_buildings = " AND site_id = ANY(%s)" if site_ids is not None else ""
    site_filter_rooms = " AND site_id = ANY(%s)" if site_ids is not None else ""
    site_params: tuple[Any, ...] = (tenant_id, list(site_ids)) if site_ids is not None else (tenant_id,)

    with _read_only_tx(conn, statement_timeout_ms):
        tenant_row = conn.execute(
            "SELECT tenant_id, name FROM public.tenants WHERE tenant_id = %s",
            (tenant_id,),
        ).fetchone()
        site_rows = conn.execute(
            f"""
            SELECT site_id, name, address
            FROM public.sites
            WHERE tenant_id = %s{site_filter_sites}
            ORDER BY name ASC
            """,
            site_params,
        ).fetchall()
        building_rows = conn.execute(
            f"""
            SELECT building_id, site_id, name
            FROM public.buildings
            WHERE tenant_id = %s{site_filter_buildings}
            ORDER BY name ASC
            """,
            site_params,
        ).fetchall()
        floor_rows = conn.execute(
            f"""
            SELECT f.floor_id, f.building_id, f.name, f.floor_number
            FROM public.floors AS f
            JOIN public.buildings AS b
              ON b.building_id = f.building_id
             AND b.tenant_id = f.tenant_id
             AND b.site_id = f.site_id
            WHERE f.tenant_id = %s{(' AND b.site_id = ANY(%s)' if site_ids is not None else '')}
            ORDER BY f.building_id ASC, f.floor_number ASC
            """,
            site_params,
        ).fetchall()
        room_rows = conn.execute(
            f"""
            SELECT room_id, site_id, building_id, floor_id, name, room_type
            FROM public.rooms
            WHERE tenant_id = %s{site_filter_rooms}
            ORDER BY name ASC
            """,
            site_params,
        ).fetchall()

    buildings_by_id = {
        row[0]: {"building_id": row[0], "site_id": row[1], "building_name": row[2]}
        for row in building_rows
    }
    floors_by_id = {
        row[0]: {
            "floor_id": row[0],
            "building_id": row[1],
            "floor_name": row[2],
            "floor_number": row[3],
        }
        for row in floor_rows
    }
    rooms_by_id = {}
    for row in room_rows:
        b = buildings_by_id.get(row[2], {})
        f = floors_by_id.get(row[3], {})
        rooms_by_id[row[0]] = {
            "room_id": row[0],
            "site_id": row[1],
            "building_id": row[2],
            "building_name": b.get("building_name", str(row[2])),
            "floor_id": row[3],
            "floor_name": f.get("floor_name", str(row[3])),
            "floor_number": f.get("floor_number"),
            "room_name": row[4],
            "room_type": row[5],
        }

    return {
        "tenant": (
            {"tenant_id": str(tenant_row[0]), "name": tenant_row[1]}
            if tenant_row
            else None
        ),
        "sites": [
            {"site_id": str(row[0]), "name": row[1], "address": row[2]}
            for row in site_rows
        ],
        "buildings": buildings_by_id,
        "floors": floors_by_id,
        "rooms": rooms_by_id,
    }


def fetch_quarantine_summary(
    conn: psycopg.Connection,
    *,
    tenant_id: UUID | None = None,
    site_ids: tuple[UUID, ...] | None = None,
    include_unattributed: bool = False,
    hours: int = 24,
    limit: int = 25,
    reference_time: datetime | None = None,
    statement_timeout_ms: int = DEFAULT_STATEMENT_TIMEOUT_MS,
) -> dict[str, Any]:
    """Summarize tenant-scoped (and optionally site-scoped) quarantine incidents (read-only).

    Fails closed if ``tenant_id`` is None so unscoped global quarantine/dedup
    queries can never execute accidentally. When ``site_ids`` is provided,
    unattributed payloads (``device_id IS NULL``) are strictly excluded.
    """
    if tenant_id is None:
        raise ValueError("tenant_id is required for quarantine summary queries (fail-closed)")
    window_hours = _require_positive_int("hours", hours, MAX_QUARANTINE_HOURS)
    max_items = _require_positive_int("limit", limit, MAX_QUARANTINE_LIMIT)
    ref_time = (
        reference_time.astimezone(UTC)
        if reference_time is not None
        else datetime.now(UTC)
    )
    since = ref_time - timedelta(hours=window_hours)

    with _read_only_tx(conn, statement_timeout_ms):
        if site_ids is not None:
            # Site-restricted scope: exclude device_id IS NULL (unattributable to a site).
            reason_rows = conn.execute(
                """
                SELECT q.rejection_reason, count(*) AS cnt
                FROM public.telemetry_quarantine AS q
                JOIN public.devices AS d ON d.device_id = q.device_id
                WHERE q.ingested_at >= %s AND q.ingested_at <= %s
                  AND d.tenant_id = %s
                  AND d.site_id = ANY(%s)
                GROUP BY q.rejection_reason
                ORDER BY cnt DESC, q.rejection_reason ASC
                """,
                (since, ref_time, tenant_id, list(site_ids)),
            ).fetchall()
            recent_rows = conn.execute(
                """
                SELECT q.quarantine_id, q.event_id, q.device_id, q.rejection_reason, q.ingested_at
                FROM public.telemetry_quarantine AS q
                JOIN public.devices AS d ON d.device_id = q.device_id
                WHERE q.ingested_at >= %s AND q.ingested_at <= %s
                  AND d.tenant_id = %s
                  AND d.site_id = ANY(%s)
                ORDER BY q.ingested_at DESC, q.quarantine_id DESC
                LIMIT %s
                """,
                (since, ref_time, tenant_id, list(site_ids), max_items),
            ).fetchall()
            accepted_row = conn.execute(
                """
                SELECT count(*)
                FROM public.event_deduplication AS e
                JOIN public.devices AS d ON d.device_id = e.device_id
                WHERE d.tenant_id = %s
                  AND d.site_id = ANY(%s)
                  AND e.processed_at >= %s AND e.processed_at <= %s
                """,
                (tenant_id, list(site_ids), since, ref_time),
            ).fetchone()
        else:
            q_scope = (
                "(d.tenant_id = %s OR q.device_id IS NULL)"
                if include_unattributed
                else "d.tenant_id = %s"
            )
            reason_rows = conn.execute(
                f"""
                SELECT q.rejection_reason, count(*) AS cnt
                FROM public.telemetry_quarantine AS q
                LEFT JOIN public.devices AS d ON d.device_id = q.device_id
                WHERE q.ingested_at >= %s AND q.ingested_at <= %s
                  AND {q_scope}
                GROUP BY q.rejection_reason
                ORDER BY cnt DESC, q.rejection_reason ASC
                """,
                (since, ref_time, tenant_id),
            ).fetchall()
            recent_rows = conn.execute(
                f"""
                SELECT q.quarantine_id, q.event_id, q.device_id, q.rejection_reason, q.ingested_at
                FROM public.telemetry_quarantine AS q
                LEFT JOIN public.devices AS d ON d.device_id = q.device_id
                WHERE q.ingested_at >= %s AND q.ingested_at <= %s
                  AND {q_scope}
                ORDER BY q.ingested_at DESC, q.quarantine_id DESC
                LIMIT %s
                """,
                (since, ref_time, tenant_id, max_items),
            ).fetchall()
            accepted_row = conn.execute(
                """
                SELECT count(*)
                FROM public.event_deduplication AS e
                JOIN public.devices AS d ON d.device_id = e.device_id
                WHERE d.tenant_id = %s
                  AND e.processed_at >= %s AND e.processed_at <= %s
                """,
                (tenant_id, since, ref_time),
            ).fetchone()

    total_quarantined = sum(int(row[1]) for row in reason_rows)
    total_accepted = int(accepted_row[0]) if accepted_row else 0
    total_processed = total_accepted + total_quarantined
    acceptance_rate = (
        round(100.0 * total_accepted / total_processed, 2)
        if total_processed > 0
        else None
    )

    return {
        "window_hours": window_hours,
        "total_quarantined": total_quarantined,
        "total_accepted": total_accepted,
        "acceptance_rate_pct": acceptance_rate,
        "by_reason": [
            {"rejection_reason": row[0], "count": int(row[1])} for row in reason_rows
        ],
        "recent": [
            {
                "quarantine_id": str(row[0]),
                "event_id": str(row[1]) if row[1] else None,
                "device_id": str(row[2]) if row[2] else None,
                "rejection_reason": row[3],
                "ingested_at": _iso_opt(row[4]),
            }
            for row in recent_rows
        ],
        "provenance": DEMO_PROVENANCE,
    }


def generate_operational_insights(
    latest_readings: list[LatestDeviceReading],
    rooms_by_id: dict[UUID, dict[str, Any]],
    quarantine_summary: dict[str, Any],
) -> list[dict[str, Any]]:
    """Produce deterministic, rule-based operational insights (explicitly non-AI)."""
    insights: list[dict[str, Any]] = []

    stale = [r for r in latest_readings if r.freshness_status is FreshnessStatus.STALE]
    if stale:
        insights.append(
            {
                "id": "stale-devices",
                "severity": "high" if len(stale) >= 5 else "medium",
                "category": "reliability",
                "rule_based": True,
                "ai_generated": False,
                "title": f"{len(stale)} stale device(s) stopped reporting",
                "summary": (
                    "Devices reported previously but exceeded the active event-time "
                    "freshness threshold."
                ),
                "recommended_action": "Inspect simulated feeder status, broker connectivity, or device power.",
                "affected_count": len(stale),
                "examples": [r.device_code for r in stale[:6]],
            }
        )

    never_seen = [
        r for r in latest_readings if r.freshness_status is FreshnessStatus.NEVER_SEEN
    ]
    if never_seen:
        insights.append(
            {
                "id": "never-seen-devices",
                "severity": "medium",
                "category": "onboarding",
                "rule_based": True,
                "ai_generated": False,
                "title": f"{len(never_seen)} device(s) have never reported",
                "summary": "Registered in the POC inventory with no telemetry events ingested yet.",
                "recommended_action": "Verify device provisioning, topic configuration, or commissioning schedule.",
                "affected_count": len(never_seen),
                "examples": [r.device_code for r in never_seen[:6]],
            }
        )

    anomalies = [
        r
        for r in latest_readings
        if r.freshness_status is FreshnessStatus.CLOCK_ANOMALY
    ]
    if anomalies:
        insights.append(
            {
                "id": "clock-anomaly-devices",
                "severity": "high",
                "category": "data_quality",
                "rule_based": True,
                "ai_generated": False,
                "title": f"{len(anomalies)} device(s) sent future timestamps",
                "summary": "Event timestamps are ahead of the reference clock and are not classified as fresh.",
                "recommended_action": "Check NTP/time synchronization on the affected publishers.",
                "affected_count": len(anomalies),
                "examples": [r.device_code for r in anomalies[:6]],
            }
        )

    hot_servers: list[str] = []
    for r in latest_readings:
        if r.freshness_status is not FreshnessStatus.FRESH or not r.latest_measurements:
            continue
        room = rooms_by_id.get(r.room_id)
        if not room or room.get("room_type") != "server_room":
            continue
        temp = r.latest_measurements.get("temperature")
        if isinstance(temp, (int, float)) and not isinstance(temp, bool) and temp >= 22.0:
            hot_servers.append(f"{room['room_name']} ({temp:.1f}°C)")
    if hot_servers:
        max_temp = max(
            r.latest_measurements["temperature"]
            for r in latest_readings
            if r.freshness_status is FreshnessStatus.FRESH
            and r.latest_measurements
            and rooms_by_id.get(r.room_id, {}).get("room_type") == "server_room"
            and isinstance(r.latest_measurements.get("temperature"), (int, float))
            and not isinstance(r.latest_measurements.get("temperature"), bool)
        )
        unique_servers = sorted(set(hot_servers))
        insights.append(
            {
                "id": "server-room-thermal",
                "severity": "high" if max_temp >= 23.0 else "medium",
                "category": "thermal",
                "rule_based": True,
                "ai_generated": False,
                "title": f"Server-room thermal watch ({len(unique_servers)} reading(s) >= 22°C)",
                "summary": f"Peak server-room temperature reached {max_temp:.1f}°C.",
                "recommended_action": "Verify CRAC/HVAC cooling setpoint and airflow in affected server rooms.",
                "affected_count": len(unique_servers),
                "examples": unique_servers[:4],
            }
        )

    # Energy waste: non-server room unoccupied with fresh cooling or lighting active.
    by_room: dict[UUID, list[LatestDeviceReading]] = defaultdict(list)
    for r in latest_readings:
        if r.freshness_status is FreshnessStatus.FRESH and r.latest_measurements:
            by_room[r.room_id].append(r)

    waste_rooms: list[str] = []
    for room_id, items in by_room.items():
        room = rooms_by_id.get(room_id)
        if not room or room.get("room_type") == "server_room":
            continue
        occ_vals = [
            item.latest_measurements.get("occupancy")
            for item in items
            if item.device_type == "occupancy_sensor"
            and isinstance(item.latest_measurements.get("occupancy"), bool)
        ]
        if not occ_vals or any(occ_vals):
            continue
        hvac_cool = any(
            item.device_type == "hvac"
            and item.latest_measurements.get("mode") == "cool"
            for item in items
        )
        light_on = any(
            item.device_type == "smart_lighting"
            and item.latest_measurements.get("light_status") is True
            for item in items
        )
        if hvac_cool or light_on:
            flags = []
            if hvac_cool:
                flags.append("HVAC cooling")
            if light_on:
                flags.append("lighting on")
            waste_rooms.append(f"{room['room_name']} ({', '.join(flags)})")

    if waste_rooms:
        waste_rooms.sort()
        insights.append(
            {
                "id": "unoccupied-energy-waste",
                "severity": "medium",
                "category": "energy",
                "rule_based": True,
                "ai_generated": False,
                "title": f"Potential energy waste in {len(waste_rooms)} unoccupied room(s)",
                "summary": "HVAC cooling or lighting remains active despite fresh unoccupied readings.",
                "recommended_action": "Review room setback schedules and occupancy-linked control rules.",
                "affected_count": len(waste_rooms),
                "examples": waste_rooms[:5],
            }
        )

    total_q = int(quarantine_summary.get("total_quarantined", 0))
    if total_q > 0:
        top_reasons = [
            f"{item['rejection_reason']} ({item['count']})"
            for item in quarantine_summary.get("by_reason", [])[:3]
        ]
        insights.append(
            {
                "id": "quarantine-incidents",
                "severity": "high" if total_q >= 10 else "medium",
                "category": "data_quality",
                "rule_based": True,
                "ai_generated": False,
                "title": f"{total_q} quarantined payload(s) in last {quarantine_summary.get('window_hours', 24)}h",
                "summary": "Rejected deliveries were isolated durably without polluting telemetry tables.",
                "recommended_action": "Inspect rejection reasons and fix offending publisher schemas or device IDs.",
                "affected_count": total_q,
                "examples": top_reasons,
            }
        )

    severity_rank = {"high": 0, "medium": 1, "info": 2}
    insights.sort(key=lambda item: (severity_rank.get(item["severity"], 9), item["id"]))
    return insights


def _build_device_dict(
    reading: LatestDeviceReading,
    rooms_by_id: dict[UUID, dict[str, Any]],
) -> dict[str, Any]:
    room = rooms_by_id.get(reading.room_id, {})
    units = dict(reading.units)
    if "air_quality" in units:
        units["air_quality"] = AIR_QUALITY_UNIT_LABEL
    return {
        "device_id": str(reading.device_id),
        "device_code": reading.device_code,
        "tenant_id": str(reading.tenant_id),
        "site_id": str(reading.site_id),
        "building_id": str(reading.building_id),
        "building_name": room.get("building_name", str(reading.building_id)),
        "floor_id": str(reading.floor_id),
        "floor_name": room.get("floor_name", str(reading.floor_id)),
        "floor_number": room.get("floor_number"),
        "room_id": str(reading.room_id),
        "room_name": room.get("room_name", str(reading.room_id)),
        "room_type": room.get("room_type", "unknown"),
        "device_type": reading.device_type,
        "lifecycle_status": reading.lifecycle_status,
        "connectivity_status": reading.connectivity_status,
        "freshness_status": reading.freshness_status.value,
        "age_seconds": _round_opt(reading.age_seconds, 1),
        "last_event_timestamp": _iso_opt(reading.last_event_timestamp),
        "last_newer_event_ingested_at": _iso_opt(reading.last_newer_event_ingested_at),
        "latest_measurements": reading.latest_measurements,
        "units": units,
    }


def fetch_overview(
    conn: psycopg.Connection,
    *,
    tenant_id: UUID,
    reference_time: datetime | None = None,
    freshness_threshold_seconds: float = DEFAULT_FRESHNESS_SECONDS,
    site_ids: tuple[UUID, ...] | None = None,
    building_id: UUID | None = None,
    device_type: str | None = None,
    quarantine_hours: int = 24,
    include_quarantine: bool = True,
    include_unattributed_quarantine: bool = False,
    statement_timeout_ms: int = DEFAULT_STATEMENT_TIMEOUT_MS,
) -> dict[str, Any]:
    """Build executive KPIs, building/room rollups, quarantine summary, and insights."""
    ref_time = (
        reference_time.astimezone(UTC)
        if reference_time is not None
        else datetime.now(UTC)
    )
    hierarchy = fetch_hierarchy(
        conn, tenant_id=tenant_id, site_ids=site_ids, statement_timeout_ms=statement_timeout_ms
    )
    rooms_by_id = hierarchy["rooms"]

    # Always fetch full building filter options from hierarchy.
    all_buildings = [
        {"building_id": str(bid), "name": info["building_name"]}
        for bid, info in hierarchy["buildings"].items()
    ]

    latest = query_latest_readings(
        conn,
        tenant_id=tenant_id,
        site_ids=site_ids,
        building_id=building_id,
        device_type=device_type,
        limit=1000,
        reference_time=ref_time,
        freshness_threshold_seconds=freshness_threshold_seconds,
        statement_timeout_ms=statement_timeout_ms,
    )
    if include_quarantine:
        quarantine = fetch_quarantine_summary(
            conn,
            tenant_id=tenant_id,
            site_ids=site_ids,
            include_unattributed=(include_unattributed_quarantine and site_ids is None),
            hours=quarantine_hours,
            limit=15,
            reference_time=ref_time,
            statement_timeout_ms=statement_timeout_ms,
        )
    else:
        quarantine = {
            "redacted_for_role": True,
            "window_hours": quarantine_hours,
            "total_quarantined": 0,
            "total_accepted": None,
            "acceptance_rate_pct": None,
            "by_reason": [],
            "recent": [],
            "provenance": DEMO_PROVENANCE,
        }

    counts = Counter(r.freshness_status for r in latest)
    total_devices = len(latest)
    fresh_count = counts[FreshnessStatus.FRESH]
    stale_count = counts[FreshnessStatus.STALE]
    never_seen_count = counts[FreshnessStatus.NEVER_SEEN]
    anomaly_count = counts[FreshnessStatus.CLOCK_ANOMALY]

    # Separate feeder meter totals from end-use HVAC/lighting to avoid double-counting.
    feeder_power_vals: list[float] = []
    hvac_power_vals: list[float] = []
    lighting_power_vals: list[float] = []
    energy_kwh_vals: list[float] = []
    temps: list[float] = []
    server_temps: list[float] = []
    humidities: list[float] = []
    air_qualities: list[float] = []

    room_buckets: dict[UUID, list[LatestDeviceReading]] = defaultdict(list)
    building_buckets: dict[UUID, list[LatestDeviceReading]] = defaultdict(list)

    for r in latest:
        room_buckets[r.room_id].append(r)
        building_buckets[r.building_id].append(r)
        m = r.latest_measurements or {}
        if r.freshness_status is not FreshnessStatus.FRESH or not m:
            continue
        room_type = rooms_by_id.get(r.room_id, {}).get("room_type")
        pwr = m.get("power")
        if isinstance(pwr, (int, float)) and not isinstance(pwr, bool):
            if r.device_type == "energy_meter":
                feeder_power_vals.append(float(pwr))
            elif r.device_type == "hvac":
                hvac_power_vals.append(float(pwr))
            elif r.device_type == "smart_lighting":
                lighting_power_vals.append(float(pwr))
        eng = m.get("energy")
        if (
            r.device_type == "energy_meter"
            and isinstance(eng, (int, float))
            and not isinstance(eng, bool)
        ):
            energy_kwh_vals.append(float(eng))
        temp = m.get("temperature")
        if isinstance(temp, (int, float)) and not isinstance(temp, bool):
            temps.append(float(temp))
            if room_type == "server_room":
                server_temps.append(float(temp))
        hum = m.get("humidity")
        if isinstance(hum, (int, float)) and not isinstance(hum, bool):
            humidities.append(float(hum))
        aq = m.get("air_quality")
        if isinstance(aq, (int, float)) and not isinstance(aq, bool):
            air_qualities.append(float(aq))

    rooms_summary: list[dict[str, Any]] = []
    monitored_rooms = 0
    occupied_rooms = 0
    for room_id, items in sorted(
        room_buckets.items(),
        key=lambda kv: (
            rooms_by_id.get(kv[0], {}).get("building_name", ""),
            rooms_by_id.get(kv[0], {}).get("floor_number") or 0,
            rooms_by_id.get(kv[0], {}).get("room_name", ""),
        ),
    ):
        meta = rooms_by_id.get(room_id, {})
        fresh_items = [x for x in items if x.freshness_status is FreshnessStatus.FRESH]
        room_temps = [
            float(x.latest_measurements["temperature"])
            for x in fresh_items
            if x.latest_measurements
            and isinstance(x.latest_measurements.get("temperature"), (int, float))
            and not isinstance(x.latest_measurements.get("temperature"), bool)
        ]
        room_hums = [
            float(x.latest_measurements["humidity"])
            for x in fresh_items
            if x.latest_measurements
            and isinstance(x.latest_measurements.get("humidity"), (int, float))
            and not isinstance(x.latest_measurements.get("humidity"), bool)
        ]
        room_feeder_w = [
            float(x.latest_measurements["power"])
            for x in fresh_items
            if x.device_type == "energy_meter"
            and x.latest_measurements
            and isinstance(x.latest_measurements.get("power"), (int, float))
            and not isinstance(x.latest_measurements.get("power"), bool)
        ]
        occ_flags = [
            x.latest_measurements["occupancy"]
            for x in fresh_items
            if x.device_type == "occupancy_sensor"
            and x.latest_measurements
            and isinstance(x.latest_measurements.get("occupancy"), bool)
        ]
        room_occ: bool | None = None
        if occ_flags:
            monitored_rooms += 1
            room_occ = any(occ_flags)
            if room_occ:
                occupied_rooms += 1
        hvac_modes = [
            x.latest_measurements.get("mode")
            for x in fresh_items
            if x.device_type == "hvac" and x.latest_measurements
        ]
        light_states = [
            x.latest_measurements.get("light_status")
            for x in fresh_items
            if x.device_type == "smart_lighting"
            and x.latest_measurements
            and isinstance(x.latest_measurements.get("light_status"), bool)
        ]
        rooms_summary.append(
            {
                "room_id": str(room_id),
                "room_name": meta.get("room_name", str(room_id)),
                "room_type": meta.get("room_type", "unknown"),
                "building_id": str(meta.get("building_id", "")),
                "building_name": meta.get("building_name", ""),
                "floor_number": meta.get("floor_number"),
                "device_count": len(items),
                "fresh_count": len(fresh_items),
                "stale_count": sum(
                    1 for x in items if x.freshness_status is FreshnessStatus.STALE
                ),
                "never_seen_count": sum(
                    1 for x in items if x.freshness_status is FreshnessStatus.NEVER_SEEN
                ),
                "temperature_c": _mean_opt(room_temps, 1),
                "humidity_pct": _mean_opt(room_hums, 1),
                "power_w": _round_opt(sum(room_feeder_w), 1) if room_feeder_w else None,
                "occupied": room_occ,
                "hvac_mode": hvac_modes[0] if hvac_modes else None,
                "light_on": any(light_states) if light_states else None,
            }
        )

    buildings_summary: list[dict[str, Any]] = []
    for bid, items in sorted(
        building_buckets.items(),
        key=lambda kv: hierarchy["buildings"].get(kv[0], {}).get("building_name", ""),
    ):
        bname = hierarchy["buildings"].get(bid, {}).get("building_name", str(bid))
        b_fresh = [x for x in items if x.freshness_status is FreshnessStatus.FRESH]
        b_feeder_w = [
            float(x.latest_measurements["power"])
            for x in b_fresh
            if x.device_type == "energy_meter"
            and x.latest_measurements
            and isinstance(x.latest_measurements.get("power"), (int, float))
            and not isinstance(x.latest_measurements.get("power"), bool)
        ]
        b_temps = [
            float(x.latest_measurements["temperature"])
            for x in b_fresh
            if x.latest_measurements
            and isinstance(x.latest_measurements.get("temperature"), (int, float))
            and not isinstance(x.latest_measurements.get("temperature"), bool)
        ]
        buildings_summary.append(
            {
                "building_id": str(bid),
                "building_name": bname,
                "device_count": len(items),
                "fresh_count": len(b_fresh),
                "stale_count": sum(
                    1 for x in items if x.freshness_status is FreshnessStatus.STALE
                ),
                "never_seen_count": sum(
                    1 for x in items if x.freshness_status is FreshnessStatus.NEVER_SEEN
                ),
                "feeder_power_w": _round_opt(sum(b_feeder_w), 1) if b_feeder_w else 0.0,
                "avg_temperature_c": _mean_opt(b_temps, 1),
            }
        )

    insights = generate_operational_insights(latest, rooms_by_id, quarantine)

    return {
        "generated_at": ref_time.isoformat(),
        "freshness_threshold_seconds": freshness_threshold_seconds,
        "tenant": hierarchy["tenant"],
        "sites": hierarchy["sites"],
        "fleet": {
            "total": total_devices,
            "fresh": fresh_count,
            "stale": stale_count,
            "never_seen": never_seen_count,
            "clock_anomaly": anomaly_count,
            "reporting_pct": (
                round(100.0 * fresh_count / total_devices, 1)
                if total_devices > 0
                else 0.0
            ),
        },
        "energy": {
            "feeder_power_w": round(sum(feeder_power_vals), 1),
            "hvac_power_w": round(sum(hvac_power_vals), 1),
            "lighting_power_w": round(sum(lighting_power_vals), 1),
            "cumulative_energy_kwh": round(sum(energy_kwh_vals), 4),
            "note": "Feeder meters and end-use HVAC/lighting loads are reported separately to avoid double-counting.",
        },
        "environment": {
            "avg_temperature_c": _mean_opt(temps, 1),
            "server_room_max_temp_c": _round_opt(max(server_temps), 1) if server_temps else None,
            "avg_humidity_pct": _mean_opt(humidities, 1),
            "avg_air_quality_index": _mean_opt(air_qualities, 0),
            "air_quality_unit": AIR_QUALITY_UNIT_LABEL,
        },
        "occupancy": {
            "monitored_rooms": monitored_rooms,
            "occupied_rooms": occupied_rooms,
            "occupancy_rate_pct": (
                round(100.0 * occupied_rooms / monitored_rooms, 1)
                if monitored_rooms > 0
                else None
            ),
        },
        "buildings": buildings_summary,
        "rooms": rooms_summary,
        "quarantine": quarantine,
        "insights": insights,
        "filters": {
            "buildings": all_buildings,
            "device_types": sorted(MEASUREMENT_UNITS.keys()),
        },
        "provenance": DEMO_PROVENANCE,
    }


def fetch_trends(
    conn: psycopg.Connection,
    *,
    tenant_id: UUID,
    hours: int = 2,
    bucket_minutes: int = 5,
    site_ids: tuple[UUID, ...] | None = None,
    building_id: UUID | None = None,
    device_type: str | None = None,
    reference_time: datetime | None = None,
    statement_timeout_ms: int = DEFAULT_STATEMENT_TIMEOUT_MS,
) -> dict[str, Any]:
    """Aggregate bounded historical readings into chronological time buckets."""
    window_hours = _require_positive_int("hours", hours, MAX_TREND_HOURS)
    bucket_min = _require_positive_int("bucket_minutes", bucket_minutes, 60)
    end_time = (
        reference_time.astimezone(UTC)
        if reference_time is not None
        else datetime.now(UTC)
    )
    start_time = end_time - timedelta(hours=window_hours)

    hierarchy = fetch_hierarchy(
        conn, tenant_id=tenant_id, site_ids=site_ids, statement_timeout_ms=statement_timeout_ms
    )
    rooms_by_id = hierarchy["rooms"]

    readings = []
    cursor = None
    while len(readings) < MAX_TREND_ROWS:
        page = query_historical_readings(
            conn,
            tenant_id=tenant_id,
            site_ids=site_ids,
            building_id=building_id,
            device_type=device_type,
            start_time=start_time,
            end_time=end_time,
            limit=min(1000, MAX_TREND_ROWS - len(readings)),
            cursor=cursor,
            ascending=True,
            statement_timeout_ms=statement_timeout_ms,
        )
        readings.extend(page.items)
        if page.next_cursor is None:
            break
        cursor = page.next_cursor

    bucket_sec = bucket_min * 60
    buckets: dict[int, dict[str, Any]] = {}
    for item in readings:
        epoch = int(item.timestamp.astimezone(UTC).timestamp())
        bkey = (epoch // bucket_sec) * bucket_sec
        slot = buckets.setdefault(
            bkey,
            {
                "feeder_by_dev": defaultdict(list),
                "hvac_by_dev": defaultdict(list),
                "light_by_dev": defaultdict(list),
                "temps": [],
                "server_temps": [],
                "occ_by_room": {},
                "event_count": 0,
            },
        )
        slot["event_count"] += 1
        m = item.measurements or {}
        pwr = m.get("power")
        if isinstance(pwr, (int, float)) and not isinstance(pwr, bool):
            if item.device_type == "energy_meter":
                slot["feeder_by_dev"][item.device_id].append(float(pwr))
            elif item.device_type == "hvac":
                slot["hvac_by_dev"][item.device_id].append(float(pwr))
            elif item.device_type == "smart_lighting":
                slot["light_by_dev"][item.device_id].append(float(pwr))
        temp = m.get("temperature")
        if isinstance(temp, (int, float)) and not isinstance(temp, bool):
            slot["temps"].append(float(temp))
            if rooms_by_id.get(item.room_id, {}).get("room_type") == "server_room":
                slot["server_temps"].append(float(temp))
        occ = m.get("occupancy")
        if item.device_type == "occupancy_sensor" and isinstance(occ, bool):
            slot["occ_by_room"][item.room_id] = (
                slot["occ_by_room"].get(item.room_id, False) or occ
            )

    def _sum_per_device_mean(by_dev: dict[UUID, list[float]]) -> float | None:
        if not by_dev:
            return None
        return round(sum(sum(vals) / len(vals) for vals in by_dev.values()), 1)

    series = []
    for bkey in sorted(buckets):
        slot = buckets[bkey]
        occ_map = slot["occ_by_room"]
        occ_pct = (
            round(100.0 * sum(1 for v in occ_map.values() if v) / len(occ_map), 1)
            if occ_map
            else None
        )
        series.append(
            {
                "timestamp": datetime.fromtimestamp(bkey, tz=UTC).isoformat(),
                "feeder_power_w": _sum_per_device_mean(slot["feeder_by_dev"]),
                "hvac_power_w": _sum_per_device_mean(slot["hvac_by_dev"]),
                "lighting_power_w": _sum_per_device_mean(slot["light_by_dev"]),
                "avg_temp_c": _mean_opt(slot["temps"], 1),
                "server_temp_c": _mean_opt(slot["server_temps"], 1),
                "occupancy_pct": occ_pct,
                "event_count": slot["event_count"],
            }
        )

    return {
        "window_hours": window_hours,
        "bucket_minutes": bucket_min,
        "start_time": start_time.isoformat(),
        "end_time": end_time.isoformat(),
        "sampled_events": len(readings),
        "truncated": len(readings) >= MAX_TREND_ROWS,
        "series": series,
        "provenance": DEMO_PROVENANCE,
    }


def fetch_devices(
    conn: psycopg.Connection,
    *,
    tenant_id: UUID,
    site_ids: tuple[UUID, ...] | None = None,
    building_id: UUID | None = None,
    room_id: UUID | None = None,
    device_type: str | None = None,
    freshness: str | None = None,
    search: str | None = None,
    reference_time: datetime | None = None,
    freshness_threshold_seconds: float = DEFAULT_FRESHNESS_SECONDS,
    statement_timeout_ms: int = DEFAULT_STATEMENT_TIMEOUT_MS,
) -> dict[str, Any]:
    """Return filterable, searchable latest device fleet rows."""
    if freshness is not None and freshness not in {s.value for s in FreshnessStatus}:
        raise ValueError(f"Unsupported freshness filter: {freshness}")

    ref_time = (
        reference_time.astimezone(UTC)
        if reference_time is not None
        else datetime.now(UTC)
    )
    hierarchy = fetch_hierarchy(
        conn, tenant_id=tenant_id, site_ids=site_ids, statement_timeout_ms=statement_timeout_ms
    )
    rooms_by_id = hierarchy["rooms"]
    latest = query_latest_readings(
        conn,
        tenant_id=tenant_id,
        site_ids=site_ids,
        building_id=building_id,
        room_id=room_id,
        device_type=device_type,
        limit=1000,
        reference_time=ref_time,
        freshness_threshold_seconds=freshness_threshold_seconds,
        statement_timeout_ms=statement_timeout_ms,
    )

    items = [_build_device_dict(r, rooms_by_id) for r in latest]
    if freshness is not None:
        items = [d for d in items if d["freshness_status"] == freshness]
    if search:
        needle = search.strip().lower()
        if needle:
            items = [
                d
                for d in items
                if needle in d["device_code"].lower()
                or needle in d["room_name"].lower()
                or needle in d["building_name"].lower()
                or needle in d["device_type"].lower()
            ]

    return {
        "generated_at": ref_time.isoformat(),
        "total": len(items),
        "devices": items,
        "provenance": DEMO_PROVENANCE,
    }


def fetch_advanced_analytics(
    conn: psycopg.Connection,
    *,
    tenant_id: UUID,
    building_id: UUID | None = None,
    hours: int = 2,
    reference_time: datetime | None = None,
    freshness_threshold_seconds: float = DEFAULT_FRESHNESS_SECONDS,
    statement_timeout_ms: int = DEFAULT_STATEMENT_TIMEOUT_MS,
) -> dict[str, Any]:
    """Return read-only OPS-004 ingestion health and ANA-003..010 domain analytics."""
    window_hours = _require_positive_int("hours", hours, MAX_TREND_HOURS)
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

    health = query_ingestion_health(
        conn,
        tenant_id=tenant_id,
        window_hours=window_hours,
        reference_time=ref_time,
        freshness_threshold_seconds=freshness_threshold_seconds,
        statement_timeout_ms=statement_timeout_ms,
    )
    energy = query_energy_analytics(
        conn,
        tenant_id=tenant_id,
        start_time=start_time,
        end_time=ref_time,
        building_id=building_id,
        statement_timeout_ms=statement_timeout_ms,
    )
    climate_hvac = dict(
        query_environment_hvac_analytics(
            conn,
            tenant_id=tenant_id,
            start_time=start_time,
            end_time=ref_time,
            building_id=building_id,
            statement_timeout_ms=statement_timeout_ms,
        )
    )
    climate_hvac["air_quality_unit"] = AIR_QUALITY_UNIT_LABEL
    occupancy_coverage = query_occupancy_and_coverage(
        conn,
        tenant_id=tenant_id,
        start_time=start_time,
        end_time=ref_time,
        building_id=building_id,
        statement_timeout_ms=statement_timeout_ms,
    )

    return {
        "generated_at": ref_time.isoformat(),
        "window_hours": window_hours,
        "window_start": start_time.isoformat(),
        "window_end": ref_time.isoformat(),
        "building_id": str(building_id) if building_id is not None else None,
        "ingestion_health": {
            "scope": "tenant_wide",
            "persisted_telemetry_count": health.persisted_telemetry_count,
            "dedup_processed_count": health.dedup_processed_count,
            "tenant_or_unattributed_quarantined_count": health.tenant_or_unattributed_quarantined_count,
            "total_handled_count": health.total_handled_count,
            "acceptance_rate_pct": health.acceptance_rate_pct,
            "rejection_rate_pct": health.rejection_rate_pct,
            "quarantine_by_reason": [
                {"rejection_reason": reason, "count": count}
                for reason, count in health.quarantine_by_reason
            ],
            "p50_lag_seconds": health.p50_lag_seconds,
            "p95_lag_seconds": health.p95_lag_seconds,
            "max_lag_seconds": health.max_lag_seconds,
            "negative_lag_count": health.negative_lag_count,
            "fleet_total": health.fleet_total,
            "fleet_fresh": health.fleet_fresh,
            "fleet_stale": health.fleet_stale,
            "fleet_never_seen": health.fleet_never_seen,
            "fleet_clock_anomaly": health.fleet_clock_anomaly,
            "fleet_reporting_ratio": health.fleet_reporting_ratio,
        },
        "energy": energy,
        "environment_hvac": climate_hvac,
        "occupancy_coverage": occupancy_coverage,
        "provenance": DEMO_PROVENANCE,
    }
