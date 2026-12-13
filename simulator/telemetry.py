from collections import Counter, defaultdict
from datetime import UTC, datetime
from random import Random
from uuid import UUID, uuid4

from nexuscore_ingestion.schemas import TelemetryEvent

from .inventory import Device


def workday(now: datetime) -> bool:
    return now.weekday() < 5 and 8 <= now.hour < 18


def occupied(device: Device, now: datetime) -> bool:
    """Give all sensors in a room the same UTC workday schedule."""
    if not workday(now):
        return False

    slot = now.hour * 4 + now.minute // 15
    phase = slot + device.room_id.int
    if device.room_type == "meeting_room":
        return phase % 4 < 2
    if device.room_type == "corridor":
        return phase % 3 == 0
    return device.room_type == "office" and now.hour != 12


class TelemetryGenerator:
    def __init__(self, interval: float, seed: int | None = None) -> None:
        self.interval = interval
        self.random = Random(seed)
        self.sequences: Counter[UUID] = Counter()
        self.energy_kwh: dict[UUID, float] = defaultdict(float)

    def next_event(self, device: Device, now: datetime) -> TelemetryEvent:
        timestamp = now.astimezone(UTC)
        self.sequences[device.device_id] += 1
        return TelemetryEvent(
            event_id=uuid4(),
            device_id=device.device_id,
            tenant_id=str(device.tenant_id),
            site_id=str(device.site_id),
            timestamp=timestamp,
            sequence_number=self.sequences[device.device_id],
            device_type=device.device_type,
            measurements=self._measurements(device, timestamp),
        )

    def _measurements(self, device: Device, now: datetime) -> dict:
        uniform = self.random.uniform
        busy = occupied(device, now)
        server = device.room_type == "server_room"
        temperature = 21 if server else 23 if busy else 25

        match device.device_type:
            case "environmental_sensor":
                air_range = (650, 850) if busy else (410, 520)
                return {
                    "temperature": round(temperature + uniform(-0.3, 0.3), 1),
                    "humidity": round(uniform(43, 47), 1),
                    "air_quality": self.random.randint(*air_range),
                }
            case "energy_meter":
                base = 3500 if server else 2200 if workday(now) else 650
                power = round(base * uniform(0.94, 1.06), 1)
                voltage = round(uniform(228, 232), 1)
                # Integrate watts over one simulated interval, retaining precision.
                self.energy_kwh[device.device_id] += power * self.interval / 3_600_000
                return {
                    "power": power,
                    "voltage": voltage,
                    "current": round(power / voltage, 2),
                    "energy": round(self.energy_kwh[device.device_id], 6),
                }
            case "occupancy_sensor":
                return {
                    "occupancy": busy,
                    "motion_detected": busy and self.random.random() < 0.65,
                }
            case "smart_lighting":
                brightness = self.random.randint(70, 85) if busy else 0
                return {
                    "brightness": brightness,
                    "light_status": busy,
                    "power": round(12 * brightness / 100, 1),
                }
            case "hvac":
                cooling = busy or server
                fan = self.random.randint(45, 65) if cooling else 0
                return {
                    "temperature": round(temperature + uniform(-0.3, 0.3), 1),
                    "mode": "cool" if cooling else "off",
                    "fan_speed": fan,
                    "power": 300 + 12 * fan if cooling else 0,
                }
            case _:
                raise ValueError(f"Unsupported device type: {device.device_type}")
