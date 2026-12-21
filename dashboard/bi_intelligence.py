"""Read-only Business Intelligence rollups, operational decisions, and readiness scoring.

All insights, impact assessments, and scores are derived deterministically from
read-only TimescaleDB queries. No financial savings, utility tariffs, or
predictive hardware failure claims are fabricated.
"""

from __future__ import annotations

from collections import defaultdict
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
from analytics.readings import DEFAULT_FRESHNESS_SECONDS, DEFAULT_STATEMENT_TIMEOUT_MS
from dashboard import queries


NO_FINANCIAL_ESTIMATE_NOTE = (
    "Not estimated — utility tariff schedule and maintenance cost rates are not configured."
)
PREDICTIVE_MAINTENANCE_BOUNDARY = (
    "Predictive failure forecasting is explicitly unavailable: POC telemetry contains no "
    "hardware fault, breakdown, or maintenance work-order ground truth. Asset Health reflects "
    "live telemetry freshness, reporting coverage, and downtime gaps only."
)


def _clamp_pct(value: float) -> float:
    return round(max(0.0, min(100.0, value)), 1)


def _compute_readiness_score(
    *,
    reporting_pct: float | None,
    acceptance_pct: float | None,
    server_exceedance_rooms: int,
    server_rooms_total: int,
    unoccupied_waste_rooms: int,
    monitored_rooms_total: int,
) -> dict[str, Any]:
    """Compute a transparent, weighted 0-100 operational readiness score."""
    rep = float(reporting_pct) if reporting_pct is not None else 0.0
    acc = float(acceptance_pct) if acceptance_pct is not None else 100.0
    thermal = (
        100.0 * (server_rooms_total - server_exceedance_rooms) / server_rooms_total
        if server_rooms_total > 0
        else 100.0
    )
    efficiency = (
        100.0 * (monitored_rooms_total - unoccupied_waste_rooms) / monitored_rooms_total
        if monitored_rooms_total > 0
        else 100.0
    )
    weights = {
        "fleet_reporting": 0.35,
        "data_acceptance": 0.25,
        "thermal_compliance": 0.20,
        "energy_alignment": 0.20,
    }
    score = _clamp_pct(
        rep * weights["fleet_reporting"]
        + acc * weights["data_acceptance"]
        + thermal * weights["thermal_compliance"]
        + efficiency * weights["energy_alignment"]
    )
    band = "healthy" if score >= 85.0 else ("watch" if score >= 70.0 else "action_required")
    return {
        "score": score,
        "band": band,
        "formula": (
            "0.35 * fleet_reporting_pct + 0.25 * data_acceptance_pct "
            "+ 0.20 * server_thermal_compliance_pct + 0.20 * unoccupied_energy_alignment_pct"
        ),
        "components": {
            "fleet_reporting_pct": round(rep, 1),
            "data_acceptance_pct": round(acc, 1),
            "server_thermal_compliance_pct": round(thermal, 1),
            "unoccupied_energy_alignment_pct": round(efficiency, 1),
        },
        "weights": weights,
    }


def fetch_business_impact(
    conn: psycopg.Connection,
    *,
    tenant_id: UUID,
    site_ids: tuple[UUID, ...] | None = None,
    building_id: UUID | None = None,
    hours: int = 2,
    reference_time: datetime | None = None,
    freshness_threshold_seconds: float = DEFAULT_FRESHNESS_SECONDS,
    include_quarantine: bool = True,
    statement_timeout_ms: int = DEFAULT_STATEMENT_TIMEOUT_MS,
) -> dict[str, Any]:
    """Build executive business-impact posture, decision cards, and category rollups."""
    window_hours = queries._require_positive_int("hours", hours, queries.MAX_TREND_HOURS)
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

    overview = queries.fetch_overview(
        conn,
        tenant_id=tenant_id,
        site_ids=site_ids,
        building_id=building_id,
        reference_time=ref_time,
        freshness_threshold_seconds=freshness_threshold_seconds,
        quarantine_hours=24,
        include_quarantine=include_quarantine,
        statement_timeout_ms=statement_timeout_ms,
    )
    health = (
        query_ingestion_health(
            conn,
            tenant_id=tenant_id,
            site_ids=site_ids,
            window_hours=window_hours,
            reference_time=ref_time,
            freshness_threshold_seconds=freshness_threshold_seconds,
            statement_timeout_ms=statement_timeout_ms,
        )
        if include_quarantine
        else None
    )
    energy = query_energy_analytics(
        conn,
        tenant_id=tenant_id,
        start_time=start_time,
        end_time=ref_time,
        site_ids=site_ids,
        building_id=building_id,
        statement_timeout_ms=statement_timeout_ms,
    )
    env_hvac = dict(
        query_environment_hvac_analytics(
            conn,
            tenant_id=tenant_id,
            start_time=start_time,
            end_time=ref_time,
            site_ids=site_ids,
            building_id=building_id,
            statement_timeout_ms=statement_timeout_ms,
        )
    )
    env_hvac["air_quality_unit"] = queries.AIR_QUALITY_UNIT_LABEL
    occ_cov = query_occupancy_and_coverage(
        conn,
        tenant_id=tenant_id,
        start_time=start_time,
        end_time=ref_time,
        site_ids=site_ids,
        building_id=building_id,
        statement_timeout_ms=statement_timeout_ms,
    )
    devices_resp = queries.fetch_devices(
        conn,
        tenant_id=tenant_id,
        site_ids=site_ids,
        building_id=building_id,
        reference_time=ref_time,
        freshness_threshold_seconds=freshness_threshold_seconds,
        statement_timeout_ms=statement_timeout_ms,
    )
    devices = devices_resp["devices"]

    # Group per-device-type health posture for Asset Health view.
    by_type: dict[str, dict[str, int]] = defaultdict(
        lambda: {"total": 0, "fresh": 0, "stale": 0, "never_seen": 0, "clock_anomaly": 0}
    )
    devices_by_room: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for dev in devices:
        slot = by_type[dev["device_type"]]
        slot["total"] += 1
        status = dev["freshness_status"]
        if status in slot:
            slot[status] += 1
        devices_by_room[dev["room_id"]].append(dev)

    asset_health_by_type = [
        {
            "device_type": dtype,
            **counts,
            "availability_pct": (
                round(100.0 * counts["fresh"] / counts["total"], 1)
                if counts["total"] > 0
                else 0.0
            ),
        }
        for dtype, counts in sorted(by_type.items())
    ]

    # Identify unoccupied rooms with active HVAC / lighting load and thermal exceedances.
    waste_rooms: list[dict[str, Any]] = []
    server_exceedance_rooms: list[dict[str, Any]] = []
    comfort_drift_rooms: list[dict[str, Any]] = []
    server_rooms_total = 0

    for room in overview["rooms"]:
        r_id = room["room_id"]
        r_devs = devices_by_room.get(r_id, [])
        room_temp = room.get("temperature_c")
        if room["room_type"] == "server_room":
            server_rooms_total += 1
            if room_temp is not None and room_temp >= 22.0:
                server_exceedance_rooms.append(
                    {
                        "room_id": r_id,
                        "room_name": room["room_name"],
                        "building_name": room["building_name"],
                        "avg_temp_c": room_temp,
                        "threshold_c": 22.0,
                    }
                )
        elif room_temp is not None and (room_temp < 20.0 or room_temp > 24.5):
            comfort_drift_rooms.append(
                {
                    "room_id": r_id,
                    "room_name": room["room_name"],
                    "building_name": room["building_name"],
                    "room_type": room["room_type"],
                    "avg_temp_c": room_temp,
                }
            )

        if room["occupied"] is False:
            hvac_w = 0.0
            lighting_w = 0.0
            active_codes: list[str] = []
            for d in r_devs:
                if d["freshness_status"] != "fresh":
                    continue
                meas = d.get("latest_measurements") or d.get("measurements") or {}
                if d["device_type"] == "hvac" and isinstance(meas.get("power"), (int, float)):
                    if float(meas["power"]) >= 400.0:
                        hvac_w += float(meas["power"])
                        active_codes.append(d["device_code"])
                elif d["device_type"] == "smart_lighting" and isinstance(
                    meas.get("power"), (int, float)
                ):
                    if float(meas["power"]) >= 40.0 or meas.get("light_status") is True:
                        lighting_w += float(meas["power"])
                        active_codes.append(d["device_code"])
            total_waste_w = round(hvac_w + lighting_w, 1)
            if total_waste_w >= 400.0:
                waste_rooms.append(
                    {
                        "room_id": r_id,
                        "room_name": room["room_name"],
                        "building_name": room["building_name"],
                        "room_type": room["room_type"],
                        "hvac_power_w": round(hvac_w, 1),
                        "lighting_power_w": round(lighting_w, 1),
                        "total_avoidable_load_w": total_waste_w,
                        "active_devices": sorted(active_codes),
                    }
                )

    waste_rooms.sort(key=lambda r: r["total_avoidable_load_w"], reverse=True)
    total_avoidable_w = round(sum(r["total_avoidable_load_w"] for r in waste_rooms), 1)

    readiness = _compute_readiness_score(
        reporting_pct=overview["fleet"]["reporting_pct"],
        acceptance_pct=overview["quarantine"]["acceptance_rate_pct"],
        server_exceedance_rooms=len(server_exceedance_rooms),
        server_rooms_total=server_rooms_total,
        unoccupied_waste_rooms=len(waste_rooms),
        monitored_rooms_total=max(1, len(overview["rooms"])),
    )

    decisions: list[dict[str, Any]] = []

    if server_exceedance_rooms:
        names = ", ".join(
            f"{r['room_name']} ({r['avg_temp_c']}°C)" for r in server_exceedance_rooms[:4]
        )
        decisions.append(
            {
                "id": "impact-server-thermal",
                "category": "thermal_risk",
                "severity": "critical",
                "title": "Server Room Thermal Threshold Exceedance",
                "business_impact": (
                    f"{len(server_exceedance_rooms)} server room(s) are operating at or above the "
                    "22.0°C operational threshold, increasing cooling strain and equipment thermal risk."
                ),
                "evidence": f"Measured live temperatures: {names}.",
                "recommended_action": (
                    "Inspect server-room HVAC cooling setpoint, airflow dampers, and rack exhaust "
                    "immediately; verify cooling duty cycle in Indoor Environment."
                ),
                "quantified_load_w": None,
                "financial_savings_note": NO_FINANCIAL_ESTIMATE_NOTE,
                "confidence_basis": "Deterministic telemetry rule — non-AI",
            }
        )

    if waste_rooms:
        top_rooms = ", ".join(
            f"{r['room_name']} ({r['total_avoidable_load_w']} W)" for r in waste_rooms[:4]
        )
        decisions.append(
            {
                "id": "impact-unoccupied-energy",
                "category": "energy_waste",
                "severity": "high",
                "title": "Active HVAC & Lighting Load in Unoccupied Rooms",
                "business_impact": (
                    f"{len(waste_rooms)} unoccupied room(s) are drawing {total_avoidable_w} W of "
                    "combined HVAC/lighting end-use load without detected occupancy."
                ),
                "evidence": f"Top affected spaces: {top_rooms}.",
                "recommended_action": (
                    "Review occupancy-linked HVAC setback and lighting auto-off schedules for the "
                    "flagged rooms in Building Operations and Energy Intelligence."
                ),
                "quantified_load_w": total_avoidable_w,
                "financial_savings_note": NO_FINANCIAL_ESTIMATE_NOTE,
                "confidence_basis": "Deterministic telemetry rule — non-AI",
            }
        )

    stale_cnt = overview["fleet"]["stale"]
    never_cnt = overview["fleet"]["never_seen"]
    if stale_cnt > 0 or never_cnt > 0:
        decisions.append(
            {
                "id": "impact-asset-visibility",
                "category": "asset_reliability",
                "severity": "high" if (stale_cnt + never_cnt) >= 5 else "medium",
                "title": "Telemetry Visibility Gap Across Provisioned Fleet",
                "business_impact": (
                    f"{stale_cnt} stale and {never_cnt} never-seen device(s) reduce building "
                    f"observability to {overview['fleet']['reporting_pct']}% reporting coverage."
                ),
                "evidence": (
                    f"{overview['fleet']['fresh']}/{overview['fleet']['total']} devices fresh within "
                    f"{int(freshness_threshold_seconds)}s; {occ_cov['total_downtime_gaps']} downtime "
                    f"gap(s) observed in the last {window_hours}h window."
                ),
                "recommended_action": (
                    "Triage stale and never-seen devices in Asset Health to verify power, gateway "
                    "connectivity, and commissioning status."
                ),
                "quantified_load_w": None,
                "financial_savings_note": NO_FINANCIAL_ESTIMATE_NOTE,
                "confidence_basis": "Deterministic freshness classification (DEC-DE-05) — non-AI",
            }
        )

    if comfort_drift_rooms:
        names = ", ".join(
            f"{r['room_name']} ({r['avg_temp_c']}°C)" for r in comfort_drift_rooms[:4]
        )
        decisions.append(
            {
                "id": "impact-comfort-drift",
                "category": "indoor_environment",
                "severity": "medium",
                "title": "Occupant Comfort Band Drift Detected",
                "business_impact": (
                    f"{len(comfort_drift_rooms)} non-server room(s) are outside the 20.0–24.5°C "
                    "target comfort range."
                ),
                "evidence": f"Out-of-band rooms: {names}.",
                "recommended_action": (
                    "Compare room HVAC mode and cooling duty cycle in Indoor Environment to balance "
                    "zone setpoints."
                ),
                "quantified_load_w": None,
                "financial_savings_note": NO_FINANCIAL_ESTIMATE_NOTE,
                "confidence_basis": "Deterministic telemetry rule — non-AI",
            }
        )

    q_total = int(overview.get("quarantine", {}).get("total_quarantined", 0)) if include_quarantine else 0
    if include_quarantine and q_total > 0:
        top_reason = (
            overview["quarantine"]["by_reason"][0]["rejection_reason"]
            if overview["quarantine"]["by_reason"]
            else "unknown"
        )
        decisions.append(
            {
                "id": "impact-data-quality",
                "category": "data_integrity",
                "severity": "medium",
                "title": "Quarantined Telemetry Payloads Require Review",
                "business_impact": (
                    f"{q_total} malformed, duplicate-key, or unregistered payload(s) were isolated "
                    "from analytics over the last 24h to preserve data integrity."
                ),
                "evidence": (
                    f"Acceptance rate: {overview['quarantine']['acceptance_rate_pct']}%; "
                    f"top rejection reason: {top_reason}."
                ),
                "recommended_action": (
                    "Inspect rejection reasons and device references in Data Quality & Reliability "
                    "to fix upstream publisher formatting or device registration."
                ),
                "quantified_load_w": None,
                "financial_savings_note": NO_FINANCIAL_ESTIMATE_NOTE,
                "confidence_basis": "Durable quarantine audit — non-AI",
            }
        )

    return {
        "generated_at": ref_time.isoformat(),
        "window_hours": window_hours,
        "building_id": str(building_id) if building_id is not None else None,
        "readiness": readiness,
        "decisions": decisions,
        "waste_summary": {
            "affected_rooms_count": len(waste_rooms),
            "total_avoidable_load_w": total_avoidable_w,
            "financial_savings_note": NO_FINANCIAL_ESTIMATE_NOTE,
            "rooms": waste_rooms,
        },
        "thermal_summary": {
            "server_rooms_total": server_rooms_total,
            "server_exceedance_count": len(server_exceedance_rooms),
            "server_exceedance_rooms": server_exceedance_rooms,
            "comfort_drift_count": len(comfort_drift_rooms),
            "comfort_drift_rooms": comfort_drift_rooms,
            "air_quality_unit": queries.AIR_QUALITY_UNIT_LABEL,
        },
        "asset_health": {
            "by_device_type": asset_health_by_type,
            "total_downtime_gaps": occ_cov["total_downtime_gaps"],
            "predictive_maintenance_status": "unavailable",
            "predictive_maintenance_note": PREDICTIVE_MAINTENANCE_BOUNDARY,
        },
        "energy": energy,
        "environment_hvac": env_hvac,
        "occupancy_coverage": {
            "window_start": occ_cov["window_start"],
            "window_end": occ_cov["window_end"],
            "bucket_minutes": occ_cov["bucket_minutes"],
            "room_buckets_observed": occ_cov["room_buckets_observed"],
            "room_buckets_occupied": occ_cov["room_buckets_occupied"],
            "deduplicated_occupancy_rate_pct": occ_cov["deduplicated_occupancy_rate_pct"],
            "total_downtime_gaps": occ_cov["total_downtime_gaps"],
            "top_gap_devices": sorted(
                (d for d in occ_cov["devices"] if d["gap_count"] > 0),
                key=lambda d: d["gap_count"],
                reverse=True,
            )[:12],
        },
        "ingestion_health": (
            {
                "scope": "site_scoped" if site_ids is not None else "tenant_wide",
                "persisted_telemetry_count": health.persisted_telemetry_count,
                "dedup_processed_count": health.dedup_processed_count,
                "tenant_or_unattributed_quarantined_count": health.tenant_or_unattributed_quarantined_count,
                "total_handled_count": health.total_handled_count,
                "acceptance_rate_pct": health.acceptance_rate_pct,
                "rejection_rate_pct": health.rejection_rate_pct,
                "p50_lag_seconds": health.p50_lag_seconds,
                "p95_lag_seconds": health.p95_lag_seconds,
                "max_lag_seconds": health.max_lag_seconds,
                "negative_lag_count": health.negative_lag_count,
                "fleet_reporting_ratio": health.fleet_reporting_ratio,
            }
            if health is not None
            else {"redacted_for_role": True}
        ),
        "provenance": queries.DEMO_PROVENANCE,
    }
