from datetime import UTC, datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError

from nexuscore_ingestion.contracts_v2 import (
    MetadataSyncBatch,
    ObservationProvenance,
    OperationalDeviceSnapshot,
    OperationalEntitySnapshot,
    TelemetryEventV2,
)


def test_metadata_sync_batch_valid_and_rejects_sensitive_fields():
    dev_id = uuid4()
    ent_id = uuid4()
    batch = MetadataSyncBatch(
        snapshot_id=uuid4(),
        captured_at=datetime(2026, 12, 20, 10, 0, 0, tzinfo=UTC),
        is_complete_snapshot=True,
        devices=[
            OperationalDeviceSnapshot(
                device_id=dev_id,
                name="Controller A",
                protocol_type="zigbee",
                is_enabled=True,
            )
        ],
        entities=[
            OperationalEntitySnapshot(
                entity_id=ent_id,
                device_id=dev_id,
                name="Temp Channel 1",
                protocol_type="zigbee",
                entity_domain="sensor",
                features=["temperature"],
            )
        ],
        room_entity_links=[],
    )
    assert batch.contract_version == "1.0"
    assert batch.entities[0].entity_domain == "sensor"

    for forbidden_key in ("endpoint_fields", "password_hash", "refresh_token"):
        with pytest.raises(ValidationError):
            OperationalDeviceSnapshot(
                device_id=dev_id,
                name="Controller A",
                protocol_type="zigbee",
                is_enabled=True,
                **{forbidden_key: "secret"},
            )


def test_telemetry_event_v2_separates_device_type_and_entity_domain():
    ev = TelemetryEventV2(
        event_id=uuid4(),
        device_id=uuid4(),
        entity_id=uuid4(),
        timestamp=datetime(2026, 12, 20, 10, 15, 0, tzinfo=UTC),
        sequence_number=1,
        device_type=None,
        entity_domain="sensor",
        provenance=ObservationProvenance.PHYSICAL,
        measurements={"temperature": 22.4},
        units={"temperature": "celsius"},
    )
    assert ev.schema_version == "2.0"
    assert ev.provenance is ObservationProvenance.PHYSICAL
    assert ev.device_type is None
    assert ev.entity_domain == "sensor"


def test_telemetry_event_v2_rejects_naive_ts_nonfinite_and_extra_fields():
    base = dict(
        event_id=uuid4(),
        device_id=uuid4(),
        sequence_number=1,
        provenance="physical",
        measurements={"temperature": 21.0},
    )
    with pytest.raises(ValidationError, match="timezone"):
        TelemetryEventV2(**base, timestamp=datetime(2026, 12, 20, 10, 0, 0))

    with pytest.raises(ValidationError, match="Non-finite"):
        TelemetryEventV2(
            **{**base, "measurements": {"temperature": float("inf")}},
            timestamp=datetime(2026, 12, 20, 10, 0, 0, tzinfo=UTC),
        )

    with pytest.raises(ValidationError):
        TelemetryEventV2(
            **base,
            timestamp=datetime(2026, 12, 20, 10, 0, 0, tzinfo=UTC),
            unexpected_field="nope",
        )
