"""Local-only read-only HTTP server for the NexusCore Dashboard Demo."""

from __future__ import annotations

import argparse
import json
import logging
import math
import mimetypes
import os
import signal
import threading
from datetime import UTC, datetime, timedelta
from functools import partial
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse
from uuid import UUID

from psycopg_pool import ConnectionPool

from pydantic import ValidationError

from agent.contracts import AgentAskRequest, TrustedAuthContext, UserRole
from agent.orchestrator import DeterministicAgentOrchestrator
from analytics.readings import DEFAULT_FRESHNESS_SECONDS, MEASUREMENT_UNITS
from dashboard import ai_readiness, bi_intelligence, demo_feeder, ops_center, queries
from nexuscore_ingestion.config import settings
from nexuscore_ingestion.database import _configure_connection
from nexuscore_ingestion.provision import SITE_ID, TENANT_ID
from nexuscore_ingestion.repositories import quarantine as quarantine_repo
from nexuscore_ingestion.repositories import telemetry as telemetry_repo


logger = logging.getLogger(__name__)
STATIC_DIR = (Path(__file__).resolve().parent / "static").resolve()
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".json": "application/json; charset=utf-8",
}


class BadRequestError(ValueError):
    """Raised when an HTTP query parameter is invalid."""


def _parse_optional_uuid(params: dict[str, list[str]], key: str) -> UUID | None:
    raw = params.get(key, [None])[0]
    if raw is None or raw.strip() == "":
        return None
    try:
        return UUID(raw.strip())
    except ValueError as exc:
        raise BadRequestError(f"Invalid UUID for '{key}'") from exc


def _parse_int_param(
    params: dict[str, list[str]],
    key: str,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    raw = params.get(key, [None])[0]
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise BadRequestError(f"'{key}' must be an integer") from exc
    if value < minimum or value > maximum:
        raise BadRequestError(f"'{key}' must be between {minimum} and {maximum}")
    return value


def _parse_positive_float_param(
    params: dict[str, list[str]],
    key: str,
    default: float,
    maximum: float = 86_400.0,
) -> float:
    raw = params.get(key, [None])[0]
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw.strip())
    except ValueError as exc:
        raise BadRequestError(f"'{key}' must be a number") from exc
    if not math.isfinite(value) or value <= 0 or value > maximum:
        raise BadRequestError(f"'{key}' must be finite and between 0 and {maximum}")
    return value


def _parse_optional_device_type(params: dict[str, list[str]]) -> str | None:
    raw = params.get("device_type", [None])[0]
    if raw is None or raw.strip() == "":
        return None
    value = raw.strip()
    if value not in MEASUREMENT_UNITS:
        raise BadRequestError(f"Unsupported device_type '{value}'")
    return value


def _parse_optional_freshness(params: dict[str, list[str]]) -> str | None:
    raw = params.get("freshness", [None])[0]
    if raw is None or raw.strip() == "":
        return None
    value = raw.strip()
    if value not in {"fresh", "stale", "never_seen", "clock_anomaly"}:
        raise BadRequestError(f"Unsupported freshness '{value}'")
    return value


def _parse_optional_search(params: dict[str, list[str]]) -> str | None:
    raw = params.get("search", [None])[0]
    if raw is None:
        return None
    value = raw.strip()
    if len(value) > 100:
        raise BadRequestError("'search' must be 100 characters or fewer")
    return value or None


MAX_AGENT_POST_BYTES = 8192


def make_handler(
    *,
    db_pool: Any,
    tenant_id: UUID = TENANT_ID,
    site_id: UUID = SITE_ID,
) -> type[BaseHTTPRequestHandler]:
    agent_orchestrator = DeterministicAgentOrchestrator()
    demo_agent_auth = TrustedAuthContext(
        user_id="demo-operator",
        role=UserRole.FACILITY_MGR,
        tenant_id=tenant_id,
        allowed_site_ids=(site_id,),
        allow_all_sites=False,
        demo_mode=True,
    )

    class DashboardHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: object) -> None:
            logger.info("%s - %s", self.address_string(), fmt % args)

        def _send_bytes(
            self,
            status: HTTPStatus,
            body: bytes,
            content_type: str,
            *,
            cache_control: str = "no-store",
            extra_headers: dict[str, str] | None = None,
            head_only: bool = False,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache_control)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            if extra_headers:
                for hk, hv in extra_headers.items():
                    self.send_header(hk, hv)
            self.end_headers()
            if not head_only:
                self.wfile.write(body)

        def _send_json(
            self,
            status: HTTPStatus,
            payload: dict[str, Any],
            *,
            head_only: bool = False,
        ) -> None:
            encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            self._send_bytes(
                status,
                encoded,
                "application/json; charset=utf-8",
                cache_control="no-store",
                head_only=head_only,
            )

        def _send_static(self, rel_path: str, *, head_only: bool = False) -> None:
            decoded = unquote(rel_path).lstrip("/")
            if not decoded or "\x00" in decoded or "\\" in decoded:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"}, head_only=head_only)
                return
            candidate = (STATIC_DIR / decoded).resolve()
            if not candidate.is_relative_to(STATIC_DIR) or not candidate.is_file():
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"}, head_only=head_only)
                return
            ext = candidate.suffix.lower()
            ctype = CONTENT_TYPES.get(ext) or mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
            self._send_bytes(
                HTTPStatus.OK,
                candidate.read_bytes(),
                ctype,
                cache_control="no-cache",
                head_only=head_only,
            )

        def _handle_read(self, *, head_only: bool) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            params = parse_qs(parsed.query, keep_blank_values=False)

            if path == "/" or path == "/index.html":
                self._send_static("index.html", head_only=head_only)
                return
            if path.startswith("/static/"):
                self._send_static(path[len("/static/"):], head_only=head_only)
                return
            if not path.startswith("/api/demo/"):
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"}, head_only=head_only)
                return

            try:
                if path == "/api/demo/health":
                    with db_pool.connection() as conn:
                        conn.execute("SELECT 1").fetchone()
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "status": "ok",
                            "database": "connected",
                            "server_time": datetime.now(UTC).isoformat(),
                            "provenance": queries.DEMO_PROVENANCE,
                        },
                        head_only=head_only,
                    )
                    return

                if path == "/api/demo/overview":
                    building_id = _parse_optional_uuid(params, "building_id")
                    device_type = _parse_optional_device_type(params)
                    threshold = _parse_positive_float_param(
                        params, "freshness_threshold", DEFAULT_FRESHNESS_SECONDS
                    )
                    q_hours = _parse_int_param(params, "quarantine_hours", 24, 1, 168)
                    with db_pool.connection() as conn:
                        payload = queries.fetch_overview(
                            conn,
                            tenant_id=tenant_id,
                            building_id=building_id,
                            device_type=device_type,
                            freshness_threshold_seconds=threshold,
                            quarantine_hours=q_hours,
                        )
                    self._send_json(HTTPStatus.OK, payload, head_only=head_only)
                    return

                if path == "/api/demo/trends":
                    building_id = _parse_optional_uuid(params, "building_id")
                    device_type = _parse_optional_device_type(params)
                    hours = _parse_int_param(params, "hours", 2, 1, 24)
                    bucket_minutes = _parse_int_param(params, "bucket_minutes", 5, 1, 60)
                    with db_pool.connection() as conn:
                        payload = queries.fetch_trends(
                            conn,
                            tenant_id=tenant_id,
                            building_id=building_id,
                            device_type=device_type,
                            hours=hours,
                            bucket_minutes=bucket_minutes,
                        )
                    self._send_json(HTTPStatus.OK, payload, head_only=head_only)
                    return

                if path == "/api/demo/devices":
                    building_id = _parse_optional_uuid(params, "building_id")
                    room_id = _parse_optional_uuid(params, "room_id")
                    device_type = _parse_optional_device_type(params)
                    freshness = _parse_optional_freshness(params)
                    search = _parse_optional_search(params)
                    threshold = _parse_positive_float_param(
                        params, "freshness_threshold", DEFAULT_FRESHNESS_SECONDS
                    )
                    with db_pool.connection() as conn:
                        payload = queries.fetch_devices(
                            conn,
                            tenant_id=tenant_id,
                            building_id=building_id,
                            room_id=room_id,
                            device_type=device_type,
                            freshness=freshness,
                            search=search,
                            freshness_threshold_seconds=threshold,
                        )
                    self._send_json(HTTPStatus.OK, payload, head_only=head_only)
                    return

                if path == "/api/demo/quarantine":
                    hours = _parse_int_param(params, "hours", 24, 1, 168)
                    limit = _parse_int_param(params, "limit", 25, 1, 100)
                    with db_pool.connection() as conn:
                        payload = queries.fetch_quarantine_summary(
                            conn,
                            tenant_id=tenant_id,
                            include_unattributed=True,
                            hours=hours,
                            limit=limit,
                        )
                    self._send_json(HTTPStatus.OK, payload, head_only=head_only)
                    return

                if path == "/api/demo/analytics":
                    building_id = _parse_optional_uuid(params, "building_id")
                    hours = _parse_int_param(params, "hours", 2, 1, 24)
                    threshold = _parse_positive_float_param(
                        params, "freshness_threshold", DEFAULT_FRESHNESS_SECONDS
                    )
                    with db_pool.connection() as conn:
                        payload = queries.fetch_advanced_analytics(
                            conn,
                            tenant_id=tenant_id,
                            building_id=building_id,
                            hours=hours,
                            freshness_threshold_seconds=threshold,
                        )
                    self._send_json(HTTPStatus.OK, payload, head_only=head_only)
                    return

                if path == "/api/demo/business-impact":
                    building_id = _parse_optional_uuid(params, "building_id")
                    hours = _parse_int_param(params, "hours", 2, 1, 24)
                    threshold = _parse_positive_float_param(
                        params, "freshness_threshold", DEFAULT_FRESHNESS_SECONDS
                    )
                    with db_pool.connection() as conn:
                        payload = bi_intelligence.fetch_business_impact(
                            conn,
                            tenant_id=tenant_id,
                            building_id=building_id,
                            hours=hours,
                            freshness_threshold_seconds=threshold,
                        )
                    self._send_json(HTTPStatus.OK, payload, head_only=head_only)
                    return

                if path == "/api/demo/ai-catalog":
                    payload = ai_readiness.get_ai_readiness_catalog()
                    self._send_json(HTTPStatus.OK, payload, head_only=head_only)
                    return

                if path == "/api/demo/ai-preview":
                    raw_qid = params.get("question_id", [None])[0]
                    if not raw_qid or not raw_qid.strip():
                        raise BadRequestError("'question_id' is required")
                    building_id = _parse_optional_uuid(params, "building_id")
                    hours = _parse_int_param(params, "hours", 2, 1, 24)
                    threshold = _parse_positive_float_param(
                        params, "freshness_threshold", DEFAULT_FRESHNESS_SECONDS
                    )
                    with db_pool.connection() as conn:
                        payload = ai_readiness.execute_catalog_preview(
                            conn,
                            question_id=raw_qid.strip(),
                            tenant_id=tenant_id,
                            building_id=building_id,
                            hours=hours,
                            freshness_threshold_seconds=threshold,
                        )
                    self._send_json(HTTPStatus.OK, payload, head_only=head_only)
                    return

                if path == "/api/demo/device-detail":
                    device_id = _parse_optional_uuid(params, "device_id")
                    if device_id is None:
                        raise BadRequestError("'device_id' is required")
                    hours = _parse_int_param(params, "hours", 24, 1, 24)
                    threshold = _parse_positive_float_param(
                        params, "freshness_threshold", DEFAULT_FRESHNESS_SECONDS
                    )
                    with db_pool.connection() as conn:
                        payload = ops_center.fetch_device_troubleshooting(
                            conn,
                            tenant_id=tenant_id,
                            device_id=device_id,
                            hours=hours,
                            freshness_threshold_seconds=threshold,
                        )
                    self._send_json(HTTPStatus.OK, payload, head_only=head_only)
                    return

                if path == "/api/demo/commissioning":
                    building_id = _parse_optional_uuid(params, "building_id")
                    threshold = _parse_positive_float_param(
                        params, "freshness_threshold", DEFAULT_FRESHNESS_SECONDS
                    )
                    with db_pool.connection() as conn:
                        payload = ops_center.fetch_commissioning_readiness(
                            conn,
                            tenant_id=tenant_id,
                            building_id=building_id,
                            freshness_threshold_seconds=threshold,
                        )
                    self._send_json(HTTPStatus.OK, payload, head_only=head_only)
                    return

                if path == "/api/demo/export":
                    raw_fmt = (params.get("format", ["csv"])[0] or "csv").strip().lower()
                    if raw_fmt not in ("csv", "json"):
                        raise BadRequestError("'format' must be 'csv' or 'json'")
                    hours = _parse_int_param(
                        params, "hours", 2, 1, ops_center.MAX_EXPORT_WINDOW_DAYS * 24
                    )
                    limit = _parse_int_param(
                        params, "limit", 500, 1, ops_center.MAX_EXPORT_ROWS
                    )
                    building_id = _parse_optional_uuid(params, "building_id")
                    device_id = _parse_optional_uuid(params, "device_id")
                    device_type = _parse_optional_device_type(params)
                    end_time = datetime.now(UTC)
                    start_time = end_time - timedelta(hours=hours)
                    with db_pool.connection() as conn:
                        exported = ops_center.export_bounded_telemetry(
                            conn,
                            tenant_id=tenant_id,
                            start_time=start_time,
                            end_time=end_time,
                            fmt=raw_fmt,
                            building_id=building_id,
                            device_id=device_id,
                            device_type=device_type,
                            limit=limit,
                        )
                    self._send_bytes(
                        HTTPStatus.OK,
                        exported["body"],
                        exported["content_type"],
                        cache_control="no-store",
                        extra_headers={
                            "Content-Disposition": f'attachment; filename="{exported["filename"]}"',
                            "X-NexusCore-Row-Count": str(exported["returned_rows"]),
                            "X-NexusCore-Truncated": str(exported["truncated"]).lower(),
                        },
                        head_only=head_only,
                    )
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"}, head_only=head_only)
            except LookupError as exc:
                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {"error": str(exc)},
                    head_only=head_only,
                )
            except (BadRequestError, ValueError) as exc:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": str(exc)},
                    head_only=head_only,
                )
            except Exception as exc:  # noqa: BLE001
                logger.error("Dashboard endpoint %s failed: %s", path, type(exc).__name__)
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"error": "Internal server error"},
                    head_only=head_only,
                )

        def do_GET(self) -> None:
            self._handle_read(head_only=False)

        def do_HEAD(self) -> None:
            self._handle_read(head_only=True)

        def _method_not_allowed(self) -> None:
            self._send_json(
                HTTPStatus.METHOD_NOT_ALLOWED,
                {"error": "Read-only demo server supports GET and HEAD only"},
            )

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path != "/api/demo/agent/ask":
                self._method_not_allowed()
                return

            try:
                content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                if content_type != "application/json":
                    raise BadRequestError("Content-Type must be application/json")
                raw_len = self.headers.get("Content-Length")
                if raw_len is None:
                    raise BadRequestError("Content-Length header is required")
                try:
                    length = int(raw_len)
                except ValueError as exc:
                    raise BadRequestError("Invalid Content-Length header") from exc
                if length < 2 or length > MAX_AGENT_POST_BYTES:
                    raise BadRequestError(
                        f"Request body size must be between 2 and {MAX_AGENT_POST_BYTES} bytes"
                    )
                raw_body = self.rfile.read(length)
                try:
                    payload_obj = json.loads(raw_body.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise BadRequestError("Request body must be valid UTF-8 JSON") from exc
                if not isinstance(payload_obj, dict):
                    raise BadRequestError("Request body must be a JSON object")

                try:
                    ask_req = AgentAskRequest.model_validate(payload_obj)
                except ValidationError as exc:
                    raise BadRequestError(
                        f"Invalid agent request: {exc.errors()[0].get('msg', 'validation failed')}"
                    ) from exc

                with db_pool.connection() as conn:
                    agent_resp = agent_orchestrator.handle_request(
                        conn,
                        ask_req,
                        demo_agent_auth,
                    )
                self._send_json(
                    HTTPStatus.OK,
                    agent_resp.model_dump(mode="json"),
                    head_only=False,
                )
            except (BadRequestError, ValueError) as exc:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": str(exc)},
                    head_only=False,
                )
            except Exception as exc:  # noqa: BLE001
                logger.error("Dashboard POST /api/demo/agent/ask failed: %s", type(exc).__name__)
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"error": "Internal server error"},
                    head_only=False,
                )

        do_PUT = _method_not_allowed
        do_PATCH = _method_not_allowed
        do_DELETE = _method_not_allowed

    return DashboardHandler


def create_server(
    host: str,
    port: int,
    *,
    db_pool: Any,
    tenant_id: UUID = TENANT_ID,
    site_id: UUID = SITE_ID,
) -> ThreadingHTTPServer:
    handler_cls = make_handler(db_pool=db_pool, tenant_id=tenant_id, site_id=site_id)
    return ThreadingHTTPServer((host, port), handler_cls)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run NexusCore read-only Dashboard Demo server")
    parser.add_argument("--host", default=os.getenv("DEMO_BIND_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("DEMO_BIND_PORT", "8080")))
    parser.add_argument(
        "--start-feeder",
        action="store_true",
        help="Backfill 2h demo telemetry and run simulated live feeder in a background thread",
    )
    parser.add_argument("--backfill-hours", type=int, default=2)
    parser.add_argument("--tick-seconds", type=float, default=5.0)
    parser.add_argument("--seed", type=int, default=42)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    pool = ConnectionPool(
        conninfo=settings.database_url,
        min_size=2,
        max_size=10,
        timeout=settings.db_pool_timeout,
        open=False,
        kwargs={"connect_timeout": settings.db_connect_timeout},
        configure=_configure_connection,
    )
    pool.open(wait=True, timeout=settings.db_pool_timeout)

    stop_event = threading.Event()
    feeder_thread: threading.Thread | None = None
    orig_tel_pool = telemetry_repo.pool
    orig_q_pool = quarantine_repo.pool

    server = create_server(args.host, args.port, db_pool=pool, tenant_id=TENANT_ID)

    def _shutdown(*_args: object) -> None:
        stop_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    try:
        if args.start_feeder:
            telemetry_repo.pool = pool
            quarantine_repo.pool = pool
            partition, generator = demo_feeder.initialize_and_backfill(
                backfill_hours=args.backfill_hours,
                tick_seconds=args.tick_seconds,
                seed=args.seed,
            )
            feeder_thread = threading.Thread(
                target=partial(
                    demo_feeder.run_live_loop,
                    partition,
                    generator,
                    stop_event,
                    tick_seconds=args.tick_seconds,
                ),
                name="demo-feeder",
                daemon=True,
            )
            feeder_thread.start()

        logger.info("NexusCore Dashboard Demo listening on http://%s:%d", args.host, args.port)
        server.serve_forever(poll_interval=0.5)
    finally:
        stop_event.set()
        if feeder_thread is not None:
            feeder_thread.join(timeout=5.0)
        telemetry_repo.pool = orig_tel_pool
        quarantine_repo.pool = orig_q_pool
        server.server_close()
        pool.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
