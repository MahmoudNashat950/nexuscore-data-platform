import json
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager
from unittest.mock import Mock, patch

import pytest

from dashboard import ai_readiness, bi_intelligence, ops_center, queries, server


def _mock_pool():
    pool = Mock()
    conn = Mock()
    conn.execute.return_value.fetchone.return_value = (1,)
    cm = Mock()
    cm.__enter__ = Mock(return_value=conn)
    cm.__exit__ = Mock(return_value=False)
    pool.connection.return_value = cm
    return pool


@contextmanager
def _running_server():
    httpd = server.create_server("127.0.0.1", 0, db_pool=_mock_pool())
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2.0)


def test_serves_static_index_and_blocks_traversal():
    with _running_server() as base:
        with urllib.request.urlopen(f"{base}/", timeout=5) as res:
            html = res.read().decode("utf-8")
            assert res.status == 200
            assert "SIMULATED DEMO DATA" in html

        with urllib.request.urlopen(f"{base}/static/app.js", timeout=5) as res:
            assert res.status == 200
            assert "javascript" in res.headers["Content-Type"]

        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(f"{base}/static/../server.py", timeout=5)
        assert exc.value.code == 404


def test_api_endpoints_return_json_and_validate_params():
    sample = {"ok": True, "provenance": queries.DEMO_PROVENANCE}
    sample_export = {
        "body": json.dumps(sample).encode("utf-8"),
        "content_type": "application/json; charset=utf-8",
        "filename": "nexuscore_simulated_telemetry_export.json",
        "returned_rows": 1,
        "truncated": False,
    }
    with (
        patch.object(queries, "fetch_overview", return_value=sample),
        patch.object(queries, "fetch_trends", return_value=sample),
        patch.object(queries, "fetch_devices", return_value=sample),
        patch.object(queries, "fetch_quarantine_summary", return_value=sample) as mock_quarantine,
        patch.object(queries, "fetch_advanced_analytics", return_value=sample),
        patch.object(bi_intelligence, "fetch_business_impact", return_value=sample),
        patch.object(ai_readiness, "execute_catalog_preview", return_value=sample),
        patch.object(ops_center, "fetch_device_troubleshooting", return_value=sample),
        patch.object(ops_center, "fetch_commissioning_readiness", return_value=sample),
        patch.object(ops_center, "export_bounded_telemetry", return_value=sample_export),
        _running_server() as base,
    ):
        for ep in (
            "/api/demo/health",
            "/api/demo/overview",
            "/api/demo/trends?hours=2&bucket_minutes=5",
            "/api/demo/devices?freshness=fresh&search=TEMP",
            "/api/demo/quarantine?hours=24&limit=10",
            "/api/demo/analytics?hours=2&freshness_threshold=30",
            "/api/demo/business-impact?hours=2&freshness_threshold=30",
            "/api/demo/ai-catalog",
            "/api/demo/ai-preview?question_id=exec-readiness-posture&hours=2",
            "/api/demo/device-detail?device_id=00000000-0000-4000-8000-000000000001&hours=24",
            "/api/demo/commissioning?freshness_threshold=30",
            "/api/demo/export?format=json&hours=24&limit=100",
        ):
            with urllib.request.urlopen(f"{base}{ep}", timeout=5) as res:
                assert res.status == 200
                assert res.headers["Cache-Control"] == "no-store"
                data = json.loads(res.read().decode("utf-8"))
                assert data["provenance"]["mode"] == "simulated_demo"

        # Invalid UUID / out-of-range params -> 400
        for bad in (
            "/api/demo/overview?building_id=not-a-uuid",
            "/api/demo/trends?hours=99",
            "/api/demo/devices?freshness=invalid",
            "/api/demo/devices?device_type=unknown",
            "/api/demo/analytics?hours=0",
            "/api/demo/analytics?hours=48",
            "/api/demo/analytics?building_id=bad-uuid",
            "/api/demo/business-impact?hours=0",
            "/api/demo/ai-preview",
            "/api/demo/device-detail",
            "/api/demo/device-detail?device_id=not-a-uuid",
            "/api/demo/export?format=xlsx",
            "/api/demo/export?hours=9999",
            "/api/demo/export?limit=9999",
        ):
            with pytest.raises(urllib.error.HTTPError) as exc:
                urllib.request.urlopen(f"{base}{bad}", timeout=5)
            assert exc.value.code == 400

        # Verify /api/demo/quarantine forwarded server-bound tenant_id (never None)
        assert mock_quarantine.called
        assert mock_quarantine.call_args.kwargs["tenant_id"] is not None
        assert mock_quarantine.call_args.kwargs["include_unattributed"] is True

        # Non-read methods rejected -> 405
        req = urllib.request.Request(f"{base}/api/demo/overview", method="POST")
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req, timeout=5)
        assert exc.value.code == 405


def test_quarantine_route_exercises_real_fail_closed_validation_with_server_tenant():
    from datetime import UTC, datetime
    from uuid import uuid4

    qid = uuid4()
    pool = Mock()
    conn = Mock()
    tx = Mock()
    tx.__enter__ = Mock(return_value=tx)
    tx.__exit__ = Mock(return_value=False)
    conn.transaction.return_value = tx
    conn.execute.side_effect = [
        Mock(),  # SET TRANSACTION READ ONLY
        Mock(),  # statement_timeout
        Mock(fetchall=Mock(return_value=[("duplicate_json_key", 2)])),
        Mock(fetchall=Mock(return_value=[(qid, None, None, "duplicate_json_key", datetime(2026, 5, 6, 11, 55, tzinfo=UTC))])),
        Mock(fetchone=Mock(return_value=(98,))),
    ]
    cm = Mock()
    cm.__enter__ = Mock(return_value=conn)
    cm.__exit__ = Mock(return_value=False)
    pool.connection.return_value = cm

    httpd = server.create_server("127.0.0.1", 0, db_pool=pool)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        # Real queries.fetch_quarantine_summary runs without patching; would return HTTP 400 if tenant_id omitted.
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/demo/quarantine?hours=24&limit=10", timeout=5) as res:
            assert res.status == 200
            data = json.loads(res.read().decode("utf-8"))
            assert data["total_quarantined"] == 2
            assert data["total_accepted"] == 98
            assert data["acceptance_rate_pct"] == 98.0
            assert data["provenance"]["mode"] == "simulated_demo"
        sqls = [c.args[0] for c in conn.execute.call_args_list]
        assert sqls[0] == "SET TRANSACTION READ ONLY"
        assert "d.tenant_id = %s" in sqls[2]
        assert "d.tenant_id = %s" in sqls[4]
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2.0)


def test_agent_ask_post_endpoint_enforces_trust_boundary_validation_and_states():
    from uuid import uuid4

    from nexuscore_ingestion.provision import SITE_ID, TENANT_ID

    other_site = uuid4()
    other_bldg = uuid4()

    def _post(base: str, payload: object, *, content_type: str = "application/json", raw: bytes | None = None):
        data = raw if raw is not None else json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            f"{base}/api/demo/agent/ask",
            data=data,
            headers={"Content-Type": content_type},
            method="POST",
        )
        return urllib.request.urlopen(req, timeout=5)

    fake_ov = {
        "fleet": {"total": 10, "fresh": 9, "stale": 1, "never_seen": 0, "clock_anomaly": 0, "reporting_pct": 90.0},
        "energy": {"feeder_power_w": 5200.0},
        "occupancy": {"occupied_rooms": 4, "monitored_rooms": 8, "occupancy_rate_pct": 50.0},
        "quarantine": {"redacted_for_role": True},
        "insights": [],
    }

    with (
        patch.object(queries, "fetch_overview", return_value=fake_ov) as mock_ov,
        _running_server() as base,
    ):
        # 1. Valid operator question -> 200 Answered, server-bound tenant_id & site_ids=(SITE_ID,)
        with _post(base, {"question": "Is the building operating normally?", "hours": 2}) as res:
            assert res.status == 200
            assert res.headers["Cache-Control"] == "no-store"
            body = json.loads(res.read().decode("utf-8"))
            assert body["answer_status"] == "answered"
            assert body["llm_used"] is False
            assert body["provenance"]["simulated"] is True
            assert "9 of 10" in body["direct_answer"]
        assert mock_ov.call_args.kwargs["tenant_id"] == TENANT_ID
        assert mock_ov.call_args.kwargs["site_ids"] == (SITE_ID,)
        assert mock_ov.call_args.kwargs["include_quarantine"] is False

        # 2. Honest unavailable-information inquiry -> 200 abstained_missing_data, zero sources
        with _post(base, {"question": "What information is unavailable?"}) as res:
            body = json.loads(res.read().decode("utf-8"))
            assert body["answer_status"] == "abstained_missing_data"
            assert body["sources"] == []
            assert len(body["abstentions"]) >= 4

        # 3. Greeting / unclear -> 200 abstained_missing_data with clarification_required
        with _post(base, {"question": "Hello?"}) as res:
            body = json.loads(res.read().decode("utf-8"))
            assert body["answer_status"] == "abstained_missing_data"
            assert body["abstentions"][0]["category"] == "clarification_required"

        # 4. Scope-injection & malformed payloads -> 400
        for bad_payload in (
            {"question": "Status?", "tenant_id": str(uuid4())},
            {"question": "Status?", "role": "data_eng"},
            {"question": "Status?", "allow_all_sites": True},
            {"question": "Status?", "allowed_site_ids": [str(uuid4())]},
            {"question": "   "},
            {},
        ):
            with pytest.raises(urllib.error.HTTPError) as exc:
                _post(base, bad_payload)
            assert exc.value.code == 400

        # Non-JSON Content-Type & oversized body -> 400
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post(base, {"question": "Status?"}, content_type="text/plain")
        assert exc.value.code == 400
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post(base, {}, raw=b"{" + b"x" * 9000 + b"}")
        assert exc.value.code == 400

    # 5. Unauthorized building_id (belongs to other_site) -> abstained_unauthorized before fetch_overview
    pool = Mock()
    conn = Mock()
    tx = Mock()
    tx.__enter__ = Mock(return_value=tx)
    tx.__exit__ = Mock(return_value=False)
    conn.transaction.return_value = tx
    conn.execute.side_effect = [Mock(), Mock(), Mock(fetchone=Mock(return_value=(other_site,)))]
    cm = Mock()
    cm.__enter__ = Mock(return_value=conn)
    cm.__exit__ = Mock(return_value=False)
    pool.connection.return_value = cm

    httpd = server.create_server("127.0.0.1", 0, db_pool=pool)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        with patch.object(queries, "fetch_overview") as mock_ov_unauth:
            with _post(
                f"http://127.0.0.1:{port}",
                {"question": "Is the building operating normally?", "building_id": str(other_bldg)},
            ) as res:
                body = json.loads(res.read().decode("utf-8"))
                assert body["answer_status"] == "abstained_unauthorized"
                assert "outside authorized site scope" in body["direct_answer"].lower()
            mock_ov_unauth.assert_not_called()
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2.0)
