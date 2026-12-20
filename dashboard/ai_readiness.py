"""AI Readiness Layer: Categorized Business Question Catalog & Read-Only Agent Tool Contracts.

Prepares structured, tenant-scoped, read-only analytics tool contracts for the future
Building Intelligence Agent while allowing immediate deterministic preview execution
against the disposable demo database (zero LLM calls, zero fabricated metrics, zero
predictive hardware failure claims).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import psycopg

from analytics.readings import DEFAULT_FRESHNESS_SECONDS, DEFAULT_STATEMENT_TIMEOUT_MS
from dashboard import bi_intelligence, queries


AI_CONTRACT_VERSION = "1.0-draft"

CAPABILITY_BOUNDARIES: list[dict[str, Any]] = [
    {
        "capability": "Deterministic Operational Analytics & Rule-Based Insights",
        "status": "available_now",
        "basis": "Read-only TimescaleDB SQL + deterministic Python rules",
        "limitation": "Backed by simulated POC telemetry only; no live Software Backend or tariff pricing.",
    },
    {
        "capability": "Short-Horizon Energy Load Forecasting (AI-001 Primary Candidate)",
        "status": "offline_scaffold_pending_approval",
        "basis": "ai/dataset.py, ai/features.py, ai/baselines.py (Persistence, Seasonal Naive, Ridge)",
        "limitation": "Pending academic/team approval (DEC-AI-01..08); zero live inference exposed.",
    },
    {
        "capability": "Contextual Telemetry Anomaly Detection (SIM-012 Alternative Candidate)",
        "status": "offline_scaffold_pending_approval",
        "basis": "ai/anomalies.py (seeded ground-truth manifest + causal rolling z-score / MAD baselines)",
        "limitation": (
            "Evaluated only on seeded synthetic anomalies; distinct from hardware failure prediction. "
            "Pending DEC-AI-01..08."
        ),
    },
    {
        "capability": "Predictive Hardware Failure / Maintenance (AI-006)",
        "status": "explicitly_excluded",
        "basis": "None — no hardware failure, breakdown, or maintenance ground-truth labels exist",
        "limitation": "Cannot be claimed or approximated from anomaly detection or simulated POC data.",
    },
]

AGENT_TOOL_CONTRACTS: list[dict[str, Any]] = [
    {
        "tool_name": "get_executive_overview",
        "contract_version": AI_CONTRACT_VERSION,
        "read_only": True,
        "mutation_allowed": False,
        "tenant_scoped": True,
        "statement_timeout_enforced": True,
        "backing_module": "dashboard.queries.fetch_overview",
        "http_preview_route": "/api/demo/overview",
        "description": "Retrieve tenant-scoped fleet health, feeder/end-use power, climate, occupancy, and rule-based insights.",
        "parameters_schema": {
            "building_id": {"type": "uuid", "required": False},
            "device_type": {"type": "enum", "required": False},
            "freshness_threshold_seconds": {"type": "number", "default": 30.0, "min": 1, "max": 86400},
        },
    },
    {
        "tool_name": "get_business_impact_decisions",
        "contract_version": AI_CONTRACT_VERSION,
        "read_only": True,
        "mutation_allowed": False,
        "tenant_scoped": True,
        "statement_timeout_enforced": True,
        "backing_module": "dashboard.bi_intelligence.fetch_business_impact",
        "http_preview_route": "/api/demo/business-impact",
        "description": "Retrieve weighted operational readiness score, prioritized operational decisions, unoccupied waste, and thermal risks.",
        "parameters_schema": {
            "building_id": {"type": "uuid", "required": False},
            "hours": {"type": "integer", "default": 2, "min": 1, "max": 24},
            "freshness_threshold_seconds": {"type": "number", "default": 30.0},
        },
    },
    {
        "tool_name": "get_energy_intelligence",
        "contract_version": AI_CONTRACT_VERSION,
        "read_only": True,
        "mutation_allowed": False,
        "tenant_scoped": True,
        "statement_timeout_enforced": True,
        "backing_module": "analytics.domain_metrics.query_energy_analytics",
        "http_preview_route": "/api/demo/analytics",
        "description": "Retrieve reset-safe cumulative kWh deltas, feeder meter power, and separated HVAC/lighting end-use loads.",
        "parameters_schema": {
            "building_id": {"type": "uuid", "required": False},
            "hours": {"type": "integer", "default": 2, "min": 1, "max": 24},
        },
    },
    {
        "tool_name": "get_environment_and_hvac_posture",
        "contract_version": AI_CONTRACT_VERSION,
        "read_only": True,
        "mutation_allowed": False,
        "tenant_scoped": True,
        "statement_timeout_enforced": True,
        "backing_module": "analytics.domain_metrics.query_environment_hvac_analytics",
        "http_preview_route": "/api/demo/analytics",
        "description": "Retrieve temperature min/avg/max, humidity, unratified air quality, server-room exceedances, and HVAC cooling duty %.",
        "parameters_schema": {
            "building_id": {"type": "uuid", "required": False},
            "hours": {"type": "integer", "default": 2, "min": 1, "max": 24},
        },
    },
    {
        "tool_name": "get_occupancy_and_coverage",
        "contract_version": AI_CONTRACT_VERSION,
        "read_only": True,
        "mutation_allowed": False,
        "tenant_scoped": True,
        "statement_timeout_enforced": True,
        "backing_module": "analytics.domain_metrics.query_occupancy_and_coverage",
        "http_preview_route": "/api/demo/analytics",
        "description": "Retrieve room-deduplicated occupancy utilization, per-device reporting coverage ratios, and downtime gaps.",
        "parameters_schema": {
            "building_id": {"type": "uuid", "required": False},
            "hours": {"type": "integer", "default": 2, "min": 1, "max": 24},
        },
    },
    {
        "tool_name": "get_ingestion_health_and_quality",
        "contract_version": AI_CONTRACT_VERSION,
        "read_only": True,
        "mutation_allowed": False,
        "tenant_scoped": True,
        "statement_timeout_enforced": True,
        "backing_module": "analytics.metrics.query_ingestion_health",
        "http_preview_route": "/api/demo/analytics",
        "description": "Retrieve tenant-scoped acceptance/rejection rates, p50/p95/max ingestion lag, clock anomalies, and quarantine breakdown.",
        "parameters_schema": {
            "hours": {"type": "integer", "default": 2, "min": 1, "max": 24},
        },
    },
    {
        "tool_name": "list_device_fleet_readings",
        "contract_version": AI_CONTRACT_VERSION,
        "read_only": True,
        "mutation_allowed": False,
        "tenant_scoped": True,
        "statement_timeout_enforced": True,
        "backing_module": "dashboard.queries.fetch_devices",
        "http_preview_route": "/api/demo/devices",
        "description": "List filterable, searchable latest device readings with event-time freshness classification (DEC-DE-05).",
        "parameters_schema": {
            "building_id": {"type": "uuid", "required": False},
            "room_id": {"type": "uuid", "required": False},
            "device_type": {"type": "enum", "required": False},
            "freshness": {"type": "enum", "required": False},
            "search": {"type": "string", "required": False, "max_length": 100},
        },
    },
]

BUSINESS_QUESTION_CATALOG: list[dict[str, Any]] = [
    {
        "id": "exec-readiness-posture",
        "category": "Executive & Portfolio",
        "persona": "Executive",
        "question": "What is our overall campus operational readiness right now and which decisions need immediate attention?",
        "business_decision_supported": "Prioritize daily facilities interventions across thermal safety, energy waste, and telemetry coverage.",
        "mapped_tool": "get_business_impact_decisions",
        "evidence_sources": ["public.devices", "public.device_state", "public.telemetry", "public.telemetry_quarantine"],
        "ai_status": "Deterministic read-only analytics available today (non-AI)",
    },
    {
        "id": "energy-unoccupied-waste",
        "category": "Energy Intelligence",
        "persona": "Energy Manager",
        "question": "Which unoccupied rooms are still drawing significant HVAC or lighting power right now?",
        "business_decision_supported": "Tighten occupancy-linked HVAC setbacks and lighting auto-off schedules without impacting occupants.",
        "mapped_tool": "get_business_impact_decisions",
        "evidence_sources": ["public.device_state", "public.rooms"],
        "ai_status": "Deterministic read-only analytics available today (non-AI)",
    },
    {
        "id": "energy-feeder-vs-enduse",
        "category": "Energy Intelligence",
        "persona": "Energy Manager",
        "question": "How much reset-safe feeder energy (kWh) was consumed in this window, and how do HVAC and lighting loads compare?",
        "business_decision_supported": "Track feeder demand separately from HVAC/lighting sub-loads without double-counting.",
        "mapped_tool": "get_energy_intelligence",
        "evidence_sources": ["public.telemetry", "public.devices", "public.rooms"],
        "ai_status": "Deterministic read-only analytics available today (non-AI); forecasting scaffold pending DEC-AI-01..08",
    },
    {
        "id": "asset-stale-and-gaps",
        "category": "Asset Health",
        "persona": "Facility Ops",
        "question": "Which device categories have stale, never-seen, or gapped telemetry that require field inspection?",
        "business_decision_supported": "Dispatch technicians to restore blind spots in building instrumentation (not predictive failure).",
        "mapped_tool": "get_business_impact_decisions",
        "evidence_sources": ["public.device_state", "public.telemetry"],
        "ai_status": "Deterministic freshness & gap tracking (predictive failure explicitly excluded)",
    },
    {
        "id": "env-server-thermal",
        "category": "Indoor Environment",
        "persona": "Facility Ops",
        "question": "Are any server rooms exceeding the 22.0°C thermal threshold or running high HVAC cooling duty cycles?",
        "business_decision_supported": "Prevent thermal excursions in critical IT infrastructure rooms.",
        "mapped_tool": "get_environment_and_hvac_posture",
        "evidence_sources": ["public.telemetry", "public.rooms"],
        "ai_status": "Deterministic read-only analytics available today (non-AI)",
    },
    {
        "id": "occ-space-utilization",
        "category": "Occupancy Intelligence",
        "persona": "Workplace Ops",
        "question": "What is our room-deduplicated occupancy rate across monitored spaces over the selected window?",
        "business_decision_supported": "Align space conditioning and room scheduling with actual room-level occupancy.",
        "mapped_tool": "get_occupancy_and_coverage",
        "evidence_sources": ["public.telemetry", "public.rooms"],
        "ai_status": "Deterministic read-only analytics available today (non-AI)",
    },
    {
        "id": "dq-quarantine-trust",
        "category": "Data Quality & Reliability",
        "persona": "Data Engineer",
        "question": "Can we trust today's analytics—what are the acceptance rate, ingestion lag percentiles, and quarantine causes?",
        "business_decision_supported": "Verify telemetry pipeline integrity before executive reporting or downstream AI training.",
        "mapped_tool": "get_ingestion_health_and_quality",
        "evidence_sources": ["public.telemetry", "public.event_deduplication", "public.telemetry_quarantine"],
        "ai_status": "Deterministic read-only pipeline observability (non-AI)",
    },
    {
        "id": "ai-anomaly-vs-predictive",
        "category": "AI Readiness & Governance",
        "persona": "Executive",
        "question": "Which AI capabilities are prepared offline versus explicitly excluded due to missing fault labels?",
        "business_decision_supported": "Maintain truthful academic and stakeholder governance over AI scope and limitations.",
        "mapped_tool": "get_business_impact_decisions",
        "evidence_sources": ["ai/baselines.py", "ai/anomalies.py", "docs/ai-objective-and-evaluation-plan.md"],
        "ai_status": "Governance boundary summary (PENDING DEC-AI-01..08)",
    },
]

_QUESTIONS_BY_ID = {q["id"]: q for q in BUSINESS_QUESTION_CATALOG}


def get_ai_readiness_catalog() -> dict[str, Any]:
    """Return the categorized business question catalog, tool contracts, and boundaries."""
    categories = sorted({q["category"] for q in BUSINESS_QUESTION_CATALOG})
    return {
        "contract_version": AI_CONTRACT_VERSION,
        "agent_live_llm_enabled": False,
        "categories": categories,
        "questions": BUSINESS_QUESTION_CATALOG,
        "tool_contracts": AGENT_TOOL_CONTRACTS,
        "capability_boundaries": CAPABILITY_BOUNDARIES,
        "provenance": queries.DEMO_PROVENANCE,
    }


def execute_catalog_preview(
    conn: psycopg.Connection,
    *,
    question_id: str,
    tenant_id: UUID,
    building_id: UUID | None = None,
    hours: int = 2,
    reference_time: datetime | None = None,
    freshness_threshold_seconds: float = DEFAULT_FRESHNESS_SECONDS,
    statement_timeout_ms: int = DEFAULT_STATEMENT_TIMEOUT_MS,
) -> dict[str, Any]:
    """Execute the deterministic read-only tool backing a catalog question."""
    item = _QUESTIONS_BY_ID.get(question_id)
    if item is None:
        raise ValueError(f"Unknown catalog question_id '{question_id}'")

    ref_time = (
        reference_time.astimezone(UTC)
        if reference_time is not None
        else datetime.now(UTC)
    )
    impact = bi_intelligence.fetch_business_impact(
        conn,
        tenant_id=tenant_id,
        building_id=building_id,
        hours=hours,
        reference_time=ref_time,
        freshness_threshold_seconds=freshness_threshold_seconds,
        statement_timeout_ms=statement_timeout_ms,
    )

    evidence: list[dict[str, Any]] = []
    actions: list[str] = []
    limitations: list[str] = [
        "Backed by simulated POC telemetry in the isolated demo database.",
        bi_intelligence.NO_FINANCIAL_ESTIMATE_NOTE,
    ]

    if question_id == "exec-readiness-posture":
        r = impact["readiness"]
        summary = (
            f"Campus operational readiness score is {r['score']}/100 ({r['band']}). "
            f"{len(impact['decisions'])} active operational decision(s) require attention."
        )
        evidence = [
            {"label": "Readiness Score", "value": f"{r['score']} / 100"},
            {"label": "Fleet Reporting", "value": f"{r['components']['fleet_reporting_pct']}%"},
            {"label": "Data Acceptance", "value": f"{r['components']['data_acceptance_pct']}%"},
            {"label": "Active Decisions", "value": str(len(impact["decisions"]))},
        ]
        actions = [d["recommended_action"] for d in impact["decisions"][:3]] or [
            "No urgent interventions triggered; continue routine monitoring."
        ]
    elif question_id == "energy-unoccupied-waste":
        ws = impact["waste_summary"]
        summary = (
            f"Detected {ws['affected_rooms_count']} unoccupied room(s) drawing "
            f"{ws['total_avoidable_load_w']} W of active HVAC/lighting load."
        )
        evidence = [
            {
                "label": f"{room['room_name']} ({room['building_name']})",
                "value": f"{room['total_avoidable_load_w']} W (HVAC {room['hvac_power_w']} W · Lighting {room['lighting_power_w']} W)",
            }
            for room in ws["rooms"][:5]
        ] or [{"label": "Unoccupied Waste", "value": "0 rooms currently flagged"}]
        actions = [
            "Apply occupancy-driven HVAC temperature setback and lighting auto-off timers in flagged rooms.",
            "Verify occupancy sensor placement in spaces showing sustained unoccupied load.",
        ]
    elif question_id == "energy-feeder-vs-enduse":
        en = impact["energy"]
        end_use = en["end_use"]
        summary = (
            f"Reset-safe feeder energy totaled {en['total_feeder_energy_kwh']} kWh across "
            f"{len(en['meters'])} meter(s) ({en['total_counter_resets']} counter reset(s) handled). "
            f"Average HVAC load: {end_use['hvac_avg_power_w']} W; Lighting: {end_use['lighting_avg_power_w']} W."
        )
        evidence = [
            {"label": "Feeder Energy (Reset-Safe)", "value": f"{en['total_feeder_energy_kwh']} kWh"},
            {"label": "Counter Resets Handled", "value": str(en["total_counter_resets"])},
            {"label": "HVAC Avg / Peak", "value": f"{end_use['hvac_avg_power_w']} W / {end_use['hvac_peak_power_w']} W"},
            {"label": "Lighting Avg / Peak", "value": f"{end_use['lighting_avg_power_w']} W / {end_use['lighting_peak_power_w']} W"},
        ]
        actions = [
            "Keep feeder meter totals separate from HVAC/lighting end-use meters to prevent double-counting.",
            "Review top-consuming meters in Energy Intelligence for off-hours load reduction.",
        ]
    elif question_id == "asset-stale-and-gaps":
        ah = impact["asset_health"]
        degraded = [
            t for t in ah["by_device_type"] if (t["stale"] > 0 or t["never_seen"] > 0 or t["clock_anomaly"] > 0)
        ]
        summary = (
            f"{len(degraded)} device category(ies) have stale, never-seen, or clock-anomaly devices; "
            f"{ah['total_downtime_gaps']} telemetry gap(s) detected in the last {hours}h."
        )
        evidence = [
            {
                "label": t["device_type"],
                "value": f"{t['fresh']}/{t['total']} fresh ({t['availability_pct']}%) · {t['stale']} stale · {t['never_seen']} never seen",
            }
            for t in ah["by_device_type"]
        ]
        actions = [
            "Inspect stale and never-seen devices in Asset Health for power or broker connectivity issues.",
            "Do not treat telemetry gaps as predictive hardware failure; no fault labels exist in POC data.",
        ]
        limitations.append(bi_intelligence.PREDICTIVE_MAINTENANCE_BOUNDARY)
    elif question_id == "env-server-thermal":
        th = impact["thermal_summary"]
        eh = impact["environment_hvac"]
        summary = (
            f"{th['server_exceedance_count']} of {th['server_rooms_total']} server room(s) currently "
            f"exceed 22.0°C. Campus average temperature is {eh['avg_temp_c']}°C with "
            f"{eh['hvac_cooling_duty_pct']}% HVAC cooling duty."
        )
        evidence = [
            {"label": "Campus Avg / Max Temp", "value": f"{eh['avg_temp_c']}°C / {eh['max_temp_c']}°C"},
            {"label": "Server Room Exceedances", "value": f"{th['server_exceedance_count']} / {th['server_rooms_total']}"},
            {"label": "HVAC Cooling Duty", "value": f"{eh['hvac_cooling_duty_pct']}%"},
            {"label": "Air Quality Unit", "value": eh["air_quality_unit"]},
        ]
        actions = [
            "Verify cooling setpoints and airflow in any server room above 22.0°C.",
            "Do not interpret air_quality values as calibrated ppm until unit ratification (DEC-DE-06).",
        ]
    elif question_id == "occ-space-utilization":
        oc = impact["occupancy_coverage"]
        summary = (
            f"Room-deduplicated occupancy utilization is {oc['deduplicated_occupancy_rate_pct']}% "
            f"({oc['room_buckets_occupied']}/{oc['room_buckets_observed']} room-buckets occupied "
            f"over {hours}h)."
        )
        evidence = [
            {"label": "Deduplicated Occupancy Rate", "value": f"{oc['deduplicated_occupancy_rate_pct']}%"},
            {"label": "Occupied / Observed Room-Buckets", "value": f"{oc['room_buckets_occupied']} / {oc['room_buckets_observed']}"},
            {"label": "Unoccupied Rooms With Active Load", "value": str(impact["waste_summary"]["affected_rooms_count"])},
        ]
        actions = [
            "Cross-check low-utilization rooms against active HVAC/lighting schedules to cut idle energy draw.",
        ]
    elif question_id == "dq-quarantine-trust":
        ih = impact["ingestion_health"]
        summary = (
            f"Pipeline acceptance rate is {ih['acceptance_rate_pct']}% "
            f"({ih['persisted_telemetry_count']} persisted, {ih['tenant_or_unattributed_quarantined_count']} quarantined). "
            f"Ingestion lag p50={ih['p50_lag_seconds']}s, p95={ih['p95_lag_seconds']}s."
        )
        evidence = [
            {"label": "Acceptance / Rejection Rate", "value": f"{ih['acceptance_rate_pct']}% / {ih['rejection_rate_pct']}%"},
            {"label": "Ingestion Lag (p50 / p95 / max)", "value": f"{ih['p50_lag_seconds']}s / {ih['p95_lag_seconds']}s / {ih['max_lag_seconds']}s"},
            {"label": "Negative Lag (Clock Skew)", "value": str(ih["negative_lag_count"])},
            {"label": "Quarantined Payloads", "value": str(ih["tenant_or_unattributed_quarantined_count"])},
        ]
        actions = [
            "Review top quarantine rejection reasons in Data Quality & Reliability before exporting datasets for AI.",
        ]
    else:  # ai-anomaly-vs-predictive
        summary = (
            "Two offline AI candidates are scaffolded (Energy Forecasting & SIM-012 Contextual Anomaly Detection) "
            "pending DEC-AI-01..08 approval. Predictive hardware failure is explicitly excluded."
        )
        evidence = [
            {"label": b["capability"], "value": f"{b['status']} — {b['basis']}"}
            for b in CAPABILITY_BOUNDARIES
        ]
        actions = [
            "Obtain academic/team sign-off on DEC-AI-01..08 before activating live model training or API-008 inference.",
            "Keep anomaly detection strictly distinct from predictive maintenance until real fault labels exist.",
        ]
        limitations.append(bi_intelligence.PREDICTIVE_MAINTENANCE_BOUNDARY)

    return {
        "generated_at": ref_time.isoformat(),
        "question": item,
        "tool_invoked": item["mapped_tool"],
        "execution_mode": "deterministic_read_only_sql",
        "llm_used": False,
        "answer_summary": summary,
        "evidence": evidence,
        "recommended_actions": actions,
        "limitations": limitations,
        "provenance": queries.DEMO_PROVENANCE,
    }
