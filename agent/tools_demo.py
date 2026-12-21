"""Verified read-only tool executors for the Deterministic Agent Core (Increment 3.2).

Every executor wraps an audited read-only function from ``dashboard/`` or
``analytics/``, injects ``auth.tenant_id`` exclusively from ``TrustedAuthContext``,
enforces ``spec.timeout_ms``, and redacts unattributed quarantine details from
non-data-engineer roles.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
from pydantic import BaseModel

from agent.contracts import (
    DataFreshnessInfo,
    Domain,
    TimeRangeInfo,
    ToolEvidenceItem,
    TrustedAuthContext,
)
from agent.registry import ToolSpec
from analytics import domain_metrics, metrics
from dashboard import bi_intelligence, ops_center, queries


@dataclass(frozen=True)
class ToolExecutionResult:
    tool_id: str
    domain: Domain
    data_source: str
    summary: str
    evidence: tuple[ToolEvidenceItem, ...]
    unknowns: tuple[str, ...] = ()
    limitations: tuple[str, ...] = ()
    recommended_next_step: str | None = None
    row_count: int | None = None
    freshness: DataFreshnessInfo | None = None
    time_range: TimeRangeInfo | None = None
    raw_data: dict[str, Any] = field(default_factory=dict)


def execute_verified_tool(
    conn: psycopg.Connection,
    spec: ToolSpec,
    auth: TrustedAuthContext,
    args: BaseModel,
    *,
    reference_time: datetime | None = None,
) -> ToolExecutionResult:
    """Execute one verified, read-only tool with server-injected tenant scope."""
    ref = (
        reference_time.astimezone(UTC)
        if reference_time is not None
        else datetime.now(UTC)
    )
    tid = auth.tenant_id
    timeout_ms = spec.timeout_ms
    can_see_unattributed_q = auth.has_permissions(frozenset({"reports:quarantine:read"}))

    if spec.tool_id == "ops.get_building_status":
        ov = dict(
            queries.fetch_overview(
                conn,
                tenant_id=tid,
                building_id=args.building_id,  # type: ignore[attr-defined]
                reference_time=ref,
                freshness_threshold_seconds=args.freshness_threshold_seconds,  # type: ignore[attr-defined]
                statement_timeout_ms=timeout_ms,
            )
        )
        # Redact unattributed quarantine details for non-data_eng roles.
        if not can_see_unattributed_q and "quarantine" in ov:
            ov["quarantine"] = {"redacted_for_role": True}
        fleet = ov["fleet"]
        silent = fleet["stale"] + fleet["never_seen"] + fleet["clock_anomaly"]
        return ToolExecutionResult(
            tool_id=spec.tool_id,
            domain=spec.domain,
            data_source=spec.data_source,
            summary=(
                f"{fleet['fresh']} of {fleet['total']} devices are reporting normally "
                f"({fleet['reporting_pct']}%); {silent} device(s) are not reporting "
                f"({fleet['stale']} stale, {fleet['never_seen']} never_seen, {fleet['clock_anomaly']} clock_anomaly)."
            ),
            evidence=(
                ToolEvidenceItem(
                    label="Fleet Reporting",
                    value=f"{fleet['fresh']}/{fleet['total']} ({fleet['reporting_pct']}%)",
                    tool_id=spec.tool_id,
                ),
                ToolEvidenceItem(
                    label="Campus Feeder Power",
                    value=f"{ov['energy']['feeder_power_w']} W",
                    tool_id=spec.tool_id,
                ),
                ToolEvidenceItem(
                    label="Space Occupancy",
                    value=f"{ov['occupancy']['occupied_rooms']}/{ov['occupancy']['monitored_rooms']} rooms ({ov['occupancy']['occupancy_rate_pct']}%)",
                    tool_id=spec.tool_id,
                ),
            ),
            unknowns=(
                "Physical state of silent or never-connected devices is unknown.",
                "Physical hardware failure cannot be diagnosed from telemetry alone.",
            ),
            limitations=("Backed by simulated POC telemetry only.",),
            recommended_next_step="Inspect silent devices in Devices & Handover or active issues in Actions.",
            row_count=fleet["total"],
            freshness=DataFreshnessInfo(
                reporting_devices=fleet["fresh"],
                total_devices=fleet["total"],
                silent_devices=silent,
                freshness_sla_seconds=args.freshness_threshold_seconds,  # type: ignore[attr-defined]
            ),
            raw_data=ov,
        )

    if spec.tool_id == "ops.list_active_actions":
        imp = bi_intelligence.fetch_business_impact(
            conn,
            tenant_id=tid,
            building_id=args.building_id,  # type: ignore[attr-defined]
            hours=args.hours,  # type: ignore[attr-defined]
            reference_time=ref,
            freshness_threshold_seconds=args.freshness_threshold_seconds,  # type: ignore[attr-defined]
            statement_timeout_ms=timeout_ms,
        )
        decisions = [
            d
            for d in imp["decisions"]
            if can_see_unattributed_q or d["category"] != "data_integrity"
        ]
        ev = tuple(
            ToolEvidenceItem(
                label=f"[{d['severity'].upper()}] {d['title']}",
                value=d["evidence"],
                tool_id=spec.tool_id,
            )
            for d in decisions[:4]
        ) or (
            ToolEvidenceItem(label="Active Actions", value="0 active issues", tool_id=spec.tool_id),
        )
        return ToolExecutionResult(
            tool_id=spec.tool_id,
            domain=spec.domain,
            data_source=spec.data_source,
            summary=(
                f"{len(decisions)} active operational issue(s) identified over the last {args.hours}h."  # type: ignore[attr-defined]
            ),
            evidence=ev,
            unknowns=(
                "Utility financial cost is unknown (tariffs not configured).",
                "Hardware fault status is unknown (no failure ground truth).",
            ),
            limitations=("Deterministic live rules only; no persisted incident workflow.",),
            recommended_next_step=(
                decisions[0]["recommended_action"] if decisions else "Continue routine monitoring."
            ),
            row_count=len(decisions),
            time_range=TimeRangeInfo(
                start=(ref - timedelta(hours=args.hours)).isoformat(),  # type: ignore[attr-defined]
                end=ref.isoformat(),
                window_hours=args.hours,  # type: ignore[attr-defined]
            ),
            raw_data={"decisions": decisions},
        )

    if spec.tool_id == "ops.get_environment_posture":
        start = ref - timedelta(hours=args.hours)  # type: ignore[attr-defined]
        eh = domain_metrics.query_environment_hvac_analytics(
            conn,
            tenant_id=tid,
            start_time=start,
            end_time=ref,
            building_id=args.building_id,  # type: ignore[attr-defined]
            statement_timeout_ms=timeout_ms,
        )
        return ToolExecutionResult(
            tool_id=spec.tool_id,
            domain=spec.domain,
            data_source=spec.data_source,
            summary=(
                f"Average temperature is {eh['avg_temp_c']}°C (max {eh['max_temp_c']}°C), "
                f"HVAC cooling duty is {eh['hvac_cooling_duty_pct']}%, and "
                f"{eh['server_temp_exceedances']} server-room sample(s) exceeded 22.0°C."
            ),
            evidence=(
                ToolEvidenceItem(
                    label="Temperature Avg / Max",
                    value=f"{eh['avg_temp_c']}°C / {eh['max_temp_c']}°C",
                    tool_id=spec.tool_id,
                ),
                ToolEvidenceItem(
                    label="HVAC Cooling Duty",
                    value=f"{eh['hvac_cooling_duty_pct']}%",
                    tool_id=spec.tool_id,
                ),
                ToolEvidenceItem(
                    label="Server Exceedances (>=22°C)",
                    value=str(eh["server_temp_exceedances"]),
                    tool_id=spec.tool_id,
                ),
                ToolEvidenceItem(
                    label="Air Quality Unit",
                    value="unknown (unratified)",
                    tool_id=spec.tool_id,
                ),
            ),
            unknowns=(
                "air_quality unit is unknown (unratified) — do not interpret as calibrated CO2 ppm.",
                "Outdoor weather and manual setpoint overrides are unknown.",
            ),
            limitations=("Backed by simulated POC telemetry only.",),
            recommended_next_step="Inspect warm server rooms or comfort-drift zones in Spaces & Comfort.",
            row_count=len(eh.get("rooms", [])),
            time_range=TimeRangeInfo(
                start=start.isoformat(),
                end=ref.isoformat(),
                window_hours=args.hours,  # type: ignore[attr-defined]
            ),
            raw_data=eh,
        )

    if spec.tool_id == "ops.get_occupancy_summary":
        start = ref - timedelta(hours=args.hours)  # type: ignore[attr-defined]
        oc = domain_metrics.query_occupancy_and_coverage(
            conn,
            tenant_id=tid,
            start_time=start,
            end_time=ref,
            building_id=args.building_id,  # type: ignore[attr-defined]
            statement_timeout_ms=timeout_ms,
        )
        return ToolExecutionResult(
            tool_id=spec.tool_id,
            domain=spec.domain,
            data_source=spec.data_source,
            summary=(
                f"Room-deduplicated occupancy rate is {oc['deduplicated_occupancy_rate_pct']}% "
                f"({oc['room_buckets_occupied']}/{oc['room_buckets_observed']} room-buckets occupied) "
                f"with {oc['total_downtime_gaps']} telemetry downtime gap(s)."
            ),
            evidence=(
                ToolEvidenceItem(
                    label="Deduplicated Occupancy Rate",
                    value=f"{oc['deduplicated_occupancy_rate_pct']}%",
                    tool_id=spec.tool_id,
                ),
                ToolEvidenceItem(
                    label="Occupied / Observed Buckets",
                    value=f"{oc['room_buckets_occupied']} / {oc['room_buckets_observed']}",
                    tool_id=spec.tool_id,
                ),
                ToolEvidenceItem(
                    label="Downtime Gaps",
                    value=str(oc["total_downtime_gaps"]),
                    tool_id=spec.tool_id,
                ),
            ),
            unknowns=("Motion/occupancy sensors may not detect stationary occupants.",),
            limitations=("Backed by simulated POC telemetry only.",),
            recommended_next_step="Compare low-occupancy rooms against HVAC/lighting schedules in Energy.",
            row_count=len(oc.get("devices", [])),
            time_range=TimeRangeInfo(
                start=start.isoformat(),
                end=ref.isoformat(),
                window_hours=args.hours,  # type: ignore[attr-defined]
            ),
            raw_data=oc,
        )

    if spec.tool_id == "devices.list_fleet_status":
        res = queries.fetch_devices(
            conn,
            tenant_id=tid,
            building_id=args.building_id,  # type: ignore[attr-defined]
            room_id=args.room_id,  # type: ignore[attr-defined]
            device_type=args.device_type,  # type: ignore[attr-defined]
            freshness=args.freshness,  # type: ignore[attr-defined]
            search=args.search,  # type: ignore[attr-defined]
            reference_time=ref,
            freshness_threshold_seconds=args.freshness_threshold_seconds,  # type: ignore[attr-defined]
            statement_timeout_ms=timeout_ms,
        )
        devs = res["devices"]
        counts = {"fresh": 0, "stale": 0, "never_seen": 0, "clock_anomaly": 0}
        for d in devs:
            st = d.get("freshness_status")
            if st in counts:
                counts[st] += 1
        silent = counts["stale"] + counts["never_seen"] + counts["clock_anomaly"]
        examples = ", ".join(d["device_code"] for d in devs[:5]) or "none"
        return ToolExecutionResult(
            tool_id=spec.tool_id,
            domain=spec.domain,
            data_source=spec.data_source,
            summary=(
                f"Found {res['total']} matching device(s): {counts['fresh']} fresh, "
                f"{counts['stale']} stale, {counts['never_seen']} never_seen, "
                f"{counts['clock_anomaly']} clock_anomaly (examples: {examples})."
            ),
            evidence=(
                ToolEvidenceItem(label="Matching Devices", value=str(res["total"]), tool_id=spec.tool_id),
                ToolEvidenceItem(
                    label="Breakdown",
                    value=f"{counts['fresh']} fresh · {counts['stale']} stale · {counts['never_seen']} never_seen",
                    tool_id=spec.tool_id,
                ),
                ToolEvidenceItem(label="Sample Codes", value=examples, tool_id=spec.tool_id),
            ),
            unknowns=("Physical state of stale or never-connected devices is unknown.",),
            limitations=("Backed by simulated POC telemetry only.",),
            recommended_next_step="Open any silent device in Devices & Handover to inspect its 24h troubleshooting drawer.",
            row_count=res["total"],
            freshness=DataFreshnessInfo(
                reporting_devices=counts["fresh"],
                total_devices=res["total"],
                silent_devices=silent,
                freshness_sla_seconds=args.freshness_threshold_seconds,  # type: ignore[attr-defined]
            ),
            raw_data=res,
        )

    if spec.tool_id == "devices.get_troubleshooting_bundle":
        res = ops_center.fetch_device_troubleshooting(
            conn,
            tenant_id=tid,
            device_id=args.device_id,  # type: ignore[attr-defined]
            hours=args.hours,  # type: ignore[attr-defined]
            reference_time=ref,
            freshness_threshold_seconds=args.freshness_threshold_seconds,  # type: ignore[attr-defined]
            statement_timeout_ms=timeout_ms,
        )
        dev = res["device"]
        return ToolExecutionResult(
            tool_id=spec.tool_id,
            domain=spec.domain,
            data_source=spec.data_source,
            summary=(
                f"Device {dev['device_code']} ({dev['device_type']}) in {dev['building_name']} · {dev['room_name']} "
                f"is {dev['freshness_status']} with {res['downtime_gaps']['gap_count']} downtime gap(s) "
                f"and {res['quarantine_evidence']['total_in_window']} device-attributed quarantine event(s)."
            ),
            evidence=(
                ToolEvidenceItem(label="Freshness", value=str(dev["freshness_status"]), tool_id=spec.tool_id),
                ToolEvidenceItem(
                    label="24h Events / Gaps",
                    value=f"{res['downtime_gaps']['observed_events']} events · {res['downtime_gaps']['gap_count']} gaps",
                    tool_id=spec.tool_id,
                ),
                ToolEvidenceItem(
                    label="Device Quarantine",
                    value=str(res["quarantine_evidence"]["total_in_window"]),
                    tool_id=spec.tool_id,
                ),
            ),
            unknowns=tuple(res["unknown_conditions"]),
            limitations=("Unattributed quarantine payloads (device_id IS NULL) are excluded for tenant isolation.",),
            recommended_next_step=res["recommended_steps"][0]["step"],
            row_count=res["downtime_gaps"]["observed_events"],
            time_range=TimeRangeInfo(
                start=(ref - timedelta(hours=args.hours)).isoformat(),  # type: ignore[attr-defined]
                end=ref.isoformat(),
                window_hours=args.hours,  # type: ignore[attr-defined]
            ),
            raw_data=res,
        )

    if spec.tool_id == "devices.get_category_availability":
        imp = bi_intelligence.fetch_business_impact(
            conn,
            tenant_id=tid,
            building_id=args.building_id,  # type: ignore[attr-defined]
            hours=args.hours,  # type: ignore[attr-defined]
            reference_time=ref,
            freshness_threshold_seconds=args.freshness_threshold_seconds,  # type: ignore[attr-defined]
            statement_timeout_ms=timeout_ms,
        )
        ah = imp["asset_health"]
        cats = ah["by_device_type"]
        lowest = min(cats, key=lambda c: c["availability_pct"]) if cats else None
        return ToolExecutionResult(
            tool_id=spec.tool_id,
            domain=spec.domain,
            data_source=spec.data_source,
            summary=(
                f"Lowest reporting category is {lowest['device_type']} at {lowest['availability_pct']}% "
                f"({lowest['fresh']}/{lowest['total']} fresh); {ah['total_downtime_gaps']} total gap(s) in {args.hours}h."  # type: ignore[attr-defined]
                if lowest
                else "No provisioned devices found in selected scope."
            ),
            evidence=tuple(
                ToolEvidenceItem(
                    label=c["device_type"],
                    value=f"{c['availability_pct']}% ({c['fresh']}/{c['total']} fresh)",
                    tool_id=spec.tool_id,
                )
                for c in cats
            ),
            unknowns=(ah["predictive_maintenance_note"],),
            limitations=("Backed by simulated POC telemetry only.",),
            recommended_next_step="Triage low-availability device categories in Devices & Handover.",
            row_count=len(cats),
            raw_data=ah,
        )

    if spec.tool_id == "energy.get_consumption_summary":
        start = ref - timedelta(hours=args.hours)  # type: ignore[attr-defined]
        en = domain_metrics.query_energy_analytics(
            conn,
            tenant_id=tid,
            start_time=start,
            end_time=ref,
            building_id=args.building_id,  # type: ignore[attr-defined]
            statement_timeout_ms=timeout_ms,
        )
        eu = en["end_use"]
        return ToolExecutionResult(
            tool_id=spec.tool_id,
            domain=spec.domain,
            data_source=spec.data_source,
            summary=(
                f"Reset-safe feeder energy totaled {en['total_feeder_energy_kwh']} kWh across "
                f"{len(en['meters'])} meter(s) ({en['total_counter_resets']} reset(s) handled). "
                f"Separate end-use averages: HVAC {eu['hvac_avg_power_w']} W, Lighting {eu['lighting_avg_power_w']} W."
            ),
            evidence=(
                ToolEvidenceItem(
                    label="Feeder Energy (Reset-Safe)",
                    value=f"{en['total_feeder_energy_kwh']} kWh",
                    tool_id=spec.tool_id,
                ),
                ToolEvidenceItem(
                    label="HVAC Avg / Peak",
                    value=f"{eu['hvac_avg_power_w']} W / {eu['hvac_peak_power_w']} W",
                    tool_id=spec.tool_id,
                ),
                ToolEvidenceItem(
                    label="Lighting Avg / Peak",
                    value=f"{eu['lighting_avg_power_w']} W / {eu['lighting_peak_power_w']} W",
                    tool_id=spec.tool_id,
                ),
            ),
            unknowns=(
                "Financial utility cost is unknown (tariffs not configured).",
                "Multi-room operational attribution awaits DEC-SW-06.",
            ),
            limitations=("Feeder meters and HVAC/lighting end-use loads are kept separate to prevent double-counting.",),
            recommended_next_step="Review meter-level consumption in Energy.",
            row_count=len(en["meters"]),
            time_range=TimeRangeInfo(
                start=start.isoformat(),
                end=ref.isoformat(),
                window_hours=args.hours,  # type: ignore[attr-defined]
            ),
            raw_data=en,
        )

    if spec.tool_id == "energy.get_unoccupied_waste":
        imp = bi_intelligence.fetch_business_impact(
            conn,
            tenant_id=tid,
            building_id=args.building_id,  # type: ignore[attr-defined]
            hours=args.hours,  # type: ignore[attr-defined]
            reference_time=ref,
            freshness_threshold_seconds=args.freshness_threshold_seconds,  # type: ignore[attr-defined]
            statement_timeout_ms=timeout_ms,
        )
        ws = imp["waste_summary"]
        ev = tuple(
            ToolEvidenceItem(
                label=f"{rm['room_name']} ({rm['building_name']})",
                value=f"{rm['total_avoidable_load_w']} W (HVAC {rm['hvac_power_w']} W · Lighting {rm['lighting_power_w']} W)",
                tool_id=spec.tool_id,
            )
            for rm in ws["rooms"][:5]
        ) or (
            ToolEvidenceItem(label="Unoccupied Waste", value="0 W (0 rooms flagged)", tool_id=spec.tool_id),
        )
        return ToolExecutionResult(
            tool_id=spec.tool_id,
            domain=spec.domain,
            data_source=spec.data_source,
            summary=(
                f"{ws['affected_rooms_count']} empty room(s) are drawing {ws['total_avoidable_load_w']} W "
                "of active HVAC/lighting load."
            ),
            evidence=ev,
            unknowns=(
                ws["financial_savings_note"],
                "Occupancy sensors may not detect stationary occupants.",
            ),
            limitations=("Backed by simulated POC telemetry only.",),
            recommended_next_step="Review occupancy-based HVAC setback and lighting auto-off schedules in Energy.",
            row_count=ws["affected_rooms_count"],
            time_range=TimeRangeInfo(
                start=(ref - timedelta(hours=args.hours)).isoformat(),  # type: ignore[attr-defined]
                end=ref.isoformat(),
                window_hours=args.hours,  # type: ignore[attr-defined]
            ),
            raw_data=ws,
        )

    if spec.tool_id == "energy.get_load_trend":
        tr = queries.fetch_trends(
            conn,
            tenant_id=tid,
            building_id=args.building_id,  # type: ignore[attr-defined]
            hours=args.hours,  # type: ignore[attr-defined]
            reference_time=ref,
            statement_timeout_ms=timeout_ms,
        )
        series = tr["series"]
        latest_pt = series[-1] if series else None
        return ToolExecutionResult(
            tool_id=spec.tool_id,
            domain=spec.domain,
            data_source=spec.data_source,
            summary=(
                f"Retrieved {len(series)} trend bucket(s) over {args.hours}h "  # type: ignore[attr-defined]
                f"(latest feeder load: {latest_pt['feeder_power_w']} W)."
                if latest_pt
                else f"No trend buckets available in the last {args.hours}h."  # type: ignore[attr-defined]
            ),
            evidence=(
                ToolEvidenceItem(label="Buckets Returned", value=str(len(series)), tool_id=spec.tool_id),
                ToolEvidenceItem(
                    label="Latest Feeder Load",
                    value=f"{latest_pt['feeder_power_w']} W" if latest_pt else "Unavailable",
                    tool_id=spec.tool_id,
                ),
            ),
            unknowns=("Weather normalization is unavailable (no outdoor temperature source).",),
            limitations=("Capped at 5,000 raw readings per trend request.",),
            recommended_next_step="Inspect the power trajectory chart on Home or Energy.",
            row_count=len(series),
            time_range=TimeRangeInfo(
                start=tr["start_time"],
                end=tr["end_time"],
                window_hours=args.hours,  # type: ignore[attr-defined]
            ),
            raw_data=tr,
        )

    if spec.tool_id == "projects.get_commissioning_readiness":
        comm = ops_center.fetch_commissioning_readiness(
            conn,
            tenant_id=tid,
            building_id=args.building_id,  # type: ignore[attr-defined]
            reference_time=ref,
            freshness_threshold_seconds=args.freshness_threshold_seconds,  # type: ignore[attr-defined]
            statement_timeout_ms=timeout_ms,
        )
        s = comm["summary"]
        return ToolExecutionResult(
            tool_id=spec.tool_id,
            domain=spec.domain,
            data_source=spec.data_source,
            summary=(
                f"Simulated POC commissioning readiness: {s['fresh']}/{s['provisioned']} devices live "
                f"({s['live_reporting_pct']}%), {s['ready_rooms']}/{s['total_rooms']} rooms ready, "
                f"and {s['incomplete_rooms']} room(s) still require attention."
            ),
            evidence=(
                ToolEvidenceItem(
                    label="Live / Provisioned Devices",
                    value=f"{s['fresh']} / {s['provisioned']} ({s['live_reporting_pct']}%)",
                    tool_id=spec.tool_id,
                ),
                ToolEvidenceItem(
                    label="Ready / Total Rooms",
                    value=f"{s['ready_rooms']} / {s['total_rooms']} ({s['incomplete_rooms']} incomplete)",
                    tool_id=spec.tool_id,
                ),
            ),
            unknowns=("External Digitalcom project BOM and handover milestone dates are unknown.",),
            limitations=(comm["inventory_disclaimer"],),
            recommended_next_step="Review incomplete rooms in Devices & Handover -> Commissioning Readiness.",
            row_count=s["total_rooms"],
            freshness=DataFreshnessInfo(
                reporting_devices=s["fresh"],
                total_devices=s["provisioned"],
                silent_devices=s["stale"] + s["never_seen"] + s["clock_anomaly"],
                freshness_sla_seconds=args.freshness_threshold_seconds,  # type: ignore[attr-defined]
            ),
            raw_data=comm,
        )

    if spec.tool_id == "reports.get_pipeline_health":
        ih = metrics.query_ingestion_health(
            conn,
            tenant_id=tid,
            window_hours=args.hours,  # type: ignore[attr-defined]
            reference_time=ref,
            freshness_threshold_seconds=args.freshness_threshold_seconds,  # type: ignore[attr-defined]
            statement_timeout_ms=timeout_ms,
        )
        return ToolExecutionResult(
            tool_id=spec.tool_id,
            domain=spec.domain,
            data_source=spec.data_source,
            summary=(
                f"Pipeline acceptance rate is {ih.acceptance_rate_pct}% "
                f"({ih.persisted_telemetry_count} persisted, {ih.tenant_or_unattributed_quarantined_count} quarantined); "
                f"ingestion lag p50={ih.p50_lag_seconds}s, p95={ih.p95_lag_seconds}s."
            ),
            evidence=(
                ToolEvidenceItem(
                    label="Acceptance / Rejection",
                    value=f"{ih.acceptance_rate_pct}% / {ih.rejection_rate_pct}%",
                    tool_id=spec.tool_id,
                ),
                ToolEvidenceItem(
                    label="Lag p50 / p95 / max",
                    value=f"{ih.p50_lag_seconds}s / {ih.p95_lag_seconds}s / {ih.max_lag_seconds}s",
                    tool_id=spec.tool_id,
                ),
                ToolEvidenceItem(
                    label="Quarantined Payloads",
                    value=str(ih.tenant_or_unattributed_quarantined_count),
                    tool_id=spec.tool_id,
                ),
            ),
            unknowns=(
                "Originating device/tenant is unknown for malformed payloads stored with device_id IS NULL.",
            ),
            limitations=("Restricted to data_eng role due to unattributed quarantine visibility.",),
            recommended_next_step="Inspect rejection reasons in Engineering & Data -> Pipeline & Data Trust.",
            row_count=ih.total_handled_count,
            time_range=TimeRangeInfo(
                start=ih.window_start.isoformat(),
                end=ih.window_end.isoformat(),
                window_hours=ih.window_hours,
            ),
            raw_data={"acceptance_rate_pct": ih.acceptance_rate_pct, "p95_lag_seconds": ih.p95_lag_seconds},
        )

    if spec.tool_id == "reports.prepare_bounded_export":
        start = ref - timedelta(hours=args.hours)  # type: ignore[attr-defined]
        out = ops_center.export_bounded_telemetry(
            conn,
            tenant_id=tid,
            start_time=start,
            end_time=ref,
            fmt=args.fmt,  # type: ignore[attr-defined]
            building_id=args.building_id,  # type: ignore[attr-defined]
            device_type=args.device_type,  # type: ignore[attr-defined]
            limit=args.limit,  # type: ignore[attr-defined]
            statement_timeout_ms=timeout_ms,
        )
        return ToolExecutionResult(
            tool_id=spec.tool_id,
            domain=spec.domain,
            data_source=spec.data_source,
            summary=(
                f"Prepared bounded {args.fmt.upper()} export with {out['returned_rows']} row(s) "  # type: ignore[attr-defined]
                f"(truncated={out['truncated']}, max 90d / 5,000 rows)."
            ),
            evidence=(
                ToolEvidenceItem(label="Export Format", value=args.fmt.upper(), tool_id=spec.tool_id),  # type: ignore[attr-defined]
                ToolEvidenceItem(label="Returned Rows", value=str(out["returned_rows"]), tool_id=spec.tool_id),
                ToolEvidenceItem(label="Truncated", value=str(out["truncated"]), tool_id=spec.tool_id),
            ),
            unknowns=("Quarantined rows are intentionally excluded from analytical exports.",),
            limitations=("Simulated POC telemetry only; capped at 90 days and 5,000 rows.",),
            recommended_next_step="Download the bounded export in Engineering & Data -> Data Export.",
            row_count=out["returned_rows"],
            time_range=TimeRangeInfo(
                start=start.isoformat(),
                end=ref.isoformat(),
                window_hours=args.hours,  # type: ignore[attr-defined]
            ),
            raw_data={"filename": out["filename"], "returned_rows": out["returned_rows"], "truncated": out["truncated"]},
        )

    raise KeyError(f"No verified executor registered for tool_id '{spec.tool_id}'")
