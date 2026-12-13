import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import patch
from uuid import UUID

import pytest

from nexuscore_ingestion.provision import SITE_ID, TENANT_ID
from nexuscore_ingestion.schemas import MEASUREMENT_FIELDS, TelemetryEvent

from simulator.inventory import Device, load_devices
from simulator.telemetry import TelemetryGenerator


MONDAY = datetime(2026, 12, 14, 9, tzinfo=UTC)
OFFICE = Device(
    UUID(int=1), TENANT_ID, SITE_ID, "occupancy_sensor", UUID(int=2), "office"
)


@pytest.mark.parametrize("limit", [None, 1])
def test_load_active_site_devices(limit):
    with patch("simulator.inventory.psycopg.connect") as connect:
        conn = connect.return_value.__enter__.return_value
        conn.execute.return_value.fetchall.return_value = [OFFICE]
        devices = load_devices(limit)

    query, params = conn.execute.call_args.args
    assert conn.read_only is True
    assert "SELECT d.device_id, d.tenant_id, d.site_id" in query
    assert "d.lifecycle_status = 'active'" in query
    assert "ORDER BY" in query and "LIMIT %s" in query
    assert params == (TENANT_ID, SITE_ID, limit)
    assert devices == [OFFICE]
    assert isinstance(devices[0].device_id, UUID)
    connect.return_value.__exit__.assert_called_once()


def test_empty_inventory():
    with patch("simulator.inventory.psycopg.connect") as connect:
        conn = connect.return_value.__enter__.return_value
        conn.execute.return_value.fetchall.return_value = []
        with pytest.raises(RuntimeError, match="No active POC devices"):
            load_devices()


@pytest.mark.parametrize("kind", sorted(MEASUREMENT_FIELDS))
def test_wire_contract_and_seed(kind):
    device = replace(OFFICE, device_type=kind)
    now = MONDAY.astimezone(timezone(timedelta(hours=2)))
    first = TelemetryGenerator(10, seed=123)
    second = TelemetryGenerator(10, seed=123)
    for sequence in range(1, 4):
        event = first.next_event(device, now)
        replay = second.next_event(device, now)
        assert event.measurements == replay.measurements
        assert event.event_id != replay.event_id
        assert event.timestamp == MONDAY and event.timestamp.tzinfo == UTC
        payload = json.loads(event.model_dump_json())
        assert payload == {
            "event_id": str(event.event_id),
            "device_id": str(OFFICE.device_id),
            "tenant_id": str(TENANT_ID),
            "site_id": str(SITE_ID),
            "timestamp": "2026-12-14T09:00:00Z",
            "sequence_number": sequence,
            "device_type": kind,
            "measurements": event.measurements,
        }
        assert set(event.measurements) == MEASUREMENT_FIELDS[kind]
        assert TelemetryEvent.model_validate(payload) == event


def test_sequences_and_energy_are_per_device():
    generator = TelemetryGenerator(10, seed=5)
    meter = replace(OFFICE, device_type="energy_meter")
    other = replace(meter, device_id=UUID(int=3))
    events = [generator.next_event(d, MONDAY) for d in (meter, other, meter)]
    assert [e.sequence_number for e in events] == [1, 1, 2]
    assert len({e.event_id for e in events}) == 3
    a, b, c = [e.measurements for e in events]
    for reading in (a, b, c):
        assert reading["current"] == round(reading["power"] / reading["voltage"], 2)
    assert b["energy"] == round(b["power"] * 10 / 3_600_000, 6)
    assert c["energy"] == round((a["power"] + c["power"]) * 10 / 3_600_000, 6)
    assert c["energy"] > a["energy"]


@pytest.mark.parametrize(
    "now,busy",
    [(MONDAY, True), (MONDAY.replace(hour=20), False), (MONDAY.replace(day=13), False)],
)
def test_room_schedule(now, busy):
    generator = TelemetryGenerator(10, seed=7)

    def readings(kind, room="office"):
        device = replace(OFFICE, device_type=kind, room_type=room)
        return generator.next_event(device, now).measurements

    assert readings("occupancy_sensor")["occupancy"] is busy
    light = readings("smart_lighting")
    assert light["light_status"] is busy
    assert (light["power"] > 0) is busy
    assert (readings("hvac")["fan_speed"] > 0) is busy
    assert readings("hvac", "server_room")["mode"] == "cool"
    assert 20 <= readings("environmental_sensor")["temperature"] <= 26
