"""Unit tests for Increment 3.1 — Contracts, LLMAdapter Protocol & 7-Domain Tool Registry."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError

from agent.contracts import (
    AgentAskRequest,
    DecisionAssessment,
    Domain,
    PredictiveSignal,
    ToolAvailability,
    TrustedAuthContext,
    UserRole,
)
from agent.llm_adapter import NullDeterministicAdapter
from agent.registry import ToolRegistry


TENANT_ID = uuid4()
SITE_ID = uuid4()


def _auth(role: UserRole) -> TrustedAuthContext:
    return TrustedAuthContext(
        user_id="test-user",
        role=role,
        tenant_id=TENANT_ID,
        allowed_site_ids=(SITE_ID,),
        demo_mode=True,
    )


def test_registry_covers_all_seven_domains_with_exact_readiness_counts() -> None:
    reg = ToolRegistry()
    summary = reg.domain_readiness_summary()

    assert set(summary.keys()) == set(Domain)
    assert sum(1 for v in summary.values() if v == "active") == 4
    assert sum(1 for v in summary.values() if v == "partial") == 1
    assert sum(1 for v in summary.values() if v == "stub") == 2
    assert summary[Domain.PROJECTS_COMMISSIONING] == "partial"
    assert summary[Domain.CUSTOMERS_SERVICE_QUALITY] == "stub"
    assert summary[Domain.BUSINESS_PERFORMANCE] == "stub"

    assert all(t.read_only is True for t in reg.list_all())
    assert len(reg.list_all()) == 17


def test_strict_extra_forbid_blocks_scope_injection_in_requests_and_tool_args() -> None:
    for injected_req in (
        {"question": "Status?", "tenant_id": str(uuid4())},
        {"question": "Status?", "role": "data_eng"},
        {"question": "Status?", "allow_all_sites": True},
        {"question": "Status?", "allowed_site_ids": [str(uuid4())]},
        {"question": "   \x00\x07  "},
    ):
        with pytest.raises(ValidationError):
            AgentAskRequest.model_validate(injected_req)

    reg = ToolRegistry()
    for tool_id, bad_args in (
        ("ops.get_building_status", {"tenant_id": str(uuid4())}),
        ("ops.get_building_status", {"allow_all_sites": True}),
        ("ops.get_building_status", {"allowed_site_ids": [str(uuid4())]}),
        ("ops.get_building_status", {"role": "data_eng"}),
        ("devices.list_fleet_status", {"sql": "SELECT * FROM users"}),
        ("devices.list_fleet_status", {"allow_all_sites": True}),
        ("reports.get_pipeline_health", {"allow_all_sites": True}),
        ("reports.get_pipeline_health", {"tenant_id": str(uuid4())}),
        ("reports.prepare_bounded_export", {"hours": 9999}),
        ("reports.prepare_bounded_export", {"limit": 5001}),
    ):
        with pytest.raises(ValidationError):
            reg.validate_args(tool_id, bad_args)

    valid = reg.validate_args("ops.get_building_status", {"hours": 6})
    assert valid.hours == 6  # type: ignore[attr-defined]


def test_rbac_restricts_unattributed_quarantine_and_abstains_on_stub_tools() -> None:
    reg = ToolRegistry()

    # Owner / Facility Manager cannot invoke unattributed quarantine pipeline tool.
    for role in (UserRole.OWNER, UserRole.FACILITY_MGR, UserRole.PM, UserRole.MAINTENANCE):
        status, reason = reg.check_access_and_availability("reports.get_pipeline_health", _auth(role))
        assert status == "abstained_unauthorized"
        assert "not authorized" in (reason or "").lower()

    # Data Engineer IS authorized for pipeline health.
    status_de, _ = reg.check_access_and_availability(
        "reports.get_pipeline_health", _auth(UserRole.DATA_ENG)
    )
    assert status_de == "ok"

    # Authorized Executive querying stub Business Performance tool gets deterministic abstention.
    status_biz, reason_biz = reg.check_access_and_availability(
        "biz.get_contract_margins", _auth(UserRole.EXECUTIVE)
    )
    assert status_biz == "abstained_missing_data"
    assert "erp" in (reason_biz or "").lower()

    # Every unavailable tool has a clear missing_source_reason and backing_function=None.
    for spec in reg.list_all():
        if spec.availability is ToolAvailability.UNAVAILABLE_MISSING_SOURCE:
            assert spec.backing_function is None
            assert spec.missing_source_reason


def test_predictive_and_decision_contracts_enforce_safety_boundaries() -> None:
    with pytest.raises(ValidationError):
        PredictiveSignal(
            model_id="m1",
            model_version="0.1",
            dataset_checksum_sha256="abc",
            signal_type="failure_prediction",  # type: ignore[arg-type]
            input_window_start=datetime(2026, 5, 1, tzinfo=UTC),
            input_window_end=datetime(2026, 5, 2, tzinfo=UTC),
            prediction_horizon_minutes=60,
            score_or_value=0.9,
            unit="prob",
            contributing_signals=("power",),
            model_limitations=("Synthetic only",),
        )

    assessment = DecisionAssessment(
        classification="unknown_condition",
        severity="high",
        what_happened="9 devices stopped reporting.",
        where="Building A & B",
        why_it_matters="Monitoring blind spot.",
        observed_evidence=("6 stale, 3 never_seen",),
        recommended_human_action="Check power and gateway connectivity.",
        uncertainties_and_unknowns=("Physical hardware state is unknown while offline.",),
    )
    assert assessment.requires_human_approval is True
    assert assessment.autonomous_execution is False

    adapter = NullDeterministicAdapter()
    assert adapter.llm_used is False
    assert adapter.provider_name == "none_deterministic"
    assert adapter.plan_tools("hello", []) is None
    assert adapter.synthesize_answer("q", "Exact summary.", []) == "Exact summary."
