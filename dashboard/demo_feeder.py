"""Simulated demo telemetry feeder for the isolated NexusCore Dashboard Demo."""

from __future__ import annotations

import argparse
import logging
import math
import os
import signal
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from urllib.parse import urlparse
from uuid import UUID, uuid4

from nexuscore_ingestion.database import close_pool, open_pool
from nexuscore_ingestion.repositories import quarantine as quarantine_repo
from nexuscore_ingestion.repositories import telemetry as telemetry_repo
from nexuscore_ingestion.schemas import TelemetryEvent
from simulator.inventory import Device, load_devices
from simulator.telemetry import TelemetryGenerator


logger = logging.getLogger(__name__)

# Active Wednesday workday anchor so demo occupancy/HVAC/lighting curves look realistic
# even when presenting on weekends or off-hours, while emitted event timestamps remain real UTC.
DEMO_WORKDAY_ANCHOR = datetime(2026, 5, 6, 10, 0, 0, tzinfo=UTC)

NEVER_SEEN_COUNT = 3
STALE_COUNT = 6

QUARANTINE_SAMPLES: tuple[tuple[bytes, str, bool], ...] = (
    (
        b'{"device_id":"00000000-0000-0000-0000-000000000000","temperature":22.0,"temperature":99.0}',
        "duplicate_json_key",
        False,
    ),
    (
        b'{"event_id":"00000000-0000-0000-0000-000000000001","device_id":"99999999-9999-4999-8999-999999999999","device_type":"environmental_sensor","measurements":{"temperature":21.5}}',
        "unknown_device",
        False,
    ),
    (
        b"\xff\xfe\x00not-valid-utf8-demo-payload",
        "invalid_utf8_payload",
        True,
    ),
    (
        b'{"event_id":"00000000-0000-0000-0000-000000000002","topic":"nexuscore/legacy/v0","payload":{"value":42}}',
        "unexpected_mqtt_topic",
        True,
    ),
    (
        b'{"event_id":"00000000-0000-0000-0000-000000000003","device_type":"energy_meter","measurements":{"unexpected_field":123}}',
        "schema_validation_error",
        False,
    ),
    (
        b'{"event_id":"00000000-0000-0000-0000-000000000004","tenant_id":"wrong-tenant","device_type":"hvac","measurements":{"temperature":20}}',
        "device_scope_mismatch",
        False,
    ),
)


def assert_safe_demo_feeder_env() -> str:
    """Refuse to write simulated demo rows outside the isolated demo container."""
    if os.getenv("NEXUSCORE_DEMO_MODE") != "1":
        raise RuntimeError("Demo feeder requires NEXUSCORE_DEMO_MODE=1")
    if not Path("/.dockerenv").exists():
        raise RuntimeError("Demo feeder refuses to run outside a disposable container")
    if os.getenv("PYTHON_DOTENV_DISABLED") != "1":
        raise RuntimeError("Demo feeder requires PYTHON_DOTENV_DISABLED=1")
    raw_url = os.getenv("DATABASE_URL")
    if not raw_url:
        raise RuntimeError("DATABASE_URL must be explicitly set for demo feeder")
    parsed = urlparse(raw_url)
    if (
        parsed.scheme not in ("postgresql", "postgres")
        or parsed.hostname != "127.0.0.1"
        or parsed.port != 5432
        or parsed.path != "/nexuscore"
    ):
        raise RuntimeError("Demo feeder DATABASE_URL must target 127.0.0.1:5432/nexuscore")
    return raw_url


@dataclass(frozen=True)
class DevicePartition:
    live: list[Device]
    stale: list[Device]
    never_seen: list[Device]


def partition_devices(
    devices: list[Device],
    *,
    stale_count: int = STALE_COUNT,
    never_seen_count: int = NEVER_SEEN_COUNT,
) -> DevicePartition:
    """Deterministically split provisioned POC devices into live, stale, and never-seen."""
    ordered = sorted(devices, key=lambda d: (str(d.device_id), d.device_type))
    if len(ordered) <= stale_count + never_seen_count:
        raise ValueError("Not enough provisioned devices for demo partition")
    never_seen = ordered[-never_seen_count:] if never_seen_count > 0 else []
    stale_end = len(ordered) - never_seen_count
    stale = ordered[stale_end - stale_count : stale_end] if stale_count > 0 else []
    live = ordered[: stale_end - stale_count]
    return DevicePartition(live=live, stale=stale, never_seen=never_seen)


def _pick_demo_anomaly_rooms(devices: list[Device]) -> tuple[UUID | None, UUID | None]:
    """Select a server room with a live env sensor and an office with occupancy + HVAC."""
    by_room: dict[UUID, set[str]] = {}
    room_types: dict[UUID, str] = {}
    for d in devices:
        by_room.setdefault(d.room_id, set()).add(d.device_type)
        room_types[d.room_id] = d.room_type

    server_rooms = sorted(
        rid
        for rid, rtype in room_types.items()
        if rtype == "server_room" and "environmental_sensor" in by_room[rid]
    )
    office_rooms = sorted(
        rid
        for rid, rtype in room_types.items()
        if rtype == "office"
        and "occupancy_sensor" in by_room[rid]
        and "hvac" in by_room[rid]
    )
    hot_server = server_rooms[0] if server_rooms else None
    waste_office = office_rooms[0] if office_rooms else None
    return hot_server, waste_office


class DemoTelemetryGenerator(TelemetryGenerator):
    """Wrap TelemetryGenerator with an active workday curve and subtle demo scenarios."""

    def __init__(
        self,
        interval: float,
        *,
        seed: int | None = 42,
        hot_server_room_id: UUID | None = None,
        waste_office_room_id: UUID | None = None,
        workday_anchor: datetime = DEMO_WORKDAY_ANCHOR,
    ) -> None:
        super().__init__(interval=interval, seed=seed)
        self.hot_server_room_id = hot_server_room_id
        self.waste_office_room_id = waste_office_room_id
        self.workday_anchor = workday_anchor

    def _schedule_clock(self, event_ts: datetime) -> datetime:
        # Map minutes modulo 6 hours onto an active workday window (09:00–15:00 UTC).
        minutes = int(event_ts.timestamp() // 60) % 360
        return self.workday_anchor + timedelta(minutes=minutes)

    def next_event(self, device: Device, now: datetime) -> TelemetryEvent:
        timestamp = now.astimezone(UTC)
        schedule_ts = self._schedule_clock(timestamp)
        self.sequences[device.device_id] += 1
        measurements = self._measurements(device, schedule_ts)

        # Gentle demo scenario: one server room runs slightly warm (>= 22°C).
        if (
            self.hot_server_room_id is not None
            and device.room_id == self.hot_server_room_id
            and device.device_type == "environmental_sensor"
        ):
            measurements["temperature"] = round(22.8 + self.random.uniform(-0.2, 0.5), 1)

        # Gentle demo scenario: one unoccupied office keeps HVAC cooling on.
        if self.waste_office_room_id is not None and device.room_id == self.waste_office_room_id:
            if device.device_type == "occupancy_sensor":
                measurements["occupancy"] = False
                measurements["motion_detected"] = False
            elif device.device_type == "hvac":
                measurements["mode"] = "cool"
                measurements["fan_speed"] = 50
                measurements["power"] = 900

        return TelemetryEvent(
            event_id=uuid4(),
            device_id=device.device_id,
            tenant_id=str(device.tenant_id),
            site_id=str(device.site_id),
            timestamp=timestamp,
            sequence_number=self.sequences[device.device_id],
            device_type=device.device_type,
            measurements=measurements,
        )


def seed_quarantine_samples(count: int = len(QUARANTINE_SAMPLES)) -> int:
    """Persist realistic simulated rejected payloads via save_quarantine()."""
    saved = 0
    for i in range(count):
        payload, reason, force_raw = QUARANTINE_SAMPLES[i % len(QUARANTINE_SAMPLES)]
        quarantine_repo.save_quarantine(payload, reason, force_raw=force_raw)
        saved += 1
    return saved


def backfill_history(
    partition: DevicePartition,
    generator: DemoTelemetryGenerator,
    *,
    now: datetime | None = None,
    hours: int = 2,
    step_minutes: int = 5,
    stale_cutoff_minutes: int = 2,
) -> int:
    """Backfill chronological demo history so trend charts populate immediately."""
    ref_time = (now or datetime.now(UTC)).astimezone(UTC)
    start_time = ref_time - timedelta(hours=hours)
    stale_cutoff = ref_time - timedelta(minutes=stale_cutoff_minutes)
    step = timedelta(minutes=step_minutes)
    written = 0
    cursor = start_time
    while cursor <= ref_time:
        targets = partition.live if cursor > stale_cutoff else partition.live + partition.stale
        for device in targets:
            event = generator.next_event(device, cursor)
            if telemetry_repo.save_telemetry(event):
                written += 1
        cursor += step
    return written


def emit_live_tick(partition: DevicePartition, generator: DemoTelemetryGenerator) -> int:
    """Emit one fresh reading per live device using real current UTC timestamps."""
    now = datetime.now(UTC)
    written = 0
    for device in partition.live:
        event = generator.next_event(device, now)
        if telemetry_repo.save_telemetry(event):
            written += 1
    return written


def run_live_loop(
    partition: DevicePartition,
    generator: DemoTelemetryGenerator,
    stop_event: Event,
    *,
    tick_seconds: float = 5.0,
    quarantine_every_ticks: int = 12,
) -> int:
    """Continuously publish fresh simulated telemetry ticks until stop_event is set."""
    ticks = 0
    while not stop_event.is_set():
        try:
            count = emit_live_tick(partition, generator)
            ticks += 1
            if quarantine_every_ticks > 0 and ticks % quarantine_every_ticks == 0:
                payload, reason, force_raw = QUARANTINE_SAMPLES[
                    (ticks // quarantine_every_ticks) % len(QUARANTINE_SAMPLES)
                ]
                quarantine_repo.save_quarantine(payload, reason, force_raw=force_raw)
            logger.debug("Demo tick #%d persisted %d live events", ticks, count)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Demo feeder tick #%d failed: %s", ticks + 1, exc)
        stop_event.wait(tick_seconds)
    return ticks


def initialize_and_backfill(
    *,
    backfill_hours: int = 2,
    step_minutes: int = 5,
    tick_seconds: float = 5.0,
    seed: int | None = 42,
) -> tuple[DevicePartition, DemoTelemetryGenerator]:
    """Validate demo safety guard, partition devices, backfill history, and seed quarantine."""
    assert_safe_demo_feeder_env()
    devices = load_devices()
    partition = partition_devices(devices)
    hot_server, waste_office = _pick_demo_anomaly_rooms(partition.live)
    generator = DemoTelemetryGenerator(
        interval=tick_seconds,
        seed=seed,
        hot_server_room_id=hot_server,
        waste_office_room_id=waste_office,
    )
    rows = backfill_history(
        partition,
        generator,
        hours=backfill_hours,
        step_minutes=step_minutes,
    )
    q_rows = seed_quarantine_samples()
    logger.info(
        "Demo feeder initialized: live=%d stale=%d never_seen=%d backfilled=%d quarantine=%d",
        len(partition.live),
        len(partition.stale),
        len(partition.never_seen),
        rows,
        q_rows,
    )
    return partition, generator


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run isolated NexusCore simulated demo feeder")
    parser.add_argument("--backfill-hours", type=int, default=2)
    parser.add_argument("--step-minutes", type=int, default=5)
    parser.add_argument("--tick-seconds", type=float, default=5.0)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--once", action="store_true", help="Backfill and emit one tick, then exit")
    args = parser.parse_args(argv)
    if args.backfill_hours < 0 or args.backfill_hours > 24:
        parser.error("--backfill-hours must be between 0 and 24")
    if args.step_minutes < 1 or args.step_minutes > 60:
        parser.error("--step-minutes must be between 1 and 60")
    if not math.isfinite(args.tick_seconds) or args.tick_seconds <= 0:
        parser.error("--tick-seconds must be finite and positive")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    stop = Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    signal.signal(signal.SIGTERM, lambda *_: stop.set())

    open_pool()
    try:
        partition, generator = initialize_and_backfill(
            backfill_hours=args.backfill_hours,
            step_minutes=args.step_minutes,
            tick_seconds=args.tick_seconds,
            seed=args.seed,
        )
        if args.once:
            emit_live_tick(partition, generator)
            return 0
        run_live_loop(partition, generator, stop, tick_seconds=args.tick_seconds)
    finally:
        close_pool()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
