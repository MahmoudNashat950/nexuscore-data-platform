"""Increment 3.2.1 Hardening Tests: Real Executors (all 13), Security, Site Auth, SQL Bounds & Routing."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import Mock, patch
from uuid import uuid4

import psycopg
import pytest

from agent.contracts import (
    AgentAskRequest,
    AnswerStatus,
    Domain,
    TrustedAuthContext,
    UserRole,
)
from agent.orchestrator import DeterministicAgentOrchestrator
from agent.registry import ToolRegistry
from agent.tools_demo import (
    DeviceNotFoundError,
    ScopeAuthorizationError,
    execute_verified_tool,
)
from analytics import domain_metrics, metrics
from analytics.metrics import IngestionHealthReport
from dashboard import bi_intelligence, ops_center, queries


TENANT_ID = uuid4()
SITE_A = uuid4()
SITE_B = uuid4()
BLDG_A = uuid4()
BLDG_B = uuid4()
DEV_1 = uuid4()
REF_TIME = datetime(2026, 5, 6, 12, 0, 0, tzinfo=UTC)


def _mock_conn(side_effect=None) -> Mock:
    conn = Mock()
    tx = Mock()
    tx.__enter__ = Mock(return_value=tx)
    tx.__exit__ = Mock(return_value=False)
    conn.transaction.return_value = tx
    if side_effect is not None:
        conn.execute.side_effect = side_effect
    return conn


def _auth(
    role: UserRole = UserRole.DATA_ENG,
    *,
    allowed_site_ids: tuple = (SITE_A,),
    allow_all_sites: bool = False,
) -> TrustedAuthContext:
    return TrustedAuthContext(
        user_id=f"u-{role.value}",
        role=role,
        tenant_id=TENANT_ID,
        allowed_site_ids=allowed_site_ids,
        allow_all_sites=allow_all_sites,
        demo_mode=True,
    )


# =============================================================================
# Scope A — Quarantine Tenant Isolation & Redaction
# =============================================================================


def test_scope_a_fetch_quarantine_summary_enforces_tenant_sql_filter() -> None:
    cur_reasons = Mock(fetchall=Mock(return_value=[("duplicate_json_key", 2)]))
    cur_recent = Mock(fetchall=Mock(return_value=[]))
    cur_accepted = Mock(fetchone=Mock(return_value=(48,)))
    conn = _mock_conn(side_effect=[Mock(), Mock(), cur_reasons, cur_recent, cur_accepted])

    res = queries.fetch_quarantine_summary(
        conn,
        tenant_id=TENANT_ID,
        include_unattributed=False,
        hours=24,
        limit=10,
        reference_time=REF_TIME,
    )

    assert res["total_quarantined"] == 2
    assert res["total_accepted"] == 48
    executed_sql = [c.args[0] for c in conn.execute.call_args_list]
    assert executed_sql[0] == "SET TRANSACTION READ ONLY"
    assert "d.tenant_id = %s" in executed_sql[2]
    assert "q.device_id IS NULL" not in executed_sql[2]
    assert "JOIN public.devices AS d" in executed_sql[4]
    assert "d.tenant_id = %s" in executed_sql[4]


def test_scope_a_non_data_eng_skips_quarantine_and_ingestion_health_queries() -> None:
    with (
        patch.object(queries, "fetch_hierarchy", return_value={"tenant": None, "sites": [], "buildings": {}, "floors": {}, "rooms": {}}),
        patch.object(queries, "query_latest_readings", return_value=[]),
        patch.object(queries, "fetch_quarantine_summary") as mock_q,
    ):
        ov = queries.fetch_overview(
            Mock(), tenant_id=TENANT_ID, site_ids=(SITE_A,), include_quarantine=False, reference_time=REF_TIME
        )
    mock_q.assert_not_called()
    assert ov["quarantine"]["redacted_for_role"] is True
    assert all(i["id"] != "quarantine-incidents" for i in ov["insights"])

    with (
        patch.object(queries, "fetch_overview", return_value=ov),
        patch.object(bi_intelligence, "query_ingestion_health") as mock_ih,
        patch.object(bi_intelligence, "query_energy_analytics", return_value={"total_feeder_energy_kwh": 0.0, "total_counter_resets": 0, "meters": [], "end_use": {}}),
        patch.object(bi_intelligence, "query_environment_hvac_analytics", return_value={"avg_temp_c": None, "max_temp_c": None, "hvac_cooling_duty_pct": None, "server_temp_exceedances": 0, "rooms": []}),
        patch.object(bi_intelligence, "query_occupancy_and_coverage", return_value={"window_start": "", "window_end": "", "bucket_minutes": 5, "room_buckets_observed": 0, "room_buckets_occupied": 0, "deduplicated_occupancy_rate_pct": None, "total_downtime_gaps": 0, "devices": []}),
        patch.object(queries, "fetch_devices", return_value={"devices": []}),
    ):
        imp = bi_intelligence.fetch_business_impact(
            Mock(), tenant_id=TENANT_ID, site_ids=(SITE_A,), include_quarantine=False, reference_time=REF_TIME
        )
    mock_ih.assert_not_called()
    assert imp["ingestion_health"] == {"redacted_for_role": True}
    assert all(d["category"] != "data_integrity" for d in imp["decisions"])


# =============================================================================
# Scope B — Site Authorization Enforcement (Fail-Closed Policy)
# =============================================================================


def test_scope_b_empty_site_allowlist_fails_closed_unless_allow_all_sites_explicit() -> None:
    orch = DeterministicAgentOrchestrator(tool_executor=execute_verified_tool)
    # Empty allowed_site_ids + allow_all_sites=False -> ABSTAINED_UNAUTHORIZED before any SQL
    conn = _mock_conn()
    res = orch.handle_request(
        conn,
        AgentAskRequest(question="What is the building status?"),
        _auth(UserRole.OWNER, allowed_site_ids=(), allow_all_sites=False),
        reference_time=REF_TIME,
    )
    assert res.answer_status is AnswerStatus.ABSTAINED_UNAUTHORIZED
    assert res.sources[0].status == "abstained_unauthorized"
    conn.execute.assert_not_called()

    # Empty allowed_site_ids + allow_all_sites=True -> explicitly allowed tenant-wide
    fake_ov = {
        "fleet": {"total": 4, "fresh": 4, "stale": 0, "never_seen": 0, "clock_anomaly": 0, "reporting_pct": 100.0},
        "energy": {"feeder_power_w": 1200.0},
        "occupancy": {"occupied_rooms": 2, "monitored_rooms": 4, "occupancy_rate_pct": 50.0},
        "quarantine": {"redacted_for_role": True},
        "insights": [],
    }
    with patch.object(queries, "fetch_overview", return_value=fake_ov) as mock_ov:
        res_all = orch.handle_request(
            Mock(),
            AgentAskRequest(question="What is the building status?"),
            _auth(UserRole.OWNER, allowed_site_ids=(), allow_all_sites=True),
            reference_time=REF_TIME,
        )
    assert res_all.answer_status is AnswerStatus.ANSWERED
    assert mock_ov.call_args.kwargs["site_ids"] is None


def test_scope_b_unauthorized_building_rejected_before_protected_query() -> None:
    # DB metadata says BLDG_B belongs to SITE_B, while user only has allowed_site_ids=(SITE_A,)
    conn = _mock_conn(side_effect=[Mock(), Mock(), Mock(fetchone=Mock(return_value=(SITE_B,)))])
    orch = DeterministicAgentOrchestrator(tool_executor=execute_verified_tool)

    with patch.object(queries, "fetch_overview") as mock_ov:
        res = orch.handle_request(
            conn,
            AgentAskRequest(question="What is the building status?", building_id=BLDG_B),
            _auth(UserRole.OWNER, allowed_site_ids=(SITE_A,)),
            reference_time=REF_TIME,
        )

    assert res.answer_status is AnswerStatus.ABSTAINED_UNAUTHORIZED
    assert "outside authorized site scope" in res.direct_answer.lower()
    mock_ov.assert_not_called()


# =============================================================================
# Scope C & D — Deterministic Routing, Abstention & Troubleshooting Reachability
# =============================================================================


@pytest.mark.parametrize(
    "question,expected_category",
    [
        ("Hello?", "clarification_required"),
        ("???", "clarification_required"),
        ("Why is the lobby noisy?", "clarification_required"),
        ("Confirm whether Chiller-2 compressor failed", "excluded_capability"),
        ("Is building 100% healthy?", "excluded_capability"),
    ],
)
def test_scope_c_unrecognized_and_false_premise_questions_abstain_never_default_to_building_status(
    question: str, expected_category: str
) -> None:
    orch = DeterministicAgentOrchestrator(tool_executor=execute_verified_tool)
    conn = _mock_conn()
    res = orch.handle_request(
        conn,
        AgentAskRequest(question=question),
        _auth(UserRole.OWNER),
        reference_time=REF_TIME,
    )
    assert res.answer_status is AnswerStatus.ABSTAINED_MISSING_DATA
    assert len(res.sources) == 0
    assert any(a.category == expected_category for a in res.abstentions)
    conn.execute.assert_not_called()


def test_scope_c_colloquial_dark_sensors_and_multi_domain_active_first_truncation() -> None:
    orch = DeterministicAgentOrchestrator(
        tool_executor=lambda conn, spec, auth, args, reference_time=None: execute_verified_tool(
            conn, spec, auth, args, reference_time=reference_time
        )
    )
    # "Which sensors went dark?" routes to devices.list_fleet_status(freshness="stale")
    with patch.object(
        queries,
        "fetch_devices",
        return_value={"total": 2, "devices": [{"device_code": "TEMP-004", "freshness_status": "stale"}, {"device_code": "TEMP-009", "freshness_status": "stale"}]},
    ) as mock_dev:
        res_dark = orch.handle_request(
            Mock(),
            AgentAskRequest(question="Which sensors went dark?"),
            _auth(UserRole.MAINTENANCE),
            reference_time=REF_TIME,
        )
    assert res_dark.answer_status is AnswerStatus.ANSWERED
    assert res_dark.sources[0].tool_id == "devices.list_fleet_status"
    assert mock_dev.call_args.kwargs["freshness"] == "stale"

    # Multi-domain >3: active tools prioritized ahead of stubs AND omission disclosed in limitations
    from agent.tests import test_eval_suite

    orch_multi = DeterministicAgentOrchestrator(tool_executor=test_eval_suite._fake_executor)
    res_multi = orch_multi.handle_request(
        Mock(),
        AgentAskRequest(
            question="Show building status, energy kWh, unoccupied waste, stale devices, and customer SLA."
        ),
        test_eval_suite._auth(UserRole.EXECUTIVE),
        reference_time=REF_TIME,
    )
    assert res_multi.answer_status is AnswerStatus.PARTIAL_ANSWER
    ok_tools = [s.tool_id for s in res_multi.sources if s.status == "ok"]
    assert len(ok_tools) == 2  # Active tools prioritized (2 active + 1 stub = 3 cap)
    assert any("omitted additional matched" in lim.lower() for lim in res_multi.limitations)


def test_scope_d_device_troubleshooting_reachable_and_site_validated() -> None:
    orch = DeterministicAgentOrchestrator(tool_executor=execute_verified_tool)
    fake_bundle = {
        "device": {
            "device_code": "DEV-001",
            "device_type": "environmental_sensor",
            "building_name": "Building A",
            "room_name": "A101 Office",
            "freshness_status": "stale",
        },
        "downtime_gaps": {"observed_events": 42, "gap_count": 3},
        "quarantine_evidence": {"total_in_window": 1},
        "unknown_conditions": ["Physical hardware fault status is UNKNOWN."],
        "recommended_steps": [{"step": "Check power and gateway connectivity."}],
    }

    # Positive: device_code in natural language ("What happened to device DEV-001?") -> resolved & executed
    conn_ok = _mock_conn(side_effect=[Mock(), Mock(), Mock(fetchone=Mock(return_value=(DEV_1, SITE_A)))])
    with patch.object(ops_center, "fetch_device_troubleshooting", return_value=fake_bundle) as mock_tb:
        res_ok = orch.handle_request(
            conn_ok,
            AgentAskRequest(question="What happened to device DEV-001?"),
            _auth(UserRole.MAINTENANCE, allowed_site_ids=(SITE_A,)),
            reference_time=REF_TIME,
        )
    assert res_ok.answer_status is AnswerStatus.ANSWERED
    assert res_ok.sources[0].tool_id == "devices.get_troubleshooting_bundle"
    assert mock_tb.call_args.kwargs["device_id"] == DEV_1
    assert mock_tb.call_args.kwargs["site_ids"] == (SITE_A,)
    assert "DEV-001" in res_ok.direct_answer and "3 downtime gap(s)" in res_ok.direct_answer

    # Negative 1: device belongs to SITE_B (unauthorized for SITE_A user)
    conn_unauth = _mock_conn(side_effect=[Mock(), Mock(), Mock(fetchone=Mock(return_value=(DEV_1, SITE_B)))])
    with patch.object(ops_center, "fetch_device_troubleshooting") as mock_tb_unauth:
        res_unauth = orch.handle_request(
            conn_unauth,
            AgentAskRequest(question="Troubleshoot device", device_id=DEV_1),
            _auth(UserRole.MAINTENANCE, allowed_site_ids=(SITE_A,)),
            reference_time=REF_TIME,
        )
    assert res_unauth.answer_status is AnswerStatus.ABSTAINED_UNAUTHORIZED
    mock_tb_unauth.assert_not_called()

    # Negative 2: unknown device code -> ABSTAINED_MISSING_DATA (never guesses)
    conn_missing = _mock_conn(side_effect=[Mock(), Mock(), Mock(fetchone=Mock(return_value=None))])
    res_missing = orch.handle_request(
        conn_missing,
        AgentAskRequest(question="What happened to device DEV-999?"),
        _auth(UserRole.MAINTENANCE, allowed_site_ids=(SITE_A,)),
        reference_time=REF_TIME,
    )
    assert res_missing.answer_status is AnswerStatus.ABSTAINED_MISSING_DATA


# =============================================================================
# Scope E — Bounded Telemetry SQL Row Limit
# =============================================================================


def test_scope_e_fetch_scoped_telemetry_enforces_sql_limit_and_flags_truncation() -> None:
    t0 = REF_TIME - timedelta(hours=1)
    # Return max_rows + 1 = 3 rows when max_rows=2 to verify SQL LIMIT %s and truncation flag
    fake_rows = [
        (DEV_1, "ENERGY-001", uuid4(), "A101", "office", BLDG_A, "energy_meter", t0 + timedelta(seconds=i * 10), {"power": 1000.0, "energy": 1.0 + i * 0.1})
        for i in range(3)
    ]
    cur = Mock(fetchall=Mock(return_value=fake_rows))
    conn = _mock_conn(side_effect=[Mock(), Mock(), cur])

    res = domain_metrics.query_energy_analytics(
        conn,
        tenant_id=TENANT_ID,
        start_time=t0,
        end_time=REF_TIME,
        site_ids=(SITE_A,),
        max_rows=2,
    )

    sql_text = conn.execute.call_args_list[2].args[0]
    sql_params = conn.execute.call_args_list[2].args[1]
    assert "LIMIT %s" in sql_text
    assert "d.site_id = ANY(%s)" in sql_text
    assert sql_params[-1] == 3  # max_rows + 1
    assert res["truncated"] is True
    assert res["row_limit"] == 2
    assert res["meters"][0]["samples"] == 2


# =============================================================================
# Scope F & G — All 13 Real Active Tool Executors, Numeric Fidelity & None Safety
# =============================================================================


def test_scope_f_all_13_real_active_executors_numeric_fidelity_and_none_safety() -> None:
    reg = ToolRegistry()
    de_auth = _auth(UserRole.DATA_ENG, allowed_site_ids=(SITE_A,))

    # 1. ops.get_building_status
    with patch.object(
        queries,
        "fetch_overview",
        return_value={
            "fleet": {"total": 20, "fresh": 17, "stale": 2, "never_seen": 1, "clock_anomaly": 0, "reporting_pct": 85.0},
            "energy": {"feeder_power_w": 14250.5},
            "occupancy": {"occupied_rooms": 5, "monitored_rooms": 10, "occupancy_rate_pct": 50.0},
            "quarantine": {"total_quarantined": 1},
            "insights": [],
        },
    ) as m1:
        r1 = execute_verified_tool(Mock(), reg.get("ops.get_building_status"), de_auth, reg.validate_args("ops.get_building_status", {"hours": 2}), reference_time=REF_TIME)
        assert m1.call_args.kwargs["tenant_id"] == TENANT_ID and m1.call_args.kwargs["site_ids"] == (SITE_A,)
        assert "17 of 20" in r1.summary and "85.0%" in r1.summary and r1.evidence[1].value == "14250.5 W"

    # 2. ops.list_active_actions
    with patch.object(
        bi_intelligence,
        "fetch_business_impact",
        return_value={
            "decisions": [
                {"severity": "critical", "category": "thermal_risk", "title": "Server Room Warm", "evidence": "23.4°C", "recommended_action": "Check CRAC."}
            ]
        },
    ) as m2:
        r2 = execute_verified_tool(Mock(), reg.get("ops.list_active_actions"), de_auth, reg.validate_args("ops.list_active_actions", {"hours": 2}), reference_time=REF_TIME)
        assert m2.call_args.kwargs["tenant_id"] == TENANT_ID and m2.call_args.kwargs["site_ids"] == (SITE_A,)
        assert "1 active operational issue(s)" in r2.summary and r2.evidence[0].value == "23.4°C"

    # 3. ops.get_environment_posture (also test None safety!)
    with patch.object(
        domain_metrics,
        "query_environment_hvac_analytics",
        return_value={"avg_temp_c": None, "max_temp_c": None, "hvac_cooling_duty_pct": None, "server_temp_exceedances": 0, "rooms": [], "truncated": True},
    ) as m3:
        r3 = execute_verified_tool(Mock(), reg.get("ops.get_environment_posture"), de_auth, reg.validate_args("ops.get_environment_posture", {"hours": 2}), reference_time=REF_TIME)
        assert m3.call_args.kwargs["tenant_id"] == TENANT_ID and m3.call_args.kwargs["site_ids"] == (SITE_A,)
        assert "None°C" not in r3.summary and "None%" not in r3.summary and "Unavailable" in r3.summary
        assert any("truncated" in lim.lower() for lim in r3.limitations)

    # 4. ops.get_occupancy_summary (None safety + numeric fidelity)
    with patch.object(
        domain_metrics,
        "query_occupancy_and_coverage",
        return_value={"deduplicated_occupancy_rate_pct": 62.5, "room_buckets_occupied": 15, "room_buckets_observed": 24, "total_downtime_gaps": 4, "devices": [], "truncated": False},
    ) as m4:
        r4 = execute_verified_tool(Mock(), reg.get("ops.get_occupancy_summary"), de_auth, reg.validate_args("ops.get_occupancy_summary", {"hours": 2}), reference_time=REF_TIME)
        assert m4.call_args.kwargs["tenant_id"] == TENANT_ID and m4.call_args.kwargs["site_ids"] == (SITE_A,)
        assert "62.5%" in r4.summary and "15/24" in r4.summary and "4 telemetry downtime gap(s)" in r4.summary

    # 5. devices.list_fleet_status
    with patch.object(
        queries,
        "fetch_devices",
        return_value={"total": 2, "devices": [{"device_code": "HVAC-01", "freshness_status": "fresh"}, {"device_code": "HVAC-02", "freshness_status": "stale"}]},
    ) as m5:
        r5 = execute_verified_tool(Mock(), reg.get("devices.list_fleet_status"), de_auth, reg.validate_args("devices.list_fleet_status", {}), reference_time=REF_TIME)
        assert m5.call_args.kwargs["tenant_id"] == TENANT_ID and m5.call_args.kwargs["site_ids"] == (SITE_A,)
        assert "Found 2 matching device(s): 1 fresh, 1 stale" in r5.summary

    # 6. devices.get_troubleshooting_bundle
    conn_dev = _mock_conn(side_effect=[Mock(), Mock(), Mock(fetchone=Mock(return_value=(DEV_1, SITE_A)))])
    with patch.object(
        ops_center,
        "fetch_device_troubleshooting",
        return_value={
            "device": {"device_code": "TEMP-01", "device_type": "environmental_sensor", "building_name": "Bldg A", "room_name": "Server 1", "freshness_status": "fresh"},
            "downtime_gaps": {"observed_events": 120, "gap_count": 0},
            "quarantine_evidence": {"total_in_window": 0},
            "unknown_conditions": ["Hardware fault UNKNOWN."],
            "recommended_steps": [{"step": "Continue monitoring."}],
        },
    ) as m6:
        r6 = execute_verified_tool(conn_dev, reg.get("devices.get_troubleshooting_bundle"), de_auth, reg.validate_args("devices.get_troubleshooting_bundle", {"device_id": DEV_1}), reference_time=REF_TIME)
        assert m6.call_args.kwargs["tenant_id"] == TENANT_ID and m6.call_args.kwargs["site_ids"] == (SITE_A,)
        assert "TEMP-01" in r6.summary and "120 events" in r6.evidence[1].value

    # 7. devices.get_category_availability
    with patch.object(
        bi_intelligence,
        "fetch_business_impact",
        return_value={
            "asset_health": {
                "by_device_type": [{"device_type": "hvac", "availability_pct": 75.0, "fresh": 3, "total": 4}],
                "total_downtime_gaps": 5,
                "predictive_maintenance_note": "No failure prediction.",
            }
        },
    ) as m7:
        r7 = execute_verified_tool(Mock(), reg.get("devices.get_category_availability"), de_auth, reg.validate_args("devices.get_category_availability", {"hours": 2}), reference_time=REF_TIME)
        assert m7.call_args.kwargs["tenant_id"] == TENANT_ID and m7.call_args.kwargs["site_ids"] == (SITE_A,)
        assert "hvac at 75.0% (3/4 fresh)" in r7.summary and "5 total gap(s)" in r7.summary

    # 8. energy.get_consumption_summary (None end-use safety + numeric fidelity)
    with patch.object(
        domain_metrics,
        "query_energy_analytics",
        return_value={
            "total_feeder_energy_kwh": 27.45,
            "total_counter_resets": 1,
            "meters": [{"device_code": "M1"}],
            "end_use": {"hvac_avg_power_w": 840.0, "hvac_peak_power_w": 1100.0, "lighting_avg_power_w": None, "lighting_peak_power_w": None},
            "truncated": False,
        },
    ) as m8:
        r8 = execute_verified_tool(Mock(), reg.get("energy.get_consumption_summary"), de_auth, reg.validate_args("energy.get_consumption_summary", {"hours": 2}), reference_time=REF_TIME)
        assert m8.call_args.kwargs["tenant_id"] == TENANT_ID and m8.call_args.kwargs["site_ids"] == (SITE_A,)
        assert "27.45 kWh" in r8.summary and "840.0 W" in r8.summary and "None W" not in r8.summary and "Unavailable" in r8.summary

    # 9. energy.get_unoccupied_waste
    with patch.object(
        bi_intelligence,
        "fetch_business_impact",
        return_value={
            "waste_summary": {
                "affected_rooms_count": 2,
                "total_avoidable_load_w": 1350.0,
                "financial_savings_note": "Tariffs not configured.",
                "rooms": [{"room_name": "A102", "building_name": "Bldg A", "total_avoidable_load_w": 1350.0, "hvac_power_w": 1200.0, "lighting_power_w": 150.0}],
            }
        },
    ) as m9:
        r9 = execute_verified_tool(Mock(), reg.get("energy.get_unoccupied_waste"), de_auth, reg.validate_args("energy.get_unoccupied_waste", {"hours": 2}), reference_time=REF_TIME)
        assert m9.call_args.kwargs["tenant_id"] == TENANT_ID and m9.call_args.kwargs["site_ids"] == (SITE_A,)
        assert "2 empty room(s)" in r9.summary and "1350.0 W" in r9.summary

    # 10. energy.get_load_trend (None feeder_power_w safety)
    with patch.object(
        queries,
        "fetch_trends",
        return_value={"start_time": REF_TIME.isoformat(), "end_time": REF_TIME.isoformat(), "series": [{"feeder_power_w": None}], "truncated": False},
    ) as m10:
        r10 = execute_verified_tool(Mock(), reg.get("energy.get_load_trend"), de_auth, reg.validate_args("energy.get_load_trend", {"hours": 2}), reference_time=REF_TIME)
        assert m10.call_args.kwargs["tenant_id"] == TENANT_ID and m10.call_args.kwargs["site_ids"] == (SITE_A,)
        assert "None W" not in r10.summary and "Unavailable" in r10.summary

    # 11. projects.get_commissioning_readiness
    with patch.object(
        ops_center,
        "fetch_commissioning_readiness",
        return_value={
            "inventory_disclaimer": "Simulated POC inventory.",
            "summary": {"fresh": 18, "provisioned": 20, "stale": 1, "never_seen": 1, "clock_anomaly": 0, "live_reporting_pct": 90.0, "ready_rooms": 8, "total_rooms": 10, "incomplete_rooms": 2},
        },
    ) as m11:
        r11 = execute_verified_tool(Mock(), reg.get("projects.get_commissioning_readiness"), de_auth, reg.validate_args("projects.get_commissioning_readiness", {}), reference_time=REF_TIME)
        assert m11.call_args.kwargs["tenant_id"] == TENANT_ID and m11.call_args.kwargs["site_ids"] == (SITE_A,)
        assert "18/20 devices live (90.0%)" in r11.summary and "8/10 rooms ready" in r11.summary

    # 12. reports.get_pipeline_health (None acceptance/lag safety + site_ids forwarding)
    fake_ih = IngestionHealthReport(
        tenant_id=TENANT_ID, window_hours=24, window_start=REF_TIME - timedelta(hours=24), window_end=REF_TIME,
        persisted_telemetry_count=0, dedup_processed_count=0, tenant_or_unattributed_quarantined_count=0,
        total_handled_count=0, acceptance_rate_pct=None, rejection_rate_pct=None, quarantine_by_reason=(),
        p50_lag_seconds=None, p95_lag_seconds=None, max_lag_seconds=None, negative_lag_count=0,
        fleet_total=0, fleet_fresh=0, fleet_stale=0, fleet_never_seen=0, fleet_clock_anomaly=0, fleet_reporting_ratio=None,
    )
    with patch.object(metrics, "query_ingestion_health", return_value=fake_ih) as m12:
        r12 = execute_verified_tool(Mock(), reg.get("reports.get_pipeline_health"), de_auth, reg.validate_args("reports.get_pipeline_health", {"hours": 24}), reference_time=REF_TIME)
        assert m12.call_args.kwargs["tenant_id"] == TENANT_ID and m12.call_args.kwargs["site_ids"] == (SITE_A,)
        assert "None%" not in r12.summary and "Nones" not in r12.summary and "Unavailable" in r12.summary
        assert any("unattributed quarantine" in lim.lower() for lim in r12.limitations)

    # 13. reports.prepare_bounded_export
    with patch.object(
        ops_center,
        "export_bounded_telemetry",
        return_value={"filename": "export.csv", "returned_rows": 250, "truncated": False},
    ) as m13:
        r13 = execute_verified_tool(Mock(), reg.get("reports.prepare_bounded_export"), de_auth, reg.validate_args("reports.prepare_bounded_export", {"fmt": "csv", "hours": 24, "limit": 500}), reference_time=REF_TIME)
        assert m13.call_args.kwargs["tenant_id"] == TENANT_ID and m13.call_args.kwargs["site_ids"] == (SITE_A,)
        assert "CSV export with 250 row(s)" in r13.summary and r13.row_count == 250


# =============================================================================
# Increment 3.2.1a — Remediation Tests (Scopes 1–6)
# =============================================================================


def test_321a_scope1_data_eng_site_restricted_excludes_other_sites_and_unattributed_quarantine() -> None:
    # Site-restricted DATA_ENG -> telemetry, dedup, quarantine, and latest readings all filter d.site_id = ANY(%s)
    # and strictly exclude q.device_id IS NULL.
    cur_lag = Mock(fetchone=Mock(return_value=(100, 0.05, 0.12, 0.30, 0)))
    cur_dedup = Mock(fetchone=Mock(return_value=(100,)))
    cur_q = Mock(fetchall=Mock(return_value=[("schema_error", 2)]))
    conn = _mock_conn(side_effect=[Mock(), Mock(), cur_lag, cur_dedup, cur_q])

    with patch.object(metrics, "query_latest_readings", return_value=[]) as mock_latest:
        rep = metrics.query_ingestion_health(
            conn,
            tenant_id=TENANT_ID,
            site_ids=(SITE_A,),
            window_hours=24,
            reference_time=REF_TIME,
        )

    assert rep.persisted_telemetry_count == 100
    assert rep.tenant_or_unattributed_quarantined_count == 2
    assert mock_latest.call_args.kwargs["site_ids"] == (SITE_A,)
    sqls = [c.args[0] for c in conn.execute.call_args_list]
    params = [c.args[1] for c in conn.execute.call_args_list[2:]]
    assert sqls[0] == "SET TRANSACTION READ ONLY"
    assert "d.site_id = ANY(%s)" in sqls[2] and params[0][-1] == [SITE_A]
    assert "d.site_id = ANY(%s)" in sqls[3] and params[1][-1] == [SITE_A]
    assert "d.site_id = ANY(%s)" in sqls[4] and params[2][-1] == [SITE_A]
    assert "q.device_id IS NULL" not in sqls[4]

    # Tenant-wide DATA_ENG (allow_all_sites=True, site_ids=None) includes unattributed quarantine
    conn_all = _mock_conn(
        side_effect=[
            Mock(),
            Mock(),
            Mock(fetchone=Mock(return_value=(50, 0.04, 0.1, 0.2, 0))),
            Mock(fetchone=Mock(return_value=(50,))),
            Mock(fetchall=Mock(return_value=[("duplicate_json_key", 3)])),
        ]
    )
    with patch.object(metrics, "query_latest_readings", return_value=[]) as mock_latest_all:
        metrics.query_ingestion_health(
            conn_all,
            tenant_id=TENANT_ID,
            site_ids=None,
            window_hours=24,
            reference_time=REF_TIME,
        )
    assert mock_latest_all.call_args.kwargs["site_ids"] is None
    assert "q.device_id IS NULL OR d.tenant_id = %s" in conn_all.execute.call_args_list[4].args[0]

    # Site-restricted fetch_quarantine_summary excludes unattributed rows even if include_unattributed=True
    conn_q = _mock_conn(
        side_effect=[
            Mock(),
            Mock(),
            Mock(fetchall=Mock(return_value=[("schema_error", 1)])),
            Mock(fetchall=Mock(return_value=[])),
            Mock(fetchone=Mock(return_value=(9,))),
        ]
    )
    q_res = queries.fetch_quarantine_summary(
        conn_q,
        tenant_id=TENANT_ID,
        site_ids=(SITE_A,),
        include_unattributed=True,
        hours=24,
        limit=10,
        reference_time=REF_TIME,
    )
    assert q_res["total_quarantined"] == 1
    q_sqls = [c.args[0] for c in conn_q.execute.call_args_list]
    assert "d.site_id = ANY(%s)" in q_sqls[2] and "q.device_id IS NULL" not in q_sqls[2]
    assert "d.site_id = ANY(%s)" in q_sqls[4]


def test_321a_scope2_direct_sql_boundary_site_predicates_for_readings_and_troubleshooting() -> None:
    from analytics import readings

    # 1. query_latest_readings SQL boundary
    conn_lat = _mock_conn(side_effect=[Mock(), Mock(), Mock(fetchall=Mock(return_value=[]))])
    readings.query_latest_readings(
        conn_lat, tenant_id=TENANT_ID, site_ids=(SITE_A,), reference_time=REF_TIME
    )
    lat_sql = conn_lat.execute.call_args_list[2].args[0]
    lat_params = conn_lat.execute.call_args_list[2].args[1]
    assert conn_lat.execute.call_args_list[0].args[0] == "SET TRANSACTION READ ONLY"
    assert "d.tenant_id = %s" in lat_sql and "d.site_id = ANY(%s)" in lat_sql
    assert TENANT_ID in lat_params and [SITE_A] in lat_params

    # 2. query_historical_readings SQL boundary
    conn_hist = _mock_conn(side_effect=[Mock(), Mock(), Mock(fetchall=Mock(return_value=[]))])
    readings.query_historical_readings(
        conn_hist,
        tenant_id=TENANT_ID,
        start_time=REF_TIME - timedelta(hours=1),
        end_time=REF_TIME,
        site_ids=(SITE_A,),
    )
    hist_sql = conn_hist.execute.call_args_list[2].args[0]
    hist_params = conn_hist.execute.call_args_list[2].args[1]
    assert conn_hist.execute.call_args_list[0].args[0] == "SET TRANSACTION READ ONLY"
    assert "d.tenant_id = %s" in hist_sql and "d.site_id = ANY(%s)" in hist_sql
    assert TENANT_ID in hist_params and [SITE_A] in hist_params

    # 3. fetch_device_troubleshooting SQL boundary
    conn_tb = _mock_conn(side_effect=[Mock(), Mock(), Mock(fetchone=Mock(return_value=None))])
    with pytest.raises(LookupError):
        ops_center.fetch_device_troubleshooting(
            conn_tb,
            tenant_id=TENANT_ID,
            device_id=DEV_1,
            site_ids=(SITE_A,),
            reference_time=REF_TIME,
        )
    tb_sql = conn_tb.execute.call_args_list[2].args[0]
    tb_params = conn_tb.execute.call_args_list[2].args[1]
    assert conn_tb.execute.call_args_list[0].args[0] == "SET TRANSACTION READ ONLY"
    assert "d.tenant_id = %s" in tb_sql and "d.device_id = %s" in tb_sql and "d.site_id = ANY(%s)" in tb_sql
    assert tb_params == (TENANT_ID, DEV_1, [SITE_A])


def test_321a_scope3_fetch_hierarchy_filters_floors_by_authorized_site_ids() -> None:
    floor_a = uuid4()
    conn = _mock_conn(
        side_effect=[
            Mock(),  # SET TRANSACTION READ ONLY
            Mock(),  # statement_timeout
            Mock(fetchone=Mock(return_value=(TENANT_ID, "Tenant"))),
            Mock(fetchall=Mock(return_value=[(SITE_A, "Site A", None)])),
            Mock(fetchall=Mock(return_value=[(BLDG_A, SITE_A, "Building A")])),
            Mock(fetchall=Mock(return_value=[(floor_a, BLDG_A, "Floor 1", 1)])),
            Mock(fetchall=Mock(return_value=[])),
        ]
    )
    h = queries.fetch_hierarchy(conn, tenant_id=TENANT_ID, site_ids=(SITE_A,))
    floor_call = conn.execute.call_args_list[5]
    assert "JOIN public.buildings AS b" in floor_call.args[0]
    assert "b.site_id = ANY(%s)" in floor_call.args[0]
    assert floor_call.args[1] == (TENANT_ID, [SITE_A])
    assert list(h["floors"].keys()) == [floor_a]


def test_321a_scope4_pagination_cursor_bound_to_effective_site_ids() -> None:
    from analytics import readings

    start = REF_TIME - timedelta(hours=1)
    fp_a = readings._filter_fingerprint(
        tenant_id=TENANT_ID,
        site_id=None,
        site_ids=(SITE_A,),
        building_id=None,
        floor_id=None,
        room_id=None,
        device_id=None,
        device_type=None,
        start_time=start,
        end_time=REF_TIME,
        ascending=False,
    )
    cursor = readings.encode_cursor(REF_TIME - timedelta(minutes=10), uuid4(), fp_a)

    # Replay under SITE_A succeeds
    conn_ok = _mock_conn(side_effect=[Mock(), Mock(), Mock(fetchall=Mock(return_value=[]))])
    readings.query_historical_readings(
        conn_ok, tenant_id=TENANT_ID, start_time=start, end_time=REF_TIME, site_ids=(SITE_A,), cursor=cursor
    )

    # Replay under SITE_B or None (different scope) is rejected before SQL executes
    for wrong_sites in ((SITE_B,), None):
        conn_bad = _mock_conn()
        with pytest.raises(ValueError, match="Cursor does not match current query filters"):
            readings.query_historical_readings(
                conn_bad, tenant_id=TENANT_ID, start_time=start, end_time=REF_TIME, site_ids=wrong_sites, cursor=cursor
            )
        conn_bad.execute.assert_not_called()


def test_321a_scope5_fetch_quarantine_summary_fails_closed_without_tenant_id() -> None:
    conn = _mock_conn()
    with pytest.raises(ValueError, match="tenant_id is required"):
        queries.fetch_quarantine_summary(conn, hours=24, limit=10, reference_time=REF_TIME)
    conn.execute.assert_not_called()


def test_321a_scope6_room_id_validated_against_authorized_site_scope() -> None:
    reg = ToolRegistry()
    spec = reg.get("devices.list_fleet_status")
    room_a = uuid4()
    room_b = uuid4()
    auth_a = _auth(UserRole.MAINTENANCE, allowed_site_ids=(SITE_A,))

    # Authorized room in SITE_A -> succeeds
    conn_ok = _mock_conn(side_effect=[Mock(), Mock(), Mock(fetchone=Mock(return_value=(SITE_A,)))])
    with patch.object(queries, "fetch_devices", return_value={"total": 1, "devices": [{"device_code": "TEMP-01", "freshness_status": "fresh"}]}) as mock_fd:
        res = execute_verified_tool(conn_ok, spec, auth_a, reg.validate_args("devices.list_fleet_status", {"room_id": room_a}), reference_time=REF_TIME)
    assert res.row_count == 1
    assert mock_fd.call_args.kwargs["site_ids"] == (SITE_A,)

    # Unauthorized room in SITE_B -> ScopeAuthorizationError before fetch_devices
    conn_unauth = _mock_conn(side_effect=[Mock(), Mock(), Mock(fetchone=Mock(return_value=(SITE_B,)))])
    with patch.object(queries, "fetch_devices") as mock_fd_bad:
        with pytest.raises(ScopeAuthorizationError, match="room is outside authorized site scope"):
            execute_verified_tool(conn_unauth, spec, auth_a, reg.validate_args("devices.list_fleet_status", {"room_id": room_b}), reference_time=REF_TIME)
    mock_fd_bad.assert_not_called()

    # Missing room -> ScopeAuthorizationError before fetch_devices
    conn_missing = _mock_conn(side_effect=[Mock(), Mock(), Mock(fetchone=Mock(return_value=None))])
    with patch.object(queries, "fetch_devices") as mock_fd_miss:
        with pytest.raises(ScopeAuthorizationError, match="room is outside authorized site scope"):
            execute_verified_tool(conn_missing, spec, auth_a, reg.validate_args("devices.list_fleet_status", {"room_id": uuid4()}), reference_time=REF_TIME)
    mock_fd_miss.assert_not_called()


def test_scope_g_partial_failure_isolation_with_real_executor() -> None:
    orch = DeterministicAgentOrchestrator(tool_executor=execute_verified_tool)
    fake_ov = {
        "fleet": {"total": 10, "fresh": 9, "stale": 1, "never_seen": 0, "clock_anomaly": 0, "reporting_pct": 90.0},
        "energy": {"feeder_power_w": 4500.0},
        "occupancy": {"occupied_rooms": 3, "monitored_rooms": 5, "occupancy_rate_pct": 60.0},
        "quarantine": {"redacted_for_role": True},
        "insights": [],
    }
    with (
        patch.object(queries, "fetch_overview", return_value=fake_ov),
        patch.object(bi_intelligence, "fetch_business_impact", side_effect=psycopg.errors.QueryCanceled("timeout")),
    ):
        res = orch.handle_request(
            Mock(),
            AgentAskRequest(question_id="exec-readiness-posture"),
            _auth(UserRole.OWNER),
            reference_time=REF_TIME,
        )
    assert res.answer_status is AnswerStatus.PARTIAL_ANSWER
    assert any(s.tool_id == "ops.get_building_status" and s.status == "ok" for s in res.sources)
    assert any(s.tool_id == "ops.list_active_actions" and s.status == "timeout" for s in res.sources)
    assert "9 of 10" in res.direct_answer and "timed out" in res.direct_answer.lower()


def test_321c_trusted_tenant_wide_data_eng_orchestrator_access() -> None:
    from pydantic import ValidationError

    orch = DeterministicAgentOrchestrator(tool_executor=execute_verified_tool)
    fake_ih = IngestionHealthReport(
        tenant_id=TENANT_ID,
        window_hours=2,
        window_start=REF_TIME - timedelta(hours=2),
        window_end=REF_TIME,
        persisted_telemetry_count=480,
        dedup_processed_count=480,
        tenant_or_unattributed_quarantined_count=4,
        total_handled_count=484,
        acceptance_rate_pct=99.17,
        rejection_rate_pct=0.83,
        quarantine_by_reason=(("duplicate_json_key", 4),),
        p50_lag_seconds=0.05,
        p95_lag_seconds=0.14,
        max_lag_seconds=0.32,
        negative_lag_count=0,
        fleet_total=20,
        fleet_fresh=18,
        fleet_stale=2,
        fleet_never_seen=0,
        fleet_clock_anomaly=0,
        fleet_reporting_ratio=0.9,
    )

    # Trusted server-side context with role=DATA_ENG, allowed_site_ids=(), allow_all_sites=True
    trusted_wide = _auth(UserRole.DATA_ENG, allowed_site_ids=(), allow_all_sites=True)
    with patch.object(metrics, "query_ingestion_health", return_value=fake_ih) as mock_ih:
        res = orch.handle_request(
            Mock(),
            AgentAskRequest(question="What are the pipeline health acceptance rate and p95 ingestion lag?"),
            trusted_wide,
            reference_time=REF_TIME,
        )

    assert res.answer_status is AnswerStatus.ANSWERED
    assert res.sources[0].tool_id == "reports.get_pipeline_health"
    assert mock_ih.call_args.kwargs["tenant_id"] == TENANT_ID
    assert mock_ih.call_args.kwargs["site_ids"] is None
    assert "99.17%" in res.direct_answer and "0.14s" in res.direct_answer

    # External request cannot grant allow_all_sites=True
    with pytest.raises(ValidationError):
        AgentAskRequest.model_validate(
            {"question": "Show pipeline health", "allow_all_sites": True}
        )


def test_33_operator_questions_alert_evidence_and_unavailable_info() -> None:
    orch = DeterministicAgentOrchestrator(tool_executor=execute_verified_tool)
    op_auth = _auth(UserRole.FACILITY_MGR, allowed_site_ids=(SITE_A,))

    # 1. "Why did this alert appear?" with active alert -> identifies actual alert & supporting evidence
    with patch.object(
        bi_intelligence,
        "fetch_business_impact",
        return_value={
            "decisions": [
                {
                    "severity": "critical",
                    "category": "thermal_risk",
                    "title": "Server Room Thermal Threshold Exceedance",
                    "evidence": "Measured live temperatures: A105 Server Room (23.4°C).",
                    "recommended_action": "Inspect server-room cooling setpoint.",
                }
            ]
        },
    ):
        res_alert = orch.handle_request(
            Mock(),
            AgentAskRequest(question="Why did this alert appear?"),
            op_auth,
            reference_time=REF_TIME,
        )
    assert res_alert.answer_status is AnswerStatus.ANSWERED
    assert "Server Room Thermal Threshold Exceedance" in res_alert.direct_answer
    assert "23.4°C" in res_alert.direct_answer

    # 2. "Why did this alert appear?" with 0 active alerts -> honest guidance to select an alert/device
    with patch.object(bi_intelligence, "fetch_business_impact", return_value={"decisions": []}):
        res_none = orch.handle_request(
            Mock(),
            AgentAskRequest(question="Why did this alert appear?"),
            op_auth,
            reference_time=REF_TIME,
        )
    assert res_none.answer_status is AnswerStatus.ANSWERED
    assert "0 active operational issues" in res_none.direct_answer
    assert "select it" in res_none.direct_answer.lower()

    # 3. "What information is unavailable?" -> reports actual unsupported domains, zero fabricated tool calls
    conn = _mock_conn()
    res_unavail = orch.handle_request(
        conn,
        AgentAskRequest(question="What information is unavailable?"),
        op_auth,
        reference_time=REF_TIME,
    )
    assert res_unavail.answer_status is AnswerStatus.ABSTAINED_MISSING_DATA
    assert len(res_unavail.sources) == 0
    assert len(res_unavail.abstentions) >= 4
    assert "crm" in res_unavail.direct_answer.lower()
    assert "erp" in res_unavail.direct_answer.lower()
    conn.execute.assert_not_called()
