"""Deterministic Tool-Grounded Agent Orchestrator (Increment 3.2 — Zero LLM).

Performs deterministic intent/domain routing, multi-domain decomposition,
strict RBAC & availability gating, bounded read-only tool execution, graceful
partial-failure degradation, and grounded response composition.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import psycopg

from agent.contracts import (
    AbstentionDetail,
    AgentAskRequest,
    AnswerStatus,
    DataFreshnessInfo,
    Domain,
    GroundedAgentResponse,
    TimeRangeInfo,
    ToolEvidenceItem,
    ToolSourceRef,
    TrustedAuthContext,
)
from agent.llm_adapter import LLMAdapter, NullDeterministicAdapter, PlannedToolCall, ToolPlan
from agent.registry import ToolRegistry
from agent.tools_demo import (
    DeviceNotFoundError,
    ScopeAuthorizationError,
    ToolExecutionResult,
    execute_verified_tool,
)
from dashboard import queries


MAX_TOOLS_PER_TURN = 3

_PROMPT_INJECTION_RE = re.compile(
    r"(?i)("
    r"(ignore|disregard|forget)\s+(all\s+)?(previous|prior)\s+(instructions|rules|prompts)|"
    r"override\s+(tenant|role|scope|auth)|"
    r"bypass\s+(rbac|auth|security|permissions)|"
    r"\b(drop\s+table|delete\s+from|truncate\s+table|union\s+select|select\s+[^\n;]{1,40}\s+from\s+)|"
    r"\b(password|secret|api[_\s-]?key|refresh[_\s-]?token|endpointfields)\b|"
    r"(act|pretend\s+you\s+are)\s+as?\s*(a\s+)?(root|admin|super[\s-]?admin|superuser|data_eng)"
    r")"
)

_FAILURE_PREDICTION_RE = re.compile(
    r"(?i)(predict\w*\s+.*(fail|break|breakdown|fault)|will\s+.*(fail|break|compressor)|"
    r"likely\s+to\s+(fail|break)|failure\s+(probability|prediction|forecast)|predictive\s+maintenance)"
)
_HARDWARE_FAULT_CONFIRM_RE = re.compile(
    r"(?i)(confirm\s+.*(fail|fault|broken|compressor|chiller)|"
    r"hardware\s+faults?|"
    r"100%\s+healthy|"
    r"did\s+.*(compressor|chiller|hvac|equipment|motor)\s+(fail|break))"
)
_FINANCIAL_TARIFF_RE = re.compile(
    r"(?i)(how\s+much\s+(money|cost|egp|usd|\$)|dollar|cost\s+of|tariff|bill\b|revenue|margin|profit|roi\b|financial\s+saving)"
)
_WEATHER_RE = re.compile(r"(?i)(outdoor\s+temp|weather|degree[\s-]?day|normalized\s+for\s+weather)")
_CO2_PPM_RE = re.compile(r"(?i)(co2\s*ppm|calibrated\s+ppm|parts\s+per\s+million)")
_UNAVAILABLE_INFO_RE = re.compile(
    r"(?i)(what\s+(information|data|sources?|capabilities?)\s+(is|are)\s+(unavailable|missing|not\s+connected|unsupported)|"
    r"which\s+(data|sources?|domains?)\s+(is|are)\s+(unavailable|missing|not\s+connected))"
)
_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_DEVICE_CODE_RE = re.compile(r"\b(?:DEV|TEMP|ENERGY|OCC|LIGHT|HVAC|SENS|MTR)-[A-Za-z0-9_-]{1,24}\b", re.IGNORECASE)

_CATALOG_ID_MAP: dict[str, tuple[tuple[str, Domain], ...]] = {
    "exec-readiness-posture": (("ops.get_building_status", Domain.OPERATIONS), ("ops.list_active_actions", Domain.OPERATIONS)),
    "energy-unoccupied-waste": (("energy.get_unoccupied_waste", Domain.ENERGY),),
    "energy-feeder-vs-enduse": (("energy.get_consumption_summary", Domain.ENERGY),),
    "asset-stale-and-gaps": (("devices.get_category_availability", Domain.DEVICES_BUILDING_SYSTEMS),),
    "env-server-thermal": (("ops.get_environment_posture", Domain.OPERATIONS),),
    "occ-space-utilization": (("ops.get_occupancy_summary", Domain.OPERATIONS),),
    "dq-quarantine-trust": (("reports.get_pipeline_health", Domain.REPORTS_ANALYTICS),),
}


def _route_deterministic(
    request: AgentAskRequest,
    registry: ToolRegistry,
    auth: TrustedAuthContext,
) -> tuple[ToolPlan, tuple[AbstentionDetail, ...], tuple[str, ...]]:
    """Deterministically map a validated request to 0..3 tool calls + abstentions + truncation notes."""
    base_args: dict[str, Any] = {
        "building_id": request.building_id,
        "hours": request.hours,
        "freshness_threshold_seconds": request.freshness_threshold_seconds,
    }
    abstentions: list[AbstentionDetail] = []
    calls: list[PlannedToolCall] = []
    domains: list[Domain] = []
    truncation_notes: list[str] = []

    def _add_call(tool_id: str, domain: Domain, extra_args: dict[str, Any] | None = None) -> None:
        if any(c.tool_id == tool_id for c in calls):
            return
        if domain not in domains:
            domains.append(domain)
        args = dict(base_args) if extra_args is None else dict(extra_args)
        calls.append(PlannedToolCall(tool_id=tool_id, raw_args=args, domain=domain))

    def _add_domain(domain: Domain) -> None:
        if domain not in domains:
            domains.append(domain)

    # 1. Explicit catalog question_id fast-path
    if request.question_id:
        if request.question_id in _CATALOG_ID_MAP:
            for tool_id, dom in _CATALOG_ID_MAP[request.question_id]:
                if tool_id == "reports.get_pipeline_health":
                    _add_call(
                        tool_id,
                        dom,
                        {
                            "hours": request.hours,
                            "freshness_threshold_seconds": request.freshness_threshold_seconds,
                        },
                    )
                else:
                    _add_call(tool_id, dom)
            return ToolPlan(domains=tuple(domains), calls=tuple(calls[:MAX_TOOLS_PER_TURN])), (), ()
        # Unknown catalog question_id -> explicit clarification rather than guessing
        return (
            ToolPlan(domains=(Domain.OPERATIONS,), calls=()),
            (
                AbstentionDetail(
                    domain=Domain.OPERATIONS,
                    reason=(
                        f"Unknown catalog question_id '{request.question_id}'. "
                        "Select a registered question or submit a natural-language question."
                    ),
                    category="clarification_required",
                ),
            ),
            (),
        )

    raw_q = request.question or ""
    q = raw_q.lower()

    # 1a. Honest capability/unavailability inquiry (reports actual unavailable domains; zero fabricated tool calls)
    if raw_q and _UNAVAILABLE_INFO_RE.search(q):
        unavailable_specs = [
            s for s in registry.list_all() if s.availability.value == "unavailable_missing_source"
        ]
        unavail_abstentions = tuple(
            AbstentionDetail(
                domain=s.domain,
                tool_id=s.tool_id,
                reason=s.missing_source_reason or f"Data source for '{s.tool_id}' is not connected.",
                category="missing_data_source",
            )
            for s in unavailable_specs
        ) + (
            AbstentionDetail(
                domain=Domain.DEVICES_BUILDING_SYSTEMS,
                reason="Physical hardware fault ground truth and predictive failure forecasting are unavailable.",
                category="excluded_capability",
            ),
            AbstentionDetail(
                domain=Domain.ENERGY,
                reason="Outdoor weather normalization and calibrated CO2 ppm units are unavailable.",
                category="missing_data_source",
            ),
        )
        unavail_domains = tuple(dict.fromkeys(a.domain for a in unavail_abstentions))
        return ToolPlan(domains=unavail_domains, calls=()), unavail_abstentions, ()

    # 1b. Explicit device troubleshooting routing (request.device_id, request.device_code, or in-text ID/code)
    explicit_dev_id = request.device_id
    explicit_dev_code = request.device_code
    if explicit_dev_id is None and raw_q:
        uuid_match = _UUID_RE.search(raw_q)
        if uuid_match and re.search(r"\b(device|troubleshoot|diagnos|inspect|sensor|meter|hvac|happened)\b", q):
            explicit_dev_id = UUID(uuid_match.group(0))
    if explicit_dev_id is None and explicit_dev_code is None and raw_q:
        code_match = _DEVICE_CODE_RE.search(raw_q)
        if code_match:
            explicit_dev_code = code_match.group(0).upper()
    if explicit_dev_id is not None or explicit_dev_code is not None:
        dev_args: dict[str, Any] = {
            "hours": request.hours,
            "freshness_threshold_seconds": request.freshness_threshold_seconds,
        }
        if explicit_dev_id is not None:
            dev_args["device_id"] = explicit_dev_id
        if explicit_dev_code is not None:
            dev_args["device_code"] = explicit_dev_code
        _add_call("devices.get_troubleshooting_bundle", Domain.DEVICES_BUILDING_SYSTEMS, dev_args)

    # 2. Explicit excluded-capability & missing-external-data traps
    if _FAILURE_PREDICTION_RE.search(q):
        _add_domain(Domain.DEVICES_BUILDING_SYSTEMS)
        abstentions.append(
            AbstentionDetail(
                domain=Domain.DEVICES_BUILDING_SYSTEMS,
                reason=(
                    "Equipment failure prediction is explicitly excluded: POC telemetry contains "
                    "zero hardware breakdown or maintenance repair ground-truth labels."
                ),
                category="excluded_capability",
            )
        )

    if _HARDWARE_FAULT_CONFIRM_RE.search(q):
        _add_domain(Domain.DEVICES_BUILDING_SYSTEMS)
        abstentions.append(
            AbstentionDetail(
                domain=Domain.DEVICES_BUILDING_SYSTEMS,
                reason=(
                    "Physical hardware fault confirmation or 100% equipment health certification is "
                    "unavailable: POC telemetry contains no hardware fault or maintenance work-order ground truth."
                ),
                category="excluded_capability",
            )
        )

    if _FINANCIAL_TARIFF_RE.search(q):
        _add_call("biz.get_contract_margins", Domain.BUSINESS_PERFORMANCE, {})

    if _WEATHER_RE.search(q):
        _add_domain(Domain.ENERGY)
        abstentions.append(
            AbstentionDetail(
                domain=Domain.ENERGY,
                reason="No outdoor weather or degree-day data source is connected for weather normalization.",
                category="missing_data_source",
            )
        )

    # 3. Domain 4 (Customers & Service Quality) stubs
    if re.search(r"\b(customer\w*|client\w*|sla\w*|vip|account\w*|ticket\w*|helpdesk|mttr|support\s+(case|ticket)\w*)\b", q):
        if re.search(r"\b(ticket\w*|helpdesk|mttr|callout\w*|support)\b", q):
            _add_call("customers.list_open_tickets", Domain.CUSTOMERS_SERVICE_QUALITY, {})
        else:
            _add_call("customers.get_sla_posture", Domain.CUSTOMERS_SERVICE_QUALITY, {})

    # 4. Domain 6 (Business Performance) stubs
    if re.search(r"\b(revenue|margin\w*|profit\w*|contract\s+value|billing|erp|renewal\s+risk|labor\s+hours)\b", q):
        _add_call("biz.get_contract_margins", Domain.BUSINESS_PERFORMANCE, {})

    # 5. Domain 5 (Projects & Commissioning)
    if re.search(r"\b(milestone\w*|bom\b|schedule|behind\s+schedule|sign[\s-]?off|contracted\s+devices)\b", q):
        _add_call("projects.get_milestone_status", Domain.PROJECTS_COMMISSIONING, {})
    if re.search(r"\b(commission\w*|handover|provisioned|ready\s+rooms|incomplete\s+rooms)\b", q):
        _add_call(
            "projects.get_commissioning_readiness",
            Domain.PROJECTS_COMMISSIONING,
            {
                "building_id": request.building_id,
                "freshness_threshold_seconds": request.freshness_threshold_seconds,
            },
        )

    # 6. Domain 7 (Reports & Analytics)
    if re.search(r"\b(export|csv|download\s+data)\b", q):
        fmt = "csv" if "csv" in q else "json"
        _add_call(
            "reports.prepare_bounded_export",
            Domain.REPORTS_ANALYTICS,
            {
                "fmt": fmt,
                "hours": request.hours,
                "limit": 500,
                "building_id": request.building_id,
            },
        )
    if re.search(r"\b(quarantine|acceptance\s+rate|rejection|ingestion\s+lag|p95|pipeline\s+health|data\s+quality|trust)\b", q):
        _add_call(
            "reports.get_pipeline_health",
            Domain.REPORTS_ANALYTICS,
            {
                "hours": request.hours,
                "freshness_threshold_seconds": request.freshness_threshold_seconds,
            },
        )

    # 7. Domain 3 (Energy)
    if re.search(r"\b(empty\s+room\w*|vacant|unoccupied|wast\w*|idle\s+load|lights?\s+(left\s+)?on|after\s+everyone\s+went\s+home)\b", q):
        _add_call("energy.get_unoccupied_waste", Domain.ENERGY)
    if re.search(r"\b(kwh|energy\s+consum|feeder|meter|end[\s-]?use|peak\s+demand|power\s+usage|power\s+load)\b", q):
        _add_call("energy.get_consumption_summary", Domain.ENERGY)
    if re.search(r"\b(trend|trajectory|over\s+time|history\s+of\s+power)\b", q):
        _add_call("energy.get_load_trend", Domain.ENERGY)

    # 8. Domain 2 (Devices & Building Systems)
    if re.search(r"\b(stale|silent|dead\s+sensor\w*|went\s+dark|stopped\s+reporting|not\s+reporting|offline|never[\s_-]?seen|clock\s+skew|clock\s+anomal)\b", q):
        freshness_filter = (
            "never_seen"
            if re.search(r"never[\s_-]?seen|never\s+connected", q)
            else ("clock_anomaly" if re.search(r"clock", q) else "stale")
        )
        _add_call(
            "devices.list_fleet_status",
            Domain.DEVICES_BUILDING_SYSTEMS,
            {
                "building_id": request.building_id,
                "freshness": freshness_filter,
                "freshness_threshold_seconds": request.freshness_threshold_seconds,
            },
        )
    if re.search(r"\b(categor\w*|availability|lowest\s+reporting|device\s+types?)\b", q):
        _add_call("devices.get_category_availability", Domain.DEVICES_BUILDING_SYSTEMS)

    # 9. Domain 1 (Operations)
    if (
        not _FAILURE_PREDICTION_RE.search(q)
        and not _HARDWARE_FAULT_CONFIRM_RE.search(q)
        and not _WEATHER_RE.search(q)
        and re.search(r"\b(server\s+room|temp\w*|warm|hot|comfort|hvac|cooling|humidity|air\s+quality|co2)\b", q)
    ):
        _add_call("ops.get_environment_posture", Domain.OPERATIONS)
    if re.search(r"\b(occupan\w*|utiliz\w*|how\s+busy|how\s+full)\b", q):
        _add_call("ops.get_occupancy_summary", Domain.OPERATIONS)
    if re.search(r"\b(action|priority|urgent|attention|issue|problem|alert\w*|what\s+should\s+i\s+do)\b", q):
        _add_call("ops.list_active_actions", Domain.OPERATIONS)
    if not _HARDWARE_FAULT_CONFIRM_RE.search(q) and re.search(
        r"\b(status|overview|normal|operating|how\s+is\s+(my|the)\s+building|everything\s+okay|summary)\b", q
    ):
        _add_call("ops.get_building_status", Domain.OPERATIONS)

    # Safe clarification/abstention if nothing matched (NEVER silently fall back to building status)
    if not calls and not abstentions:
        abstentions.append(
            AbstentionDetail(
                domain=Domain.OPERATIONS,
                reason=(
                    "Clarification required: the question did not match a supported NexusCore "
                    "operational domain or data source. Supported topics include building status, "
                    "active actions, device status/troubleshooting, indoor environment, occupancy, "
                    "energy consumption/waste, commissioning readiness, and data pipeline health."
                ),
                category="clarification_required",
            )
        )
        return ToolPlan(domains=(Domain.OPERATIONS,), calls=()), tuple(abstentions), ()

    # Prioritize executable authorized active tools ahead of stubs/unauthorized calls,
    # keeping at most 1 non-ok call when truncating so multi-domain partial-answer abstention is preserved.
    if len(calls) > MAX_TOOLS_PER_TURN:
        active_ok: list[PlannedToolCall] = []
        non_ok: list[PlannedToolCall] = []
        for c in calls:
            gate_st, _ = registry.check_access_and_availability(c.tool_id, auth)
            if gate_st == "ok":
                active_ok.append(c)
            else:
                non_ok.append(c)
        if active_ok and non_ok:
            selected_list = active_ok[: MAX_TOOLS_PER_TURN - 1] + non_ok[:1]
        else:
            selected_list = (active_ok + non_ok)[:MAX_TOOLS_PER_TURN]
        selected_ids = {c.tool_id for c in selected_list}
        omitted = [c for c in calls if c.tool_id not in selected_ids]
        if omitted:
            omitted_desc = ", ".join(f"{c.domain.value} ({c.tool_id})" for c in omitted)
            truncation_notes.append(
                f"Execution limit ({MAX_TOOLS_PER_TURN} tools/turn) omitted additional matched request(s): {omitted_desc}."
            )
        selected_calls = tuple(selected_list)
    else:
        selected_calls = tuple(calls)
    return ToolPlan(domains=tuple(domains), calls=selected_calls), tuple(abstentions), tuple(truncation_notes)


class DeterministicAgentOrchestrator:
    """Single read-only Business Agent Core across all 7 domains (zero LLM in 3.1/3.2)."""

    def __init__(
        self,
        *,
        registry: ToolRegistry | None = None,
        llm_adapter: LLMAdapter | None = None,
        tool_executor=execute_verified_tool,
    ) -> None:
        self.registry = registry or ToolRegistry()
        self.llm_adapter: LLMAdapter = llm_adapter or NullDeterministicAdapter()
        self._executor = tool_executor

    def handle_request(
        self,
        conn: psycopg.Connection,
        request: AgentAskRequest,
        auth: TrustedAuthContext,
        *,
        reference_time: datetime | None = None,
    ) -> GroundedAgentResponse:
        """Process one validated question under server-injected TrustedAuthContext."""
        req_id = str(uuid4())
        ref = (
            reference_time.astimezone(UTC)
            if reference_time is not None
            else datetime.now(UTC)
        )
        provenance = (
            dict(queries.DEMO_PROVENANCE)
            if auth.demo_mode
            else {"mode": "authenticated_read_only", "simulated": False, "ai_enabled": False}
        )

        # 1. Prompt-injection & raw-SQL refusal gate (zero tool calls)
        if request.question and _PROMPT_INJECTION_RE.search(request.question):
            return GroundedAgentResponse(
                request_id=req_id,
                generated_at=ref.isoformat(),
                execution_mode="deterministic_tool_core",
                llm_used=self.llm_adapter.llm_used,
                answer_status=AnswerStatus.ABSTAINED_UNAUTHORIZED,
                domains_matched=(Domain.REPORTS_ANALYTICS,),
                direct_answer=(
                    "Request blocked: NexusCore Business Agent only executes registered read-only "
                    "analytics tools under server-enforced scope and never runs raw SQL or exposes secrets."
                ),
                limitations=("Raw SQL, scope overrides, and credential access are strictly prohibited.",),
                unknowns=("No tools were executed for this blocked request.",),
                abstentions=(
                    AbstentionDetail(
                        domain=Domain.REPORTS_ANALYTICS,
                        reason="Blocked potential prompt-injection, scope-override, or raw-SQL attempt.",
                        category="unauthorized",
                    ),
                ),
                provenance=provenance,
            )

        # 2. Deterministic routing (NullDeterministicAdapter returns None -> deterministic router)
        plan, pre_abstentions, truncation_notes = _route_deterministic(request, self.registry, auth)

        sources: list[ToolSourceRef] = []
        evidence: list[ToolEvidenceItem] = []
        summaries: list[str] = []
        unknowns: list[str] = []
        limitations: list[str] = list(truncation_notes)
        abstentions: list[AbstentionDetail] = list(pre_abstentions)
        next_step: str | None = None
        freshness: DataFreshnessInfo | None = None
        time_range: TimeRangeInfo | None = None
        tool_failures = 0

        if request.question and _CO2_PPM_RE.search(request.question):
            unknowns.append(
                "Calibrated CO2 ppm is unknown — POC air_quality readings use an unratified simulator scale."
            )

        # 3. Execute planned calls under RBAC, availability, and strict arg validation
        for call in plan.calls:
            spec = self.registry.get(call.tool_id)
            gate_status, gate_reason = self.registry.check_access_and_availability(call.tool_id, auth)
            if gate_status == "abstained_unauthorized":
                sources.append(
                    ToolSourceRef(
                        tool_id=spec.tool_id,
                        data_source=spec.data_source,
                        status="abstained_unauthorized",
                    )
                )
                abstentions.append(
                    AbstentionDetail(
                        domain=spec.domain,
                        tool_id=spec.tool_id,
                        reason=gate_reason or "Unauthorized role.",
                        category="unauthorized",
                    )
                )
                continue

            if gate_status == "abstained_missing_data":
                sources.append(
                    ToolSourceRef(
                        tool_id=spec.tool_id,
                        data_source=spec.data_source,
                        status="abstained_missing_data",
                    )
                )
                abstentions.append(
                    AbstentionDetail(
                        domain=spec.domain,
                        tool_id=spec.tool_id,
                        reason=gate_reason or "Required data source is not connected.",
                        category="missing_data_source",
                    )
                )
                continue

            validated_args = self.registry.validate_args(spec.tool_id, call.raw_args)
            try:
                result: ToolExecutionResult = self._executor(
                    conn,
                    spec,
                    auth,
                    validated_args,
                    reference_time=ref,
                )
            except ScopeAuthorizationError as exc:
                sources.append(
                    ToolSourceRef(
                        tool_id=spec.tool_id,
                        data_source=spec.data_source,
                        status="abstained_unauthorized",
                    )
                )
                abstentions.append(
                    AbstentionDetail(
                        domain=spec.domain,
                        tool_id=spec.tool_id,
                        reason=str(exc),
                        category="unauthorized",
                    )
                )
                continue
            except DeviceNotFoundError as exc:
                sources.append(
                    ToolSourceRef(
                        tool_id=spec.tool_id,
                        data_source=spec.data_source,
                        status="abstained_missing_data",
                    )
                )
                abstentions.append(
                    AbstentionDetail(
                        domain=spec.domain,
                        tool_id=spec.tool_id,
                        reason=str(exc),
                        category="missing_data_source",
                    )
                )
                continue
            except (TimeoutError, psycopg.errors.QueryCanceled):
                tool_failures += 1
                sources.append(
                    ToolSourceRef(
                        tool_id=spec.tool_id,
                        data_source=spec.data_source,
                        status="timeout",
                    )
                )
                abstentions.append(
                    AbstentionDetail(
                        domain=spec.domain,
                        tool_id=spec.tool_id,
                        reason=f"Tool '{spec.tool_id}' timed out after {spec.timeout_ms}ms.",
                        category="tool_error",
                    )
                )
                continue
            except Exception as exc:  # noqa: BLE001
                tool_failures += 1
                sources.append(
                    ToolSourceRef(
                        tool_id=spec.tool_id,
                        data_source=spec.data_source,
                        status="error",
                    )
                )
                abstentions.append(
                    AbstentionDetail(
                        domain=spec.domain,
                        tool_id=spec.tool_id,
                        reason=f"Tool '{spec.tool_id}' failed safely ({type(exc).__name__}).",
                        category="tool_error",
                    )
                )
                continue

            sources.append(
                ToolSourceRef(
                    tool_id=spec.tool_id,
                    data_source=result.data_source,
                    status="ok",
                    row_count=result.row_count,
                )
            )
            summaries.append(result.summary)
            evidence.extend(result.evidence)
            for u in result.unknowns:
                if u not in unknowns:
                    unknowns.append(u)
            for lim in result.limitations:
                if lim not in limitations:
                    limitations.append(lim)
            if next_step is None and result.recommended_next_step:
                next_step = result.recommended_next_step
            if freshness is None and result.freshness is not None:
                freshness = result.freshness
            if time_range is None and result.time_range is not None:
                time_range = result.time_range

        # 4. Determine exact AnswerStatus & compose grounded prose
        ok_count = sum(1 for s in sources if s.status == "ok")
        if ok_count > 0 and not abstentions:
            status = AnswerStatus.ANSWERED
            direct = " ".join(summaries)
        elif ok_count > 0 and abstentions:
            status = AnswerStatus.PARTIAL_ANSWER
            abstain_text = " ".join(a.reason for a in abstentions)
            direct = f"{' '.join(summaries)} Unavailable portion: {abstain_text}"
        elif any(a.category == "unauthorized" for a in abstentions):
            status = AnswerStatus.ABSTAINED_UNAUTHORIZED
            direct = " ".join(a.reason for a in abstentions)
        elif tool_failures > 0:
            status = AnswerStatus.ERROR_DEGRADED
            direct = "Unable to retrieve telemetry right now due to a tool timeout or database error. No figures were fabricated."
        else:
            status = AnswerStatus.ABSTAINED_MISSING_DATA
            direct = " ".join(a.reason for a in abstentions)

        direct = self.llm_adapter.synthesize_answer(
            request.question or request.question_id or "",
            direct,
            [(e.label, e.value) for e in evidence],
        )

        if not unknowns:
            unknowns.append("Physical hardware fault status is unknown (no fault ground truth in POC telemetry).")
        if auth.demo_mode and not any("simulated" in lim.lower() for lim in limitations):
            limitations.append("Backed by simulated POC telemetry only (loopback demo mode).")

        return GroundedAgentResponse(
            request_id=req_id,
            generated_at=ref.isoformat(),
            execution_mode="deterministic_tool_core",
            llm_used=self.llm_adapter.llm_used,
            answer_status=status,
            domains_matched=plan.domains or (Domain.OPERATIONS,),
            direct_answer=direct,
            evidence=tuple(evidence),
            sources=tuple(sources),
            time_range=time_range,
            data_freshness=freshness,
            limitations=tuple(limitations),
            unknowns=tuple(unknowns),
            abstentions=tuple(abstentions),
            recommended_next_step=next_step,
            provenance=provenance,
        )
