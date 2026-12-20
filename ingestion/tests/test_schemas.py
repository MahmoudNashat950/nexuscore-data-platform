import pytest
from pydantic import ValidationError

from nexuscore_ingestion.schemas import TelemetryEvent


@pytest.fixture
def base_event():
    return {
        "event_id": "550e8400-e29b-41d4-a716-446655440000",
        "device_id": "550e8400-e29b-41d4-a716-446655440001",
        "tenant_id": "TEN-001",
        "site_id": "SITE-001",
        "timestamp": "2026-11-02T10:00:00Z",
        "sequence_number": 1,
        "device_type": "environmental_sensor",
    }


def test_valid_telemetry_event(base_event):
    event = TelemetryEvent(
        **base_event,
        measurements={"temperature": 25.5, "humidity": 45},
    )
    assert event.device_type == "environmental_sensor"


def test_sequence_number_accepts_bigint_max(base_event):
    base_event["sequence_number"] = 2**63 - 1
    event = TelemetryEvent(**base_event, measurements={"temperature": 25.5})
    assert event.sequence_number == 2**63 - 1


@pytest.mark.parametrize("sequence", [2**63, True, False, "1", 1.0, 0, -1])
def test_sequence_number_requires_positive_bigint(base_event, sequence):
    base_event["sequence_number"] = sequence
    with pytest.raises(ValidationError) as exc:
        TelemetryEvent(**base_event, measurements={"temperature": 25.5})
    assert exc.value.errors()[0]["loc"] == ("sequence_number",)


@pytest.mark.parametrize("number", [float("nan"), float("inf"), float("-inf")])
def test_reject_non_finite_measurement(base_event, number):
    with pytest.raises(ValidationError, match="Non-finite measurement"):
        TelemetryEvent(**base_event, measurements={"temperature": number})


def test_integer_measurement_is_not_limited_to_bigint_or_float(base_event):
    event = TelemetryEvent(**base_event, measurements={"air_quality": 10**400})
    assert event.measurements["air_quality"] == 10**400


def test_reject_integer_exceeding_jsonb_numeric_range(base_event):
    with pytest.raises(ValidationError):
        TelemetryEvent(**base_event, measurements={"air_quality": 10**131_072})


@pytest.mark.parametrize("mode", ["co\x00ol", "\ud800", "\udfff"])
def test_reject_jsonb_incompatible_measurement_string(base_event, mode):
    base_event["device_type"] = "hvac"
    with pytest.raises(ValidationError, match="Measurement 'mode'"):
        TelemetryEvent(**base_event, measurements={"mode": mode})


def test_accept_unicode_measurement_string(base_event):
    base_event["device_type"] = "hvac"
    mode = "تبريد ❄️ 🌡️"
    event = TelemetryEvent(**base_event, measurements={"mode": mode})
    assert event.measurements["mode"] == mode


def test_reject_invalid_device_type(base_event):
    base_event["device_type"] = "unknown_device"

    with pytest.raises(ValidationError):
        TelemetryEvent(**base_event, measurements={"temperature": 25.5})


def test_reject_invalid_measurement_field(base_event):
    with pytest.raises(ValidationError):
        TelemetryEvent(**base_event, measurements={"voltage": 220})


def test_reject_empty_measurements(base_event):
    with pytest.raises(ValidationError):
        TelemetryEvent(**base_event, measurements={})


def test_reject_invalid_measurement_type(base_event):
    with pytest.raises(ValidationError):
        TelemetryEvent(**base_event, measurements={"temperature": "hot"})


def test_reject_boolean_as_numeric_measurement(base_event):
    with pytest.raises(ValidationError):
        TelemetryEvent(**base_event, measurements={"temperature": True})


def test_accept_boolean_measurement(base_event):
    base_event["device_type"] = "occupancy_sensor"

    event = TelemetryEvent(
        **base_event,
        measurements={"occupancy": True, "motion_detected": False},
    )

    assert event.measurements["occupancy"] is True
