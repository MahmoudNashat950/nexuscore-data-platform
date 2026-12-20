"""Unit tests for dry-run operational metadata reconciliation planner (INT-002/012 prep)."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import pytest

from nexuscore_ingestion.contracts_v2 import (
    MetadataSyncBatch,
    OperationalDeviceSnapshot,
    OperationalEntitySnapshot,
    RoomEntityLink,
)
from nexuscore_ingestion.metadata_reconciler import (
    ExistingDeviceRecord,
    ExistingEntityRecord,
    plan_metadata_reconciliation,
)


def _uuid(n: int) -> UUID:
    return UUID(f"00000000-0000-4000-8000-{n:012d}")


def test_poc_provisioner_immunity_and_source_collision_isolation() -> None:
    poc_dev = ExistingDeviceRecord(
        device_id=_uuid(1),
        source_system="poc_provisioner",
        name="POC-ENV-001",
        protocol_type="mqtt_poc",
        is_enabled=True,
    )
    poc_ent = ExistingEntityRecord(
        entity_id=_uuid(101),
        device_id=_uuid(1),
        source_system="poc_provisioner",
        name="POC Temp",
        protocol_type="mqtt_poc",
        entity_domain="sensor",
    )

    # Even on a complete snapshot omitting POC rows (or colliding with a POC UUID),
    # POC records remain 100% untouched and collisions are quarantined.
    batch = MetadataSyncBatch(
        snapshot_id=_uuid(900),
        captured_at=datetime(2026, 12, 20, 3, 0, tzinfo=UTC),
        is_complete_snapshot=True,
        devices=[
            OperationalDeviceSnapshot(
                device_id=_uuid(1),  # Collides with POC device!
                name="Accidental Collision",
                protocol_type="zigbee",
                is_enabled=True,
            ),
            OperationalDeviceSnapshot(
                device_id=_uuid(2),
                name="SW Zigbee Hub",
                protocol_type="zigbee",
                is_enabled=True,
            ),
        ],
        entities=[
            OperationalEntitySnapshot(
                entity_id=_uuid(101),  # Collides with POC entity!
                device_id=_uuid(2),
                name="Colliding Entity",
                protocol_type="zigbee",
                entity_domain="sensor",
            ),
            OperationalEntitySnapshot(
                entity_id=_uuid(102),
                device_id=_uuid(1),  # Parent was quarantined due to POC collision -> orphan!
                name="Child of Colliding Parent",
                protocol_type="zigbee",
                entity_domain="sensor",
            ),
        ],
    )

    plan = plan_metadata_reconciliation(
        batch,
        existing_devices=[poc_dev],
        existing_entities=[poc_ent],
    )
    assert plan.status == "ready"
    assert plan.preserved_non_backend_devices == 1
    assert plan.preserved_non_backend_entities == 1
    assert [d.device_id for d in plan.devices_to_insert] == [_uuid(2)]
    assert plan.devices_to_retire == ()
    assert plan.entities_to_retire == ()
    assert plan.source_collision_device_ids == (_uuid(1),)
    assert plan.source_collision_entity_ids == (_uuid(101),)
    assert plan.orphan_entity_ids == (_uuid(102),)


def test_incomplete_snapshot_suppresses_retirement_and_supports_delta_entities() -> None:
    sw_dev_1 = ExistingDeviceRecord(
        device_id=_uuid(10),
        source_system="software_backend",
        name="Floor 1 Controller",
        protocol_type="matter",
        is_enabled=True,
    )
    sw_dev_2 = ExistingDeviceRecord(
        device_id=_uuid(11),
        source_system="software_backend",
        name="Floor 2 Controller",
        protocol_type="matter",
        is_enabled=True,
    )

    # Partial snapshot: omits sw_dev_1 and sw_dev_2 from batch.devices, but adds a new entity
    # referencing already-existing sw_dev_1.
    batch = MetadataSyncBatch(
        snapshot_id=_uuid(901),
        captured_at=datetime(2026, 12, 20, 3, 5, tzinfo=UTC),
        is_complete_snapshot=False,
        devices=[],
        entities=[
            OperationalEntitySnapshot(
                entity_id=_uuid(201),
                device_id=_uuid(10),
                name="CO2 Channel",
                protocol_type="matter",
                entity_domain="sensor",
            )
        ],
    )

    plan = plan_metadata_reconciliation(batch, existing_devices=[sw_dev_1, sw_dev_2])
    assert plan.status == "ready"
    assert plan.retirement_suppressed_reason == "incomplete_snapshot"
    assert plan.devices_to_retire == ()
    assert [e.entity_id for e in plan.entities_to_insert] == [_uuid(201)]


def test_mass_retirement_circuit_breaker_aborts_with_zero_mutations() -> None:
    existing = [
        ExistingDeviceRecord(
            device_id=_uuid(i),
            source_system="software_backend",
            name=f"SW-DEV-{i}",
            protocol_type="knx",
            is_enabled=True,
        )
        for i in range(1, 5)
    ]
    # Complete snapshot omits 2 of 4 active backend devices (50% > 25% limit)
    # and also tries to insert a new device _uuid(99).
    batch = MetadataSyncBatch(
        snapshot_id=_uuid(902),
        captured_at=datetime(2026, 12, 20, 3, 10, tzinfo=UTC),
        is_complete_snapshot=True,
        devices=[
            OperationalDeviceSnapshot(
                device_id=_uuid(1), name="SW-DEV-1", protocol_type="knx", is_enabled=True
            ),
            OperationalDeviceSnapshot(
                device_id=_uuid(2), name="SW-DEV-2", protocol_type="knx", is_enabled=True
            ),
            OperationalDeviceSnapshot(
                device_id=_uuid(99), name="SW-DEV-99", protocol_type="knx", is_enabled=True
            ),
        ],
        entities=[],
    )

    plan = plan_metadata_reconciliation(
        batch,
        existing_devices=existing,
        max_retirement_ratio=0.25,
    )
    assert plan.status == "aborted_circuit_breaker"
    assert plan.retirement_suppressed_reason == "circuit_breaker_tripped"
    assert plan.retirement_ratio == 0.5
    assert plan.would_retire_device_count == 2
    # Zero mutations permitted when circuit breaker trips:
    assert plan.devices_to_insert == ()
    assert plan.devices_to_update == ()
    assert plan.devices_to_disable == ()
    assert plan.devices_to_retire == ()
    assert plan.entities_to_insert == ()
    assert plan.entities_to_update == ()
    assert plan.entities_to_retire == ()
    assert plan.valid_room_entity_links == ()


def test_orphan_entities_dangling_room_links_domain_conflict_and_soft_retirement() -> None:
    existing_devs = [
        ExistingDeviceRecord(
            device_id=_uuid(10),
            source_system="software_backend",
            name="GW-10",
            protocol_type="zigbee",
            is_enabled=True,
        ),
        ExistingDeviceRecord(
            device_id=_uuid(11),
            source_system="software_backend",
            name="GW-11",
            protocol_type="zigbee",
            is_enabled=True,
        ),
        ExistingDeviceRecord(
            device_id=_uuid(12),
            source_system="software_backend",
            name="GW-12",
            protocol_type="zigbee",
            is_enabled=True,
        ),
        ExistingDeviceRecord(
            device_id=_uuid(13),
            source_system="software_backend",
            name="GW-13",
            protocol_type="zigbee",
            is_enabled=True,
        ),
    ]
    existing_ents = [
        ExistingEntityRecord(
            entity_id=_uuid(110),
            device_id=_uuid(10),
            source_system="software_backend",
            name="Relay 1",
            protocol_type="zigbee",
            entity_domain="switch",
            features=("on_off",),
        ),
        ExistingEntityRecord(
            entity_id=_uuid(111),
            device_id=_uuid(11),
            source_system="software_backend",
            name="Temp 1",
            protocol_type="zigbee",
            entity_domain="sensor",
        ),
    ]
    room_a = _uuid(500)
    unknown_room = _uuid(599)

    # Complete snapshot:
    # - _uuid(10) stays active & renamed -> devices_to_update
    # - _uuid(11) disabled -> devices_to_disable
    # - _uuid(12) unchanged
    # - _uuid(13) omitted -> 1/4 = 0.25 <= 0.25 -> soft-retired!
    # - _uuid(14) new -> devices_to_insert
    # - entity _uuid(110) attempts illegal domain change switch -> light -> domain_mutation_conflict!
    # - entity _uuid(111) updated features -> entities_to_update
    # - entity _uuid(199) references missing device _uuid(999) -> orphan_entity_ids!
    batch = MetadataSyncBatch(
        snapshot_id=_uuid(903),
        captured_at=datetime(2026, 12, 20, 3, 15, tzinfo=UTC),
        is_complete_snapshot=True,
        devices=[
            OperationalDeviceSnapshot(
                device_id=_uuid(10), name="GW-10-RENAMED", protocol_type="zigbee", is_enabled=True
            ),
            OperationalDeviceSnapshot(
                device_id=_uuid(11), name="GW-11", protocol_type="zigbee", is_enabled=False
            ),
            OperationalDeviceSnapshot(
                device_id=_uuid(12), name="GW-12", protocol_type="zigbee", is_enabled=True
            ),
            OperationalDeviceSnapshot(
                device_id=_uuid(14), name="GW-14-NEW", protocol_type="zigbee", is_enabled=True
            ),
        ],
        entities=[
            OperationalEntitySnapshot(
                entity_id=_uuid(110),
                device_id=_uuid(10),
                name="Relay 1",
                protocol_type="zigbee",
                entity_domain="light",  # Mutated from "switch"
            ),
            OperationalEntitySnapshot(
                entity_id=_uuid(111),
                device_id=_uuid(11),
                name="Temp 1",
                protocol_type="zigbee",
                entity_domain="sensor",
                features=["temperature"],
            ),
            OperationalEntitySnapshot(
                entity_id=_uuid(199),
                device_id=_uuid(999),
                name="Orphan",
                protocol_type="zigbee",
                entity_domain="sensor",
            ),
        ],
        room_entity_links=[
            RoomEntityLink(room_id=room_a, entity_id=_uuid(111), association_role="primary"),
            RoomEntityLink(room_id=room_a, entity_id=_uuid(111), association_role="primary"),
            RoomEntityLink(room_id=unknown_room, entity_id=_uuid(111)),
            RoomEntityLink(room_id=room_a, entity_id=_uuid(199)),
            RoomEntityLink(room_id=room_a, entity_id=_uuid(110)),
        ],
    )

    plan = plan_metadata_reconciliation(
        batch,
        existing_devices=existing_devs,
        existing_entities=existing_ents,
        known_room_ids={room_a},
        max_retirement_ratio=0.25,
    )
    assert plan.status == "ready"
    assert [d.device_id for d in plan.devices_to_insert] == [_uuid(14)]
    assert [d.device_id for d in plan.devices_to_update] == [_uuid(10)]
    assert [d.device_id for d in plan.devices_to_disable] == [_uuid(11)]
    assert plan.devices_to_retire == (_uuid(13),)
    assert [e.entity_id for e in plan.entities_to_update] == [_uuid(111)]
    assert plan.domain_mutation_conflict_entity_ids == (_uuid(110),)
    assert plan.orphan_entity_ids == (_uuid(199),)
    assert len(plan.valid_room_entity_links) == 1
    assert plan.valid_room_entity_links[0].entity_id == _uuid(111)
    assert len(plan.dangling_room_entity_links) == 3


def test_duplicate_batch_ids_and_conflicting_room_roles_fail_closed() -> None:
    dup_batch = MetadataSyncBatch(
        snapshot_id=_uuid(904),
        captured_at=datetime(2026, 12, 20, 3, 20, tzinfo=UTC),
        is_complete_snapshot=False,
        devices=[
            OperationalDeviceSnapshot(
                device_id=_uuid(1), name="A", protocol_type="zigbee", is_enabled=True
            ),
            OperationalDeviceSnapshot(
                device_id=_uuid(1), name="B", protocol_type="zigbee", is_enabled=True
            ),
        ],
        entities=[],
    )
    with pytest.raises(ValueError, match="Duplicate device_id"):
        plan_metadata_reconciliation(dup_batch)

    role_conflict_batch = MetadataSyncBatch(
        snapshot_id=_uuid(905),
        captured_at=datetime(2026, 12, 20, 3, 21, tzinfo=UTC),
        is_complete_snapshot=True,
        devices=[
            OperationalDeviceSnapshot(
                device_id=_uuid(1), name="A", protocol_type="zigbee", is_enabled=True
            )
        ],
        entities=[
            OperationalEntitySnapshot(
                entity_id=_uuid(2),
                device_id=_uuid(1),
                name="E",
                protocol_type="zigbee",
                entity_domain="sensor",
            )
        ],
        room_entity_links=[
            RoomEntityLink(room_id=_uuid(50), entity_id=_uuid(2), association_role="primary"),
            RoomEntityLink(room_id=_uuid(50), entity_id=_uuid(2), association_role="served"),
        ],
    )
    with pytest.raises(ValueError, match="Conflicting association_role"):
        plan_metadata_reconciliation(role_conflict_batch)
