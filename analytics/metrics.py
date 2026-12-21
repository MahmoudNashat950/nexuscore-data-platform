"""Read-only ingestion health and data-quality metrics (OPS-004, DQ-008, ANA-011)."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

import psycopg

from analytics.readings import (
    DEFAULT_FRESHNESS_SECONDS,
    DEFAULT_STATEMENT_TIMEOUT_MS,
    FreshnessStatus,
    query_latest_readings,
)


MAX_WINDOW_HOURS = 168


@dataclass(frozen=True)
class IngestionHealthReport:
    tenant_id: UUID
    window_hours: int
    window_start: datetime
    window_end: datetime
    persisted_telemetry_count: int
    dedup_processed_count: int
    tenant_or_unattributed_quarantined_count: int
    total_handled_count: int
    acceptance_rate_pct: float | None
    rejection_rate_pct: float | None
    quarantine_by_reason: tuple[tuple[str, int], ...]
    p50_lag_seconds: float | None
    p95_lag_seconds: float | None
    max_lag_seconds: float | None
    negative_lag_count: int
    fleet_total: int
    fleet_fresh: int
    fleet_stale: int
    fleet_never_seen: int
    fleet_clock_anomaly: int
    fleet_reporting_ratio: float | None


def _require_positive_int(name: str, value: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1 or value > maximum:
        raise ValueError(f"{name} must be an integer between 1 and {maximum}")
    return value


def _round_opt(value: object, digits: int = 3) -> float | None:
    if value is None:
        return None
    return round(float(value), digits)


def query_ingestion_health(
    conn: psycopg.Connection,
    *,
    tenant_id: UUID,
    site_ids: tuple[UUID, ...] | None = None,
    window_hours: int = 24,
    reference_time: datetime | None = None,
    freshness_threshold_seconds: float = DEFAULT_FRESHNESS_SECONDS,
    statement_timeout_ms: int = DEFAULT_STATEMENT_TIMEOUT_MS,
) -> IngestionHealthReport:
    """Compute consistent, tenant-scoped (and optionally site-scoped) ingestion health metrics.

    Note on quarantine scoping: malformed or duplicate-key payloads store
    ``device_id IS NULL`` and therefore cannot be definitively attributed to one
    tenant or site. When ``site_ids`` is provided, unattributed rows
    (``device_id IS NULL``) are strictly excluded so site-restricted callers only
    see quarantine records attributable to authorized sites.
    """
    hours = _require_positive_int("window_hours", window_hours, MAX_WINDOW_HOURS)
    timeout_ms = _require_positive_int("statement_timeout_ms", statement_timeout_ms, 60_000)
    ref_time = (
        reference_time.astimezone(UTC)
        if reference_time is not None
        else datetime.now(UTC)
    )
    if ref_time.tzinfo is None or ref_time.utcoffset() is None:
        raise ValueError("reference_time must be timezone-aware")
    window_start = ref_time - timedelta(hours=hours)

    site_clause = " AND d.site_id = ANY(%s)" if site_ids is not None else ""
    lag_params = (
        (tenant_id, window_start, ref_time, list(site_ids))
        if site_ids is not None
        else (tenant_id, window_start, ref_time)
    )
    dedup_params = (
        (tenant_id, window_start, ref_time, list(site_ids))
        if site_ids is not None
        else (tenant_id, window_start, ref_time)
    )

    with conn.transaction():
        conn.execute("SET TRANSACTION READ ONLY")
        conn.execute(
            "SELECT set_config('statement_timeout', %s, true)",
            (f"{timeout_ms}ms",),
        )
        lag_row = conn.execute(
            f"""
            SELECT
                count(*)::bigint,
                percentile_cont(0.50) WITHIN GROUP (
                    ORDER BY EXTRACT(EPOCH FROM (t.ingested_at - t.timestamp))
                ),
                percentile_cont(0.95) WITHIN GROUP (
                    ORDER BY EXTRACT(EPOCH FROM (t.ingested_at - t.timestamp))
                ),
                max(EXTRACT(EPOCH FROM (t.ingested_at - t.timestamp))),
                count(*) FILTER (WHERE t.ingested_at < t.timestamp)::bigint
            FROM public.telemetry AS t
            JOIN public.devices AS d ON d.device_id = t.device_id
            WHERE d.tenant_id = %s
              AND t.timestamp >= %s
              AND t.timestamp < %s{site_clause}
            """,
            lag_params,
        ).fetchone()
        dedup_row = conn.execute(
            f"""
            SELECT count(*)::bigint
            FROM public.event_deduplication AS e
            JOIN public.devices AS d ON d.device_id = e.device_id
            WHERE d.tenant_id = %s
              AND e.processed_at >= %s
              AND e.processed_at < %s{site_clause}
            """,
            dedup_params,
        ).fetchone()
        if site_ids is not None:
            reason_rows = conn.execute(
                """
                SELECT q.rejection_reason, count(*)::bigint AS cnt
                FROM public.telemetry_quarantine AS q
                JOIN public.devices AS d ON d.device_id = q.device_id
                WHERE q.ingested_at >= %s
                  AND q.ingested_at < %s
                  AND d.tenant_id = %s
                  AND d.site_id = ANY(%s)
                GROUP BY q.rejection_reason
                ORDER BY cnt DESC, q.rejection_reason ASC
                """,
                (window_start, ref_time, tenant_id, list(site_ids)),
            ).fetchall()
        else:
            reason_rows = conn.execute(
                """
                SELECT q.rejection_reason, count(*)::bigint AS cnt
                FROM public.telemetry_quarantine AS q
                LEFT JOIN public.devices AS d ON d.device_id = q.device_id
                WHERE q.ingested_at >= %s
                  AND q.ingested_at < %s
                  AND (q.device_id IS NULL OR d.tenant_id = %s)
                GROUP BY q.rejection_reason
                ORDER BY cnt DESC, q.rejection_reason ASC
                """,
                (window_start, ref_time, tenant_id),
            ).fetchall()

    latest = query_latest_readings(
        conn,
        tenant_id=tenant_id,
        site_ids=site_ids,
        limit=1000,
        reference_time=ref_time,
        freshness_threshold_seconds=freshness_threshold_seconds,
        statement_timeout_ms=timeout_ms,
    )
    status_counts = Counter(item.freshness_status for item in latest)
    fleet_total = len(latest)
    fleet_fresh = status_counts[FreshnessStatus.FRESH]
    fleet_stale = status_counts[FreshnessStatus.STALE]
    fleet_never_seen = status_counts[FreshnessStatus.NEVER_SEEN]
    fleet_clock_anomaly = status_counts[FreshnessStatus.CLOCK_ANOMALY]

    persisted_count = int(lag_row[0]) if lag_row and lag_row[0] is not None else 0
    dedup_count = int(dedup_row[0]) if dedup_row and dedup_row[0] is not None else 0
    quarantine_by_reason = tuple((str(r[0]), int(r[1])) for r in reason_rows)
    quarantined_count = sum(cnt for _, cnt in quarantine_by_reason)
    total_handled = dedup_count + quarantined_count

    if total_handled > 0:
        acceptance_rate = round(100.0 * dedup_count / total_handled, 2)
        rejection_rate = round(100.0 - acceptance_rate, 2)
    else:
        acceptance_rate = None
        rejection_rate = None

    return IngestionHealthReport(
        tenant_id=tenant_id,
        window_hours=hours,
        window_start=window_start,
        window_end=ref_time,
        persisted_telemetry_count=persisted_count,
        dedup_processed_count=dedup_count,
        tenant_or_unattributed_quarantined_count=quarantined_count,
        total_handled_count=total_handled,
        acceptance_rate_pct=acceptance_rate,
        rejection_rate_pct=rejection_rate,
        quarantine_by_reason=quarantine_by_reason,
        p50_lag_seconds=_round_opt(lag_row[1]) if lag_row else None,
        p95_lag_seconds=_round_opt(lag_row[2]) if lag_row else None,
        max_lag_seconds=_round_opt(lag_row[3]) if lag_row else None,
        negative_lag_count=int(lag_row[4]) if lag_row and lag_row[4] is not None else 0,
        fleet_total=fleet_total,
        fleet_fresh=fleet_fresh,
        fleet_stale=fleet_stale,
        fleet_never_seen=fleet_never_seen,
        fleet_clock_anomaly=fleet_clock_anomaly,
        fleet_reporting_ratio=(
            round(fleet_fresh / fleet_total, 4) if fleet_total > 0 else None
        ),
    )
