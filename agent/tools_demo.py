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
from uuid import UUID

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


class ScopeAuthorizationError(PermissionError):
    """Raised when a requested site, building, or device is outside TrustedAuthContext."""


class DeviceNotFoundError(LookupError):
    """Raised when a device identifier does not exist within authorized tenant scope."""


def _fmt_num(value: Any, suffix: str = "", unavailable: str = "Unavailable") -> str:
    """Format an optional numeric value honestly without ever emitting 'None°C' / 'None W'."""
    if value is None:
        return unavailable
    return f"{value}{suffix}"


def _enforce_site_scope(
    conn: psycopg.Connection,
    auth: TrustedAuthContext,
    *,
    building_id: UUID | None = None,
    room_id: UUID | None = None,
    statement_timeout_ms: int = 5000,
) -> tuple[UUID, ...] | None:
    """Validate fail-closed site authorization and building/room-to-site membership."""
    if not auth.has_site_scope():
        raise ScopeAuthorizationError(
            "No authorized site scope granted for this context (fail-closed policy)."
        )
    if not auth.allowed_site_ids:
        return None  # Explicitly authorized tenant-wide via allow_all_sites=True

    if building_id is not None:
        with queries._read_only_tx(conn, statement_timeout_ms):
            row = conn.execute(
                """
                SELECT site_id
                FROM public.buildings
                WHERE tenant_id = %s AND building_id = %s
                """,
                (auth.tenant_id, building_id),
            ).fetchone()
        if row is None or row[0] not in auth.allowed_site_ids:
            raise ScopeAuthorizationError(
                "Requested building is outside authorized site scope."
            )

    if room_id is not None:
        with queries._read_only_tx(conn, statement_timeout_ms):
            row = conn.execute(
                """
                SELECT site_id
                FROM public.rooms
                WHERE tenant_id = %s AND room_id = %s
                """,
                (auth.tenant_id, room_id),
            ).fetchone()
        if row is None or row[0] not in auth.allowed_site_ids:
            raise ScopeAuthorizationError(
                "Requested room is outside authorized site scope."
            )

    return auth.allowed_site_ids


def _resolve_authorized_device_id(
    conn: psycopg.Connection,
    auth: TrustedAuthContext,
    *,
    device_id: UUID | None = None,
    device_code: str | None = None,
    statement_timeout_ms: int = 5000,
) -> UUID:
    """Resolve and validate device_id/device_code against trusted tenant & site metadata."""
    if not auth.has_site_scope():
        raise ScopeAuthorizationError(
            "No authorized site scope granted for this context (fail-closed policy)."
        )
    with queries._read_only_tx(conn, statement_timeout_ms):
        if device_id is not None:
            row = conn.execute(
                """
                SELECT device_id, site_id
                FROM public.devices
                WHERE tenant_id = %s AND device_id = %s
                """,
                (auth.tenant_id, device_id),
            ).fetchone()
        elif device_code is not None:
            row = conn.execute(
                """
                SELECT device_id, site_id
                FROM public.devices
                WHERE tenant_id = %s AND UPPER(device_code) = UPPER(%s)
                ORDER BY device_id ASC
                LIMIT 1
                """,
                (auth.tenant_id, device_code.strip()),
            ).fetchone()
        else:
            raise DeviceNotFoundError("No device identifier provided.")

    if row is None:
        raise DeviceNotFoundError("Requested device was not found in authorized tenant scope.")
    resolved_id, dev_site_id = row[0], row[1]
    if auth.allowed_site_ids and dev_site_id not in auth.allowed_site_ids:
        raise ScopeAuthorizationError("Requested device is outside authorized site scope.")
    return resolved_id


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
    building_id = getattr(args, "building_id", None)
    room_id = getattr(args, "room_id", None)
    effective_site_ids = _enforce_site_scope(
        conn,
        auth,
        building_id=building_id,
        room_id=room_id,
        statement_timeout_ms=timeout_ms,
    )

    if spec.tool_id == "ops.get_building_status":
        ov = dict(
            queries.fetch_overview(
                conn,
                tenant_id=tid,
                site_ids=effective_site_ids,
                building_id=building_id,
                reference_time=ref,
                freshness_threshold_seconds=args.freshness_threshold_seconds,  # type: ignore[attr-defined]
                include_quarantine=can_see_unattributed_q,
                include_unattributed_quarantine=(can_see_unattributed_q and effective_site_ids is None),
                statement_timeout_ms=timeout_ms,
            )
        )
        # Defense-in-depth: redact both quarantine payload and quarantine insights for non-data_eng roles.
        if not can_see_unattributed_q:
            ov["quarantine"] = {"redacted_for_role": True}
            if "insights" in ov and isinstance(ov["insights"], list):
                ov["insights"] = [
                    ins
                    for ins in ov["insights"]
                    if ins.get("id") != "quarantine-incidents"
                ]
        fleet = ov["fleet"]
        silent = fleet["stale"] + fleet["never_seen"] + fleet["clock_anomaly"]
        occ_pct = _fmt_num(ov["occupancy"].get("occupancy_rate_pct"), "%")
        return ToolExecutionResult(
            tool_id=spec.tool_id,
            domain=spec.domain,
            data_source=spec.data_source,
            summary=(
                f"{fleet['fresh']} of {fleet['total']} devices are reporting normally "
                f"({_fmt_num(fleet.get('reporting_pct'), '%')}); {silent} device(s) are not reporting "
                f"({fleet['stale']} stale, {fleet['never_seen']} never_seen, {fleet['clock_anomaly']} clock_anomaly)."
            ),
            evidence=(
                ToolEvidenceItem(
                    label="Fleet Reporting",
                    value=f"{fleet['fresh']}/{fleet['total']} ({_fmt_num(fleet.get('reporting_pct'), '%')})",
                    tool_id=spec.tool_id,
                ),
                ToolEvidenceItem(
                    label="Campus Feeder Power",
                    value=_fmt_num(ov["energy"].get("feeder_power_w"), " W"),
                    tool_id=spec.tool_id,
                ),
                ToolEvidenceItem(
                    label="Space Occupancy",
                    value=f"{ov['occupancy']['occupied_rooms']}/{ov['occupancy']['monitored_rooms']} rooms ({occ_pct})",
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
            site_ids=effective_site_ids,
            building_id=building_id,
            hours=args.hours,  # type: ignore[attr-defined]
            reference_time=ref,
            freshness_threshold_seconds=args.freshness_threshold_seconds,  # type: ignore[attr-defined]
            include_quarantine=can_see_unattributed_q,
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
        if decisions:
            top = decisions[0]
            summary_text = (
                f"{len(decisions)} active operational issue(s) identified over the last {args.hours}h. "  # type: ignore[attr-defined]
                f"Highest priority ({top['severity']}): {top['title']} — {top['evidence']}"
            )
        else:
            summary_text = (
                f"0 active operational issues or alerts identified over the last {args.hours}h. "  # type: ignore[attr-defined]
                "If you are investigating a specific alert or device, select it in Actions or Devices & Handover."
            )
        return ToolExecutionResult(
            tool_id=spec.tool_id,
            domain=spec.domain,
            data_source=spec.data_source,
            summary=summary_text,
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
            site_ids=effective_site_ids,
            building_id=building_id,
            max_rows=spec.max_rows,
            statement_timeout_ms=timeout_ms,
        )
        avg_t = _fmt_num(eh.get("avg_temp_c"), "°C")
        max_t = _fmt_num(eh.get("max_temp_c"), "°C")
        duty = _fmt_num(eh.get("hvac_cooling_duty_pct"), "%")
        lims = ["Backed by simulated POC telemetry only."]
        if eh.get("truncated"):
            lims.append(f"Telemetry query was truncated at the {spec.max_rows}-row SQL safety limit.")
        return ToolExecutionResult(
            tool_id=spec.tool_id,
            domain=spec.domain,
            data_source=spec.data_source,
            summary=(
                f"Average temperature is {avg_t} (max {max_t}), "
                f"HVAC cooling duty is {duty}, and "
                f"{eh['server_temp_exceedances']} server-room sample(s) exceeded 22.0°C."
            ),
            evidence=(
                ToolEvidenceItem(
                    label="Temperature Avg / Max",
                    value=f"{avg_t} / {max_t}",
                    tool_id=spec.tool_id,
                ),
                ToolEvidenceItem(
                    label="HVAC Cooling Duty",
                    value=duty,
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
            limitations=tuple(lims),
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
            site_ids=effective_site_ids,
            building_id=building_id,
            max_rows=spec.max_rows,
            statement_timeout_ms=timeout_ms,
        )
        occ_rate = _fmt_num(oc.get("deduplicated_occupancy_rate_pct"), "%")
        lims = ["Backed by simulated POC telemetry only."]
        if oc.get("truncated"):
            lims.append(f"Telemetry query was truncated at the {spec.max_rows}-row SQL safety limit.")
        return ToolExecutionResult(
            tool_id=spec.tool_id,
            domain=spec.domain,
            data_source=spec.data_source,
            summary=(
                f"Room-deduplicated occupancy rate is {occ_rate} "
                f"({oc['room_buckets_occupied']}/{oc['room_buckets_observed']} room-buckets occupied) "
                f"with {oc['total_downtime_gaps']} telemetry downtime gap(s)."
            ),
            evidence=(
                ToolEvidenceItem(
                    label="Deduplicated Occupancy Rate",
                    value=occ_rate,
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
            limitations=tuple(lims),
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
            site_ids=effective_site_ids,
            building_id=building_id,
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
        resolved_device_id = _resolve_authorized_device_id(
            conn,
            auth,
            device_id=args.device_id,  # type: ignore[attr-defined]
            device_code=args.device_code,  # type: ignore[attr-defined]
            statement_timeout_ms=timeout_ms,
        )
        res = ops_center.fetch_device_troubleshooting(
            conn,
            tenant_id=tid,
            device_id=resolved_device_id,
            site_ids=effective_site_ids,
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
            site_ids=effective_site_ids,
            building_id=building_id,
            hours=args.hours,  # type: ignore[attr-defined]
            reference_time=ref,
            freshness_threshold_seconds=args.freshness_threshold_seconds,  # type: ignore[attr-defined]
            include_quarantine=can_see_unattributed_q,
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
            site_ids=effective_site_ids,
            building_id=building_id,
            max_rows=spec.max_rows,
            statement_timeout_ms=timeout_ms,
        )
        eu = en["end_use"]
        hvac_avg = _fmt_num(eu.get("hvac_avg_power_w"), " W")
        hvac_peak = _fmt_num(eu.get("hvac_peak_power_w"), " W")
        light_avg = _fmt_num(eu.get("lighting_avg_power_w"), " W")
        light_peak = _fmt_num(eu.get("lighting_peak_power_w"), " W")
        lims = ["Feeder meters and HVAC/lighting end-use loads are kept separate to prevent double-counting."]
        if en.get("truncated"):
            lims.append(f"Telemetry query was truncated at the {spec.max_rows}-row SQL safety limit.")
        return ToolExecutionResult(
            tool_id=spec.tool_id,
            domain=spec.domain,
            data_source=spec.data_source,
            summary=(
                f"Reset-safe feeder energy totaled {en['total_feeder_energy_kwh']} kWh across "
                f"{len(en['meters'])} meter(s) ({en['total_counter_resets']} reset(s) handled). "
                f"Separate end-use averages: HVAC {hvac_avg}, Lighting {light_avg}."
            ),
            evidence=(
                ToolEvidenceItem(
                    label="Feeder Energy (Reset-Safe)",
                    value=f"{en['total_feeder_energy_kwh']} kWh",
                    tool_id=spec.tool_id,
                ),
                ToolEvidenceItem(
                    label="HVAC Avg / Peak",
                    value=f"{hvac_avg} / {hvac_peak}",
                    tool_id=spec.tool_id,
                ),
                ToolEvidenceItem(
                    label="Lighting Avg / Peak",
                    value=f"{light_avg} / {light_peak}",
                    tool_id=spec.tool_id,
                ),
            ),
            unknowns=(
                "Financial utility cost is unknown (tariffs not configured).",
                "Multi-room operational attribution awaits DEC-SW-06.",
            ),
            limitations=tuple(lims),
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
            site_ids=effective_site_ids,
            building_id=building_id,
            hours=args.hours,  # type: ignore[attr-defined]
            reference_time=ref,
            freshness_threshold_seconds=args.freshness_threshold_seconds,  # type: ignore[attr-defined]
            include_quarantine=can_see_unattributed_q,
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
            site_ids=effective_site_ids,
            building_id=building_id,
            hours=args.hours,  # type: ignore[attr-defined]
            reference_time=ref,
            statement_timeout_ms=timeout_ms,
        )
        series = tr["series"]
        latest_pt = series[-1] if series else None
        latest_feeder = _fmt_num(latest_pt.get("feeder_power_w"), " W") if latest_pt else "Unavailable"
        lims = ["Capped at 5,000 raw readings per trend request."]
        if tr.get("truncated"):
            lims.append("Trend query reached the 5,000-row cap and was truncated.")
        return ToolExecutionResult(
            tool_id=spec.tool_id,
            domain=spec.domain,
            data_source=spec.data_source,
            summary=(
                f"Retrieved {len(series)} trend bucket(s) over {args.hours}h "  # type: ignore[attr-defined]
                f"(latest feeder load: {latest_feeder})."
                if latest_pt
                else f"No trend buckets available in the last {args.hours}h."  # type: ignore[attr-defined]
            ),
            evidence=(
                ToolEvidenceItem(label="Buckets Returned", value=str(len(series)), tool_id=spec.tool_id),
                ToolEvidenceItem(
                    label="Latest Feeder Load",
                    value=latest_feeder,
                    tool_id=spec.tool_id,
                ),
            ),
            unknowns=("Weather normalization is unavailable (no outdoor temperature source).",),
            limitations=tuple(lims),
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
            site_ids=effective_site_ids,
            building_id=building_id,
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
            site_ids=effective_site_ids,
            window_hours=args.hours,  # type: ignore[attr-defined]
            reference_time=ref,
            freshness_threshold_seconds=args.freshness_threshold_seconds,  # type: ignore[attr-defined]
            statement_timeout_ms=timeout_ms,
        )
        acc_str = _fmt_num(ih.acceptance_rate_pct, "%")
        rej_str = _fmt_num(ih.rejection_rate_pct, "%")
        p50_str = _fmt_num(ih.p50_lag_seconds, "s")
        p95_str = _fmt_num(ih.p95_lag_seconds, "s")
        max_str = _fmt_num(ih.max_lag_seconds, "s")
        lims = ["Restricted to data_eng role due to quarantine visibility."]
        if effective_site_ids is not None:
            lims.append(
                "Site-restricted scope: unattributed quarantine payloads (device_id IS NULL) "
                "are excluded because their site cannot be reliably established."
            )
        return ToolExecutionResult(
            tool_id=spec.tool_id,
            domain=spec.domain,
            data_source=spec.data_source,
            summary=(
                f"Pipeline acceptance rate is {acc_str} "
                f"({ih.persisted_telemetry_count} persisted, {ih.tenant_or_unattributed_quarantined_count} quarantined); "
                f"ingestion lag p50={p50_str}, p95={p95_str}."
            ),
            evidence=(
                ToolEvidenceItem(
                    label="Acceptance / Rejection",
                    value=f"{acc_str} / {rej_str}",
                    tool_id=spec.tool_id,
                ),
                ToolEvidenceItem(
                    label="Lag p50 / p95 / max",
                    value=f"{p50_str} / {p95_str} / {max_str}",
                    tool_id=spec.tool_id,
                ),
                ToolEvidenceItem(
                    label="Quarantined Payloads",
                    value=str(ih.tenant_or_unattributed_quarantined_count),
                    tool_id=spec.tool_id,
                ),
            ),
            unknowns=(
                "Originating device/tenant/site is unknown for malformed payloads stored with device_id IS NULL.",
            ),
            limitations=tuple(lims),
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
            site_ids=effective_site_ids,
            building_id=building_id,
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
