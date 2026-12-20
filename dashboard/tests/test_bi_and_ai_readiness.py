"""Unit tests for BI decision engine and AI readiness catalog/tool contracts."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest

from analytics.metrics import IngestionHealthReport
from dashboard import ai_readiness, bi_intelligence, queries


TENANT_ID = uuid4()
REF_TIME = datetime(2026, 5, 6, 12, 0, 0, tzinfo=UTC)


def _sample_impact_mocks():
    room_srv = str(uuid4())
    room_off = str(uuid4())
    overview = {
        "fleet": {
            "total": 10,
            "fresh": 8,
            "stale": 1,
            "never_seen": 1,
            "clock_anomaly": 0,
            "reporting_pct": 80.0,
        },
        "quarantine": {
            "total_quarantined": 2,
            "total_accepted": 98,
            "acceptance_rate_pct": 98.0,
            "by_reason": [{"rejection_reason": "duplicate_json_key", "count": 2}],
        },
        "rooms": [
            {
                "room_id": room_srv,
                "room_name": "A105 Server Room",
                "building_name": "Building A",
                "room_type": "server_room",
                "temperature_c": 23.4,
                "device_count": 3,
                "fresh_count": 3,
                "stale_count": 0,
                "never_seen_count": 0,
                "occupied": None,
            },
            {
                "room_id": room_off,
                "room_name": "A101 Office",
                "building_name": "Building A",
                "room_type": "office",
                "temperature_c": 25.1,
                "device_count": 4,
                "fresh_count": 3,
                "stale_count": 1,
                "never_seen_count": 0,
                "occupied": False,
            },
        ],
    }
    health = IngestionHealthReport(
        tenant_id=TENANT_ID,
        window_hours=2,
        window_start=REF_TIME - timedelta(hours=2),
        window_end=REF_TIME,
        persisted_telemetry_count=98,
        dedup_processed_count=98,
        tenant_or_unattributed_quarantined_count=2,
        total_handled_count=100,
        acceptance_rate_pct=98.0,
        rejection_rate_pct=2.0,
        quarantine_by_reason=(("duplicate_json_key", 2),),
        p50_lag_seconds=0.04,
        p95_lag_seconds=0.12,
        max_lag_seconds=0.31,
        negative_lag_count=0,
        fleet_total=10,
        fleet_fresh=8,
        fleet_stale=1,
        fleet_never_seen=1,
        fleet_clock_anomaly=0,
        fleet_reporting_ratio=0.8,
    )
    energy = {
        "total_feeder_energy_kwh": 18.4,
        "total_counter_resets": 1,
        "meters": [{"device_code": "ENERGY-001", "delta_energy_kwh": 18.4}],
        "end_use": {
            "hvac_avg_power_w": 920.0,
            "hvac_peak_power_w": 1200.0,
            "lighting_avg_power_w": 85.0,
            "lighting_peak_power_w": 120.0,
        },
    }
    env_hvac = {
        "avg_temp_c": 24.2,
        "min_temp_c": 22.0,
        "max_temp_c": 25.1,
        "avg_humidity_pct": 46.0,
        "avg_air_quality": 490.0,
        "air_quality_unit": "unknown",
        "hvac_cooling_duty_pct": 66.7,
        "server_temp_exceedances": 3,
        "rooms": [],
    }
    occ_cov = {
        "window_start": (REF_TIME - timedelta(hours=2)).isoformat(),
        "window_end": REF_TIME.isoformat(),
        "bucket_minutes": 5,
        "room_buckets_observed": 24,
        "room_buckets_occupied": 10,
        "deduplicated_occupancy_rate_pct": 41.67,
        "total_downtime_gaps": 2,
        "devices": [
            {"device_code": "TEMP-009", "gap_count": 2, "coverage_ratio": 0.72},
        ],
    }
    devices_resp = {
        "devices": [
            {
                "device_code": "HVAC-001",
                "device_type": "hvac",
                "room_id": room_off,
                "freshness_status": "fresh",
                "latest_measurements": {"power": 950.0, "mode": "cool"},
            },
            {
                "device_code": "LIGHT-001",
                "device_type": "smart_lighting",
                "room_id": room_off,
                "freshness_status": "fresh",
                "latest_measurements": {"power": 60.0, "light_status": True},
            },
            {
                "device_code": "TEMP-009",
                "device_type": "environmental_sensor",
                "room_id": room_srv,
                "freshness_status": "stale",
                "latest_measurements": {"temperature": 23.4},
            },
        ]
    }
    return overview, health, energy, env_hvac, occ_cov, devices_resp


def test_fetch_business_impact_produces_evidence_based_decisions_without_fake_savings() -> None:
    overview, health, energy, env_hvac, occ_cov, devices_resp = _sample_impact_mocks()
    with (
        patch.object(queries, "fetch_overview", return_value=overview),
        patch.object(bi_intelligence, "query_ingestion_health", return_value=health),
        patch.object(bi_intelligence, "query_energy_analytics", return_value=energy),
        patch.object(bi_intelligence, "query_environment_hvac_analytics", return_value=env_hvac),
        patch.object(bi_intelligence, "query_occupancy_and_coverage", return_value=occ_cov),
        patch.object(queries, "fetch_devices", return_value=devices_resp),
    ):
        res = bi_intelligence.fetch_business_impact(
            Mock(), tenant_id=TENANT_ID, hours=2, reference_time=REF_TIME
        )

    assert 0.0 <= res["readiness"]["score"] <= 100.0
    assert res["waste_summary"]["affected_rooms_count"] == 1
    assert res["waste_summary"]["total_avoidable_load_w"] == 1010.0
    assert "not configured" in res["waste_summary"]["financial_savings_note"].lower()
    assert res["thermal_summary"]["server_exceedance_count"] == 1
    assert res["thermal_summary"]["comfort_drift_count"] == 1
    assert res["environment_hvac"]["air_quality_unit"] == "unknown (unratified)"
    assert res["asset_health"]["predictive_maintenance_status"] == "unavailable"
    decision_ids = {d["id"] for d in res["decisions"]}
    assert decision_ids == {
        "impact-server-thermal",
        "impact-unoccupied-energy",
        "impact-asset-visibility",
        "impact-comfort-drift",
        "impact-data-quality",
    }
    assert all("not configured" in d["financial_savings_note"].lower() for d in res["decisions"])


def test_ai_readiness_catalog_contracts_and_deterministic_preview() -> None:
    catalog = ai_readiness.get_ai_readiness_catalog()
    assert catalog["agent_live_llm_enabled"] is False
    assert len(catalog["questions"]) >= 8
    assert len(catalog["tool_contracts"]) == 7
    assert all(t["read_only"] is True and t["mutation_allowed"] is False for t in catalog["tool_contracts"])

    # Verify predictive maintenance is explicitly separated from anomaly detection.
    boundaries = {b["capability"]: b["status"] for b in catalog["capability_boundaries"]}
    assert any("Anomaly" in k and v == "offline_scaffold_pending_approval" for k, v in boundaries.items())
    assert any("Predictive" in k and v == "explicitly_excluded" for k, v in boundaries.items())

    overview, health, energy, env_hvac, occ_cov, devices_resp = _sample_impact_mocks()
    with (
        patch.object(queries, "fetch_overview", return_value=overview),
        patch.object(bi_intelligence, "query_ingestion_health", return_value=health),
        patch.object(bi_intelligence, "query_energy_analytics", return_value=energy),
        patch.object(bi_intelligence, "query_environment_hvac_analytics", return_value=env_hvac),
        patch.object(bi_intelligence, "query_occupancy_and_coverage", return_value=occ_cov),
        patch.object(queries, "fetch_devices", return_value=devices_resp),
    ):
        for q in catalog["questions"]:
            preview = ai_readiness.execute_catalog_preview(
                Mock(),
                question_id=q["id"],
                tenant_id=TENANT_ID,
                hours=2,
                reference_time=REF_TIME,
            )
            assert preview["llm_used"] is False
            assert preview["execution_mode"] == "deterministic_read_only_sql"
            assert preview["tool_invoked"] == q["mapped_tool"]
            assert preview["answer_summary"]
            assert len(preview["evidence"]) >= 1
            assert preview["provenance"]["simulated"] is True

    with pytest.raises(ValueError, match="Unknown catalog question_id"):
        ai_readiness.execute_catalog_preview(
            Mock(), question_id="does-not-exist", tenant_id=TENANT_ID
        )
