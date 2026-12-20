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
        patch.object(queries, "fetch_quarantine_summary", return_value=sample),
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

        # Non-read methods rejected -> 405
        req = urllib.request.Request(f"{base}/api/demo/overview", method="POST")
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req, timeout=5)
        assert exc.value.code == 405
