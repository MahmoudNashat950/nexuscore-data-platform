"""Typed, versioned, read-only Seven-Domain Tool Registry (Increment 3.1).

Domain coverage breakdown (7 domains total):
- 4 Active Demo-Backed Domains: Operations, Devices & Building Systems, Energy, Reports & Analytics
- 1 Partial Demo-Backed Domain: Projects & Commissioning (POC provisioned inventory active; BOM/milestones stub)
- 2 Stub / Abstention-Only Domains: Customers & Service Quality, Business Performance
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel

from agent.contracts import (
    CONTRACT_VERSION,
    BuildingWindowArgs,
    CommissioningArgs,
    DeviceDetailArgs,
    DeviceListArgs,
    Domain,
    ExportPrepArgs,
    PipelineHealthArgs,
    StubEmptyArgs,
    ToolAvailability,
    TrustedAuthContext,
)


@dataclass(frozen=True)
class ToolSpec:
    tool_id: str
    domain: Domain
    availability: ToolAvailability
    description: str
    args_schema: type[BaseModel]
    required_permissions: frozenset[str]
    backing_function: str | None
    source_tables: tuple[str, ...]
    data_source: str
    max_window_days: int
    max_rows: int
    timeout_ms: int = 5000
    contract_version: str = CONTRACT_VERSION
    read_only: Literal[True] = True
    unattributed_quarantine_restricted: bool = False
    missing_source_reason: str | None = None


_DEFAULT_TOOLS: tuple[ToolSpec, ...] = (
    # ---- Domain 1: Operations (Active Demo) ----
    ToolSpec(
        tool_id="ops.get_building_status",
        domain=Domain.OPERATIONS,
        availability=ToolAvailability.ACTIVE_DEMO,
        description="Get building fleet reporting status, energy/climate/occupancy summary, and insights.",
        args_schema=BuildingWindowArgs,
        required_permissions=frozenset({"ops:read"}),
        backing_function="dashboard.queries.fetch_overview",
        source_tables=(
            "public.tenants",
            "public.sites",
            "public.buildings",
            "public.floors",
            "public.rooms",
            "public.devices",
            "public.device_state",
        ),
        data_source="timescaledb:simulated_poc",
        max_window_days=1,
        max_rows=1000,
    ),
    ToolSpec(
        tool_id="ops.list_active_actions",
        domain=Domain.OPERATIONS,
        availability=ToolAvailability.ACTIVE_DEMO,
        description="List prioritized live rule-based operational decisions with evidence and unknowns.",
        args_schema=BuildingWindowArgs,
        required_permissions=frozenset({"ops:read"}),
        backing_function="dashboard.bi_intelligence.fetch_business_impact",
        source_tables=(
            "public.devices",
            "public.device_state",
            "public.rooms",
            "public.telemetry",
            "public.event_deduplication",
        ),
        data_source="timescaledb:simulated_poc",
        max_window_days=1,
        max_rows=1000,
    ),
    ToolSpec(
        tool_id="ops.get_environment_posture",
        domain=Domain.OPERATIONS,
        availability=ToolAvailability.ACTIVE_DEMO,
        description="Get room/campus temperature, humidity, HVAC cooling duty %, and server-room exceedances.",
        args_schema=BuildingWindowArgs,
        required_permissions=frozenset({"ops:read"}),
        backing_function="analytics.domain_metrics.query_environment_hvac_analytics",
        source_tables=("public.telemetry", "public.devices", "public.rooms"),
        data_source="timescaledb:simulated_poc",
        max_window_days=1,
        max_rows=5000,
    ),
    ToolSpec(
        tool_id="ops.get_occupancy_summary",
        domain=Domain.OPERATIONS,
        availability=ToolAvailability.ACTIVE_DEMO,
        description="Get room-deduplicated occupancy utilization and telemetry coverage ratios.",
        args_schema=BuildingWindowArgs,
        required_permissions=frozenset({"ops:read"}),
        backing_function="analytics.domain_metrics.query_occupancy_and_coverage",
        source_tables=("public.telemetry", "public.devices", "public.rooms"),
        data_source="timescaledb:simulated_poc",
        max_window_days=1,
        max_rows=5000,
    ),
    # ---- Domain 2: Devices & Building Systems (Active Demo) ----
    ToolSpec(
        tool_id="devices.list_fleet_status",
        domain=Domain.DEVICES_BUILDING_SYSTEMS,
        availability=ToolAvailability.ACTIVE_DEMO,
        description="List filterable latest device readings with event-time freshness classification.",
        args_schema=DeviceListArgs,
        required_permissions=frozenset({"devices:read"}),
        backing_function="dashboard.queries.fetch_devices",
        source_tables=(
            "public.devices",
            "public.device_state",
            "public.rooms",
            "public.buildings",
            "public.floors",
        ),
        data_source="timescaledb:simulated_poc",
        max_window_days=1,
        max_rows=1000,
    ),
    ToolSpec(
        tool_id="devices.get_troubleshooting_bundle",
        domain=Domain.DEVICES_BUILDING_SYSTEMS,
        availability=ToolAvailability.ACTIVE_DEMO,
        description="Get 24h device troubleshooting facts, anomalies, unknowns, gaps, and device-attributed quarantine.",
        args_schema=DeviceDetailArgs,
        required_permissions=frozenset({"devices:read"}),
        backing_function="dashboard.ops_center.fetch_device_troubleshooting",
        source_tables=(
            "public.devices",
            "public.device_state",
            "public.rooms",
            "public.buildings",
            "public.floors",
            "public.telemetry",
            "public.telemetry_quarantine",
        ),
        data_source="timescaledb:simulated_poc",
        max_window_days=1,
        max_rows=2000,
    ),
    ToolSpec(
        tool_id="devices.get_category_availability",
        domain=Domain.DEVICES_BUILDING_SYSTEMS,
        availability=ToolAvailability.ACTIVE_DEMO,
        description="Get per-device-type reporting availability and downtime gap totals.",
        args_schema=BuildingWindowArgs,
        required_permissions=frozenset({"devices:read"}),
        backing_function="dashboard.bi_intelligence.fetch_business_impact",
        source_tables=("public.devices", "public.device_state", "public.telemetry", "public.rooms"),
        data_source="timescaledb:simulated_poc",
        max_window_days=1,
        max_rows=1000,
    ),
    # ---- Domain 3: Energy (Active Demo; no utility tariffs) ----
    ToolSpec(
        tool_id="energy.get_consumption_summary",
        domain=Domain.ENERGY,
        availability=ToolAvailability.ACTIVE_DEMO,
        description="Get reset-safe feeder energy (kWh) and separated HVAC/lighting end-use loads.",
        args_schema=BuildingWindowArgs,
        required_permissions=frozenset({"energy:read"}),
        backing_function="analytics.domain_metrics.query_energy_analytics",
        source_tables=("public.telemetry", "public.devices", "public.rooms"),
        data_source="timescaledb:simulated_poc",
        max_window_days=1,
        max_rows=5000,
    ),
    ToolSpec(
        tool_id="energy.get_unoccupied_waste",
        domain=Domain.ENERGY,
        availability=ToolAvailability.ACTIVE_DEMO,
        description="Identify empty rooms currently drawing active HVAC or lighting power (no tariff cost estimate).",
        args_schema=BuildingWindowArgs,
        required_permissions=frozenset({"energy:read"}),
        backing_function="dashboard.bi_intelligence.fetch_business_impact",
        source_tables=("public.devices", "public.device_state", "public.rooms"),
        data_source="timescaledb:simulated_poc",
        max_window_days=1,
        max_rows=1000,
    ),
    ToolSpec(
        tool_id="energy.get_load_trend",
        domain=Domain.ENERGY,
        availability=ToolAvailability.ACTIVE_DEMO,
        description="Get per-device averaged historical power load trend buckets.",
        args_schema=BuildingWindowArgs,
        required_permissions=frozenset({"energy:read"}),
        backing_function="dashboard.queries.fetch_trends",
        source_tables=("public.telemetry", "public.devices", "public.rooms"),
        data_source="timescaledb:simulated_poc",
        max_window_days=1,
        max_rows=5000,
    ),
    # ---- Domain 4: Customers & Service Quality (Stub / Abstention-Only) ----
    ToolSpec(
        tool_id="customers.get_sla_posture",
        domain=Domain.CUSTOMERS_SERVICE_QUALITY,
        availability=ToolAvailability.UNAVAILABLE_MISSING_SOURCE,
        description="Customer SLA uptime compliance across accounts (unavailable: no CRM/SLA source).",
        args_schema=StubEmptyArgs,
        required_permissions=frozenset({"customers:read"}),
        backing_function=None,
        source_tables=(),
        data_source="unavailable:crm_sla_register",
        max_window_days=90,
        max_rows=500,
        missing_source_reason="No CRM account registry or customer SLA contract data source is connected.",
    ),
    ToolSpec(
        tool_id="customers.list_open_tickets",
        domain=Domain.CUSTOMERS_SERVICE_QUALITY,
        availability=ToolAvailability.UNAVAILABLE_MISSING_SOURCE,
        description="Open customer support tickets and MTTR metrics (unavailable: no helpdesk source).",
        args_schema=StubEmptyArgs,
        required_permissions=frozenset({"customers:read"}),
        backing_function=None,
        source_tables=(),
        data_source="unavailable:helpdesk_ticketing",
        max_window_days=90,
        max_rows=500,
        missing_source_reason="No helpdesk or customer support ticketing integration is connected.",
    ),
    # ---- Domain 5: Projects & Commissioning (Partial: POC active, milestones stub) ----
    ToolSpec(
        tool_id="projects.get_commissioning_readiness",
        domain=Domain.PROJECTS_COMMISSIONING,
        availability=ToolAvailability.ACTIVE_DEMO,
        description="Compare provisioned vs reporting devices by building, floor, and room (simulated POC inventory).",
        args_schema=CommissioningArgs,
        required_permissions=frozenset({"projects:read"}),
        backing_function="dashboard.ops_center.fetch_commissioning_readiness",
        source_tables=("public.devices", "public.device_state", "public.buildings", "public.floors", "public.rooms"),
        data_source="timescaledb:simulated_poc",
        max_window_days=1,
        max_rows=1000,
    ),
    ToolSpec(
        tool_id="projects.get_milestone_status",
        domain=Domain.PROJECTS_COMMISSIONING,
        availability=ToolAvailability.UNAVAILABLE_MISSING_SOURCE,
        description="External project BOM and handover milestone schedules (unavailable: no PM/BOM source).",
        args_schema=StubEmptyArgs,
        required_permissions=frozenset({"projects:read"}),
        backing_function=None,
        source_tables=(),
        data_source="unavailable:project_bom_milestones",
        max_window_days=90,
        max_rows=500,
        missing_source_reason="No Digitalcom project management schedule or contracted BOM data source is connected.",
    ),
    # ---- Domain 6: Business Performance (Stub / Abstention-Only) ----
    ToolSpec(
        tool_id="biz.get_contract_margins",
        domain=Domain.BUSINESS_PERFORMANCE,
        availability=ToolAvailability.UNAVAILABLE_MISSING_SOURCE,
        description="Service contract revenue, project margins, and retrofit ROI (unavailable: no ERP/finance source).",
        args_schema=StubEmptyArgs,
        required_permissions=frozenset({"biz:read"}),
        backing_function=None,
        source_tables=(),
        data_source="unavailable:erp_finance_billing",
        max_window_days=90,
        max_rows=500,
        missing_source_reason="No ERP, billing, financial accounting, or utility tariff data source is connected.",
    ),
    # ---- Domain 7: Reports & Analytics (Active Demo; quarantine restricted to data_eng) ----
    ToolSpec(
        tool_id="reports.get_pipeline_health",
        domain=Domain.REPORTS_ANALYTICS,
        availability=ToolAvailability.ACTIVE_DEMO,
        description="Get telemetry acceptance/rejection rates, p50/p95 lag, and quarantine breakdown (data_eng only).",
        args_schema=PipelineHealthArgs,
        required_permissions=frozenset({"reports:quarantine:read"}),
        backing_function="analytics.metrics.query_ingestion_health",
        source_tables=(
            "public.telemetry",
            "public.event_deduplication",
            "public.telemetry_quarantine",
            "public.devices",
            "public.device_state",
        ),
        data_source="timescaledb:simulated_poc",
        max_window_days=7,
        max_rows=1000,
        unattributed_quarantine_restricted=True,
    ),
    ToolSpec(
        tool_id="reports.prepare_bounded_export",
        domain=Domain.REPORTS_ANALYTICS,
        availability=ToolAvailability.ACTIVE_DEMO,
        description="Prepare bounded read-only CSV or JSON telemetry export (max 90d, max 5,000 rows).",
        args_schema=ExportPrepArgs,
        required_permissions=frozenset({"reports:export:read"}),
        backing_function="dashboard.ops_center.export_bounded_telemetry",
        source_tables=("public.telemetry", "public.devices", "public.rooms"),
        data_source="timescaledb:simulated_poc",
        max_window_days=90,
        max_rows=5000,
    ),
)


class ToolRegistry:
    """Immutable, typed, versioned registry of all read-only Business Agent tools."""

    def __init__(self, tools: tuple[ToolSpec, ...] = _DEFAULT_TOOLS) -> None:
        by_id: dict[str, ToolSpec] = {}
        for spec in tools:
            if spec.tool_id in by_id:
                raise ValueError(f"Duplicate tool_id in ToolRegistry: {spec.tool_id}")
            if spec.read_only is not True:
                raise ValueError(f"Tool '{spec.tool_id}' must be strictly read_only=True")
            by_id[spec.tool_id] = spec
        self._tools = by_id

    def get(self, tool_id: str) -> ToolSpec:
        spec = self._tools.get(tool_id)
        if spec is None:
            raise KeyError(f"Unknown tool_id '{tool_id}'")
        return spec

    def list_all(self) -> tuple[ToolSpec, ...]:
        return tuple(self._tools.values())

    def list_by_domain(self, domain: Domain) -> tuple[ToolSpec, ...]:
        return tuple(s for s in self._tools.values() if s.domain is domain)

    def domain_readiness_summary(self) -> dict[Domain, Literal["active", "partial", "stub"]]:
        summary: dict[Domain, Literal["active", "partial", "stub"]] = {}
        for dom in Domain:
            dom_tools = self.list_by_domain(dom)
            active = sum(
                1 for t in dom_tools if t.availability is not ToolAvailability.UNAVAILABLE_MISSING_SOURCE
            )
            if active == 0:
                summary[dom] = "stub"
            elif active == len(dom_tools):
                summary[dom] = "active"
            else:
                summary[dom] = "partial"
        return summary

    def check_access_and_availability(
        self,
        tool_id: str,
        auth: TrustedAuthContext,
    ) -> tuple[Literal["ok", "abstained_missing_data", "abstained_unauthorized"], str | None]:
        spec = self.get(tool_id)
        if not auth.has_permissions(spec.required_permissions):
            return (
                "abstained_unauthorized",
                f"Role '{auth.role.value}' is not authorized to invoke '{spec.tool_id}'.",
            )
        if not auth.has_site_scope():
            return (
                "abstained_unauthorized",
                "No authorized site scope granted for this context (fail-closed policy).",
            )
        if spec.availability is ToolAvailability.UNAVAILABLE_MISSING_SOURCE:
            return (
                "abstained_missing_data",
                spec.missing_source_reason
                or f"Required data source for '{spec.tool_id}' is not connected.",
            )
        return ("ok", None)

    def validate_args(self, tool_id: str, raw_args: dict[str, Any]) -> BaseModel:
        """Strictly validate tool arguments via Pydantic extra='forbid' (blocks scope injection)."""
        spec = self.get(tool_id)
        return spec.args_schema.model_validate(raw_args)
