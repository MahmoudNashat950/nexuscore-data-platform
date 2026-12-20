"""Reproducible dataset snapshots and leakage-safe chronological splitting (AI-002)."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import psycopg

from analytics.readings import DEFAULT_STATEMENT_TIMEOUT_MS, MAX_WINDOW
from nexuscore_ingestion import provision
from simulator.inventory import Device
from simulator.telemetry import TelemetryGenerator


APPROVAL_STATUS = "PENDING (DEC-AI-01..08)"
SYNTHETIC_LIMITATION = (
    "Seeded synthetic POC data reflects a deterministic Mon-Fri 08:00-18:00 UTC schedule "
    "with bounded uniform noise; it does not capture weather, seasonality, tariff shifts, "
    "or real building thermal physics."
)


@dataclass(frozen=True)
class EnergyRow:
    device_id: str
    device_code: str
    room_type: str
    timestamp: datetime
    power_w: float
    energy_delta_kwh: float
    counter_reset: bool


@dataclass(frozen=True)
class DatasetMetadata:
    source: str
    checksum_sha256: str
    row_count: int
    device_count: int
    window_start: str
    window_end: str
    interval_minutes: int | None
    seed: int | None
    academic_approval_status: str = APPROVAL_STATUS
    synthetic_data_limitation: str = SYNTHETIC_LIMITATION


@dataclass(frozen=True)
class DatasetSnapshot:
    metadata: DatasetMetadata
    rows: tuple[EnergyRow, ...]


@dataclass(frozen=True)
class DatasetSplit:
    train: tuple[EnergyRow, ...]
    val: tuple[EnergyRow, ...]
    test: tuple[EnergyRow, ...]
    purge_gap_minutes: int


def compute_snapshot_checksum(rows: tuple[EnergyRow, ...] | list[EnergyRow]) -> str:
    """Compute canonical SHA-256 digest over ordered EnergyRow records."""
    payload = [
        {
            "device_id": r.device_id,
            "device_code": r.device_code,
            "room_type": r.room_type,
            "timestamp": r.timestamp.astimezone(UTC).isoformat(),
            "power_w": round(r.power_w, 6),
            "energy_delta_kwh": round(r.energy_delta_kwh, 9),
            "counter_reset": r.counter_reset,
        }
        for r in rows
    ]
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def generate_seeded_energy_dataset(
    *,
    seed: int = 42,
    days: int = 7,
    interval_minutes: int = 15,
    devices_limit: int = 5,
    start_time: datetime | None = None,
) -> DatasetSnapshot:
    """Generate a deterministic, reset-safe energy dataset from POC topology offline."""
    if days < 1 or days > 90:
        raise ValueError("days must be between 1 and 90")
    if interval_minutes < 1 or interval_minutes > 60:
        raise ValueError("interval_minutes must be between 1 and 60")
    if devices_limit < 1:
        raise ValueError("devices_limit must be positive")

    topo = provision.build_topology()
    room_types = {row["room_id"]: row["room_type"] for row in topo["rooms"]}
    energy_devices = [
        Device(
            device_id=row["device_id"],
            tenant_id=row["tenant_id"],
            site_id=row["site_id"],
            device_type=row["device_type"],
            room_id=row["room_id"],
            room_type=room_types[row["room_id"]],
        )
        for row in sorted(topo["devices"], key=lambda d: d["device_code"])
        if row["device_type"] == "energy_meter"
    ][:devices_limit]
    codes = {row["device_id"]: row["device_code"] for row in topo["devices"]}

    start = (
        start_time.astimezone(UTC)
        if start_time is not None
        else datetime(2026, 5, 4, 0, 0, 0, tzinfo=UTC)  # Monday UTC
    )
    end = start + timedelta(days=days)
    step = timedelta(minutes=interval_minutes)
    gen = TelemetryGenerator(interval=float(interval_minutes * 60), seed=seed)

    rows: list[EnergyRow] = []
    prev_energy: dict[UUID, float] = {}
    cursor = start
    while cursor < end:
        for dev in energy_devices:
            ev = gen.next_event(dev, cursor)
            pwr = float(ev.measurements["power"])
            eng = float(ev.measurements["energy"])
            prev = prev_energy.get(dev.device_id)
            if prev is None:
                delta = 0.0
                reset = False
            elif eng < prev:
                delta = max(0.0, eng)
                reset = True
            else:
                delta = eng - prev
                reset = False
            prev_energy[dev.device_id] = eng
            rows.append(
                EnergyRow(
                    device_id=str(dev.device_id),
                    device_code=codes[dev.device_id],
                    room_type=dev.room_type,
                    timestamp=cursor,
                    power_w=round(pwr, 3),
                    energy_delta_kwh=round(delta, 6),
                    counter_reset=reset,
                )
            )
        cursor += step

    ordered = tuple(rows)
    checksum = compute_snapshot_checksum(ordered)
    meta = DatasetMetadata(
        source="seeded_poc_simulator",
        checksum_sha256=checksum,
        row_count=len(ordered),
        device_count=len(energy_devices),
        window_start=start.isoformat(),
        window_end=end.isoformat(),
        interval_minutes=interval_minutes,
        seed=seed,
    )
    return DatasetSnapshot(metadata=meta, rows=ordered)


def export_energy_dataset_from_db(
    conn: psycopg.Connection,
    *,
    tenant_id: UUID,
    start_time: datetime,
    end_time: datetime,
    statement_timeout_ms: int = DEFAULT_STATEMENT_TIMEOUT_MS,
) -> DatasetSnapshot:
    """Export immutable energy_meter telemetry read-only (excluding quarantine)."""
    if start_time.tzinfo is None or start_time.utcoffset() is None:
        raise ValueError("start_time must be timezone-aware")
    if end_time.tzinfo is None or end_time.utcoffset() is None:
        raise ValueError("end_time must be timezone-aware")
    start = start_time.astimezone(UTC)
    end = end_time.astimezone(UTC)
    if start >= end:
        raise ValueError("start_time must be strictly before end_time")
    if end - start > MAX_WINDOW:
        raise ValueError("Export window cannot exceed 90 days")

    with conn.transaction():
        conn.execute("SET TRANSACTION READ ONLY")
        conn.execute(
            "SELECT set_config('statement_timeout', %s, true)",
            (f"{statement_timeout_ms}ms",),
        )
        raw_rows = conn.execute(
            """
            SELECT
                t.device_id,
                d.device_code,
                r.room_type,
                t.timestamp,
                t.measurements
            FROM public.telemetry AS t
            JOIN public.devices AS d ON d.device_id = t.device_id
            JOIN public.rooms AS r
              ON r.room_id = d.room_id
             AND r.tenant_id = d.tenant_id
             AND r.site_id = d.site_id
            WHERE d.tenant_id = %s
              AND t.device_type = 'energy_meter'
              AND t.timestamp >= %s
              AND t.timestamp < %s
            ORDER BY t.timestamp ASC, d.device_code ASC
            """,
            (tenant_id, start, end),
        ).fetchall()

    rows: list[EnergyRow] = []
    prev_energy: dict[str, float] = {}
    device_ids: set[str] = set()
    for dev_id, code, room_type, ts, meas in raw_rows:
        m: dict[str, Any] = meas or {}
        pwr = m.get("power")
        if not isinstance(pwr, (int, float)) or isinstance(pwr, bool):
            continue
        eng = m.get("energy")
        did = str(dev_id)
        device_ids.add(did)
        if isinstance(eng, (int, float)) and not isinstance(eng, bool):
            ef = float(eng)
            prev = prev_energy.get(did)
            if prev is None:
                delta, reset = 0.0, False
            elif ef < prev:
                delta, reset = max(0.0, ef), True
            else:
                delta, reset = ef - prev, False
            prev_energy[did] = ef
        else:
            delta, reset = 0.0, False
        rows.append(
            EnergyRow(
                device_id=did,
                device_code=str(code),
                room_type=str(room_type),
                timestamp=ts.astimezone(UTC),
                power_w=float(pwr),
                energy_delta_kwh=round(delta, 6),
                counter_reset=reset,
            )
        )

    ordered = tuple(rows)
    meta = DatasetMetadata(
        source="timescaledb_read_only_export",
        checksum_sha256=compute_snapshot_checksum(ordered),
        row_count=len(ordered),
        device_count=len(device_ids),
        window_start=start.isoformat(),
        window_end=end.isoformat(),
        interval_minutes=None,
        seed=None,
    )
    return DatasetSnapshot(metadata=meta, rows=ordered)


def chronological_split(
    rows: tuple[EnergyRow, ...] | list[EnergyRow],
    *,
    train_ratio: float = 0.6,
    val_ratio: float = 0.2,
    purge_gap_minutes: int = 60,
) -> DatasetSplit:
    """Split rows strictly by UTC timestamp with mandatory purge gaps (no shuffling)."""
    if not (0.0 < train_ratio < 1.0) or not (0.0 < val_ratio < 1.0):
        raise ValueError("train_ratio and val_ratio must be between 0 and 1")
    if train_ratio + val_ratio >= 1.0:
        raise ValueError("train_ratio + val_ratio must be strictly less than 1.0")
    if purge_gap_minutes < 0:
        raise ValueError("purge_gap_minutes cannot be negative")

    ordered_ts = sorted({r.timestamp.astimezone(UTC) for r in rows})
    if len(ordered_ts) < 10:
        raise ValueError("Need at least 10 distinct timestamps for chronological split")

    train_cut = ordered_ts[int(len(ordered_ts) * train_ratio)]
    val_cut = ordered_ts[int(len(ordered_ts) * (train_ratio + val_ratio))]
    gap = timedelta(minutes=purge_gap_minutes)

    train = tuple(r for r in rows if r.timestamp.astimezone(UTC) < train_cut)
    val = tuple(
        r
        for r in rows
        if (train_cut + gap) <= r.timestamp.astimezone(UTC) < val_cut
    )
    test = tuple(r for r in rows if r.timestamp.astimezone(UTC) >= (val_cut + gap))

    if not train or not val or not test:
        raise ValueError("Purge gap left an empty chronological split partition")
    return DatasetSplit(train=train, val=val, test=test, purge_gap_minutes=purge_gap_minutes)
