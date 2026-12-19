from datetime import UTC, datetime, timedelta
from threading import Event
from unittest.mock import patch
from uuid import NAMESPACE_URL, uuid5

import pytest

from dashboard import demo_feeder
from simulator.inventory import Device


def _make_devices(count: int = 100) -> list[Device]:
    tenant = uuid5(NAMESPACE_URL, "urn:nexuscore:poc")
    site = uuid5(tenant, "campus")
    dtypes = [
        "environmental_sensor",
        "energy_meter",
        "occupancy_sensor",
        "smart_lighting",
        "hvac",
    ]
    rtypes = ["office", "server_room", "meeting_room", "corridor", "equipment_room"]
    devices = []
    for i in range(count):
        rid = uuid5(site, f"room-{i // 4}")
        devices.append(
            Device(
                device_id=uuid5(tenant, f"dev-{i:03d}"),
                tenant_id=tenant,
                site_id=site,
                device_type=dtypes[i % len(dtypes)],
                room_id=rid,
                room_type=rtypes[(i // 4) % len(rtypes)],
            )
        )
    return devices


def test_assert_safe_demo_feeder_env_rejects_missing_flags_or_wrong_url(monkeypatch):
    monkeypatch.delenv("NEXUSCORE_DEMO_MODE", raising=False)
    with pytest.raises(RuntimeError, match="NEXUSCORE_DEMO_MODE"):
        demo_feeder.assert_safe_demo_feeder_env()

    monkeypatch.setenv("NEXUSCORE_DEMO_MODE", "1")
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@127.0.0.1:5432/nexuscore")
    with patch.object(demo_feeder.Path, "exists", return_value=False):
        with pytest.raises(RuntimeError, match="container"):
            demo_feeder.assert_safe_demo_feeder_env()

    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@127.0.0.1:5433/other")
    with patch.object(demo_feeder.Path, "exists", return_value=True):
        with pytest.raises(RuntimeError, match="127.0.0.1:5432/nexuscore"):
            demo_feeder.assert_safe_demo_feeder_env()

    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@127.0.0.1:5432/nexuscore")
    with patch.object(demo_feeder.Path, "exists", return_value=True):
        assert demo_feeder.assert_safe_demo_feeder_env().endswith("/nexuscore")


def test_partition_devices_is_deterministic_91_6_3():
    devices = _make_devices(100)
    p1 = demo_feeder.partition_devices(devices)
    p2 = demo_feeder.partition_devices(list(reversed(devices)))

    assert len(p1.live) == 91
    assert len(p1.stale) == 6
    assert len(p1.never_seen) == 3
    assert [d.device_id for d in p1.live] == [d.device_id for d in p2.live]
    assert [d.device_id for d in p1.stale] == [d.device_id for d in p2.stale]
    assert [d.device_id for d in p1.never_seen] == [d.device_id for d in p2.never_seen]


def test_generator_uses_real_timestamp_and_injects_demo_scenarios():
    devices = _make_devices(25)
    # Give every room in the fixture one device of each type for deterministic selection.
    tenant = uuid5(NAMESPACE_URL, "urn:nexuscore:poc")
    site = uuid5(tenant, "campus")
    srv_room = uuid5(site, "srv")
    off_room = uuid5(site, "off")
    extra = [
        Device(uuid5(tenant, "srv-env"), tenant, site, "environmental_sensor", srv_room, "server_room"),
        Device(uuid5(tenant, "off-occ"), tenant, site, "occupancy_sensor", off_room, "office"),
        Device(uuid5(tenant, "off-hvac"), tenant, site, "hvac", off_room, "office"),
    ]
    devices = devices + extra
    hot_server, waste_office = demo_feeder._pick_demo_anomaly_rooms(devices)
    assert hot_server is not None
    assert waste_office is not None
    gen = demo_feeder.DemoTelemetryGenerator(
        interval=5.0,
        seed=42,
        hot_server_room_id=hot_server,
        waste_office_room_id=waste_office,
    )
    # Use a Sunday night UTC timestamp to verify workday schedule anchor keeps readings active.
    sunday_night = datetime(2026, 12, 20, 2, 0, 0, tzinfo=UTC)

    server_env = next(
        d for d in devices if d.room_id == hot_server and d.device_type == "environmental_sensor"
    )
    ev_srv = gen.next_event(server_env, sunday_night)
    assert ev_srv.timestamp == sunday_night
    assert ev_srv.measurements["temperature"] >= 22.0

    waste_occ = next(
        d for d in devices if d.room_id == waste_office and d.device_type == "occupancy_sensor"
    )
    ev_occ = gen.next_event(waste_occ, sunday_night)
    assert ev_occ.measurements["occupancy"] is False

    waste_hvac = next(
        d for d in devices if d.room_id == waste_office and d.device_type == "hvac"
    )
    ev_hvac = gen.next_event(waste_hvac, sunday_night)
    assert ev_hvac.measurements["mode"] == "cool"
    assert ev_hvac.measurements["power"] == 900

    energy = next(d for d in devices if d.device_type == "energy_meter")
    ev_eng = gen.next_event(energy, sunday_night)
    assert ev_eng.measurements["power"] > 1000.0


def test_backfill_history_stops_stale_devices_before_cutoff_and_skips_never_seen():
    devices = _make_devices(15)
    partition = demo_feeder.partition_devices(devices, stale_count=3, never_seen_count=2)
    gen = demo_feeder.DemoTelemetryGenerator(interval=5.0, seed=1)
    ref = datetime(2026, 5, 6, 12, 0, 0, tzinfo=UTC)
    seen = []

    def fake_save(event):
        seen.append((event.device_id, event.timestamp))
        return True

    with patch.object(demo_feeder.telemetry_repo, "save_telemetry", side_effect=fake_save):
        written = demo_feeder.backfill_history(
            partition, gen, now=ref, hours=1, step_minutes=15, stale_cutoff_minutes=10
        )

    assert written == len(seen)
    never_ids = {d.device_id for d in partition.never_seen}
    stale_ids = {d.device_id for d in partition.stale}
    assert all(did not in never_ids for did, _ in seen)
    stale_ts = [ts for did, ts in seen if did in stale_ids]
    assert stale_ts and max(stale_ts) <= ref - timedelta(minutes=10)
    live_ts = [ts for did, ts in seen if did not in stale_ids]
    assert max(live_ts) == ref


def test_seed_quarantine_and_live_loop_stop_cleanly():
    devices = _make_devices(12)
    partition = demo_feeder.partition_devices(devices, stale_count=1, never_seen_count=1)
    gen = demo_feeder.DemoTelemetryGenerator(interval=5.0, seed=1)
    stop = Event()
    stop.set()

    with patch.object(demo_feeder.quarantine_repo, "save_quarantine", return_value=True) as mock_q:
        assert demo_feeder.seed_quarantine_samples() == len(demo_feeder.QUARANTINE_SAMPLES)
        assert mock_q.call_count == len(demo_feeder.QUARANTINE_SAMPLES)

    assert demo_feeder.run_live_loop(partition, gen, stop, tick_seconds=0.01) == 0
