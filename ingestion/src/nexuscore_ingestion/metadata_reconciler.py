"""Dry-run operational metadata reconciliation planner (INT-002 / INT-012 prep).

Pure-Python planner operating over ``contracts_v2.MetadataSyncBatch`` with zero
database writes and zero schema dependencies. Enforces:
1. Strict ``poc_provisioner`` immunity (never alters or collides with non-backend rows).
2. Orphan entity and dangling ``spaces.room_entities`` link isolation.
3. ``DEC-V3-01`` entity-domain immutability conflict isolation by default.
4. ``DEC-V3-02`` ``is_complete_snapshot`` gate before any soft-retirement.
5. ``DEC-V3-02`` mass-retirement circuit breaker (aborts with zero mutations).
6. Soft-retirement only (never plans hard deletions of devices or entities).

Status: CANDIDATE OFFLINE SCAFFOLD — PENDING INT-00 & MIGRATION 004 APPROVAL.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Set as AbstractSet
from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import UUID

from nexuscore_ingestion.contracts_v2 import (
    MetadataSyncBatch,
    OperationalDeviceSnapshot,
    OperationalEntitySnapshot,
    RoomEntityLink,
)


BACKEND_SOURCE = "software_backend"
LifecycleStatus = Literal["active", "disabled", "retired"]
PlanStatus = Literal["ready", "aborted_circuit_breaker"]


@dataclass(frozen=True)
class ExistingDeviceRecord:
    device_id: UUID
    source_system: str
    name: str
    protocol_type: str
    is_enabled: bool
    lifecycle_status: LifecycleStatus = "active"
    tenant_id: UUID | None = None
    site_id: UUID | None = None


@dataclass(frozen=True)
class ExistingEntityRecord:
    entity_id: UUID
    device_id: UUID
    source_system: str
    name: str
    protocol_type: str
    entity_domain: str
    features: tuple[str, ...] = ()
    properties: dict[str, Any] = field(default_factory=dict)
    lifecycle_status: LifecycleStatus = "active"


@dataclass(frozen=True)
class ReconciliationPlan:
    snapshot_id: UUID
    status: PlanStatus
    is_complete_snapshot: bool
    preserved_non_backend_devices: int
    preserved_non_backend_entities: int
    devices_to_insert: tuple[OperationalDeviceSnapshot, ...]
    devices_to_update: tuple[OperationalDeviceSnapshot, ...]
    devices_to_disable: tuple[OperationalDeviceSnapshot, ...]
    devices_to_retire: tuple[UUID, ...]
    entities_to_insert: tuple[OperationalEntitySnapshot, ...]
    entities_to_update: tuple[OperationalEntitySnapshot, ...]
    entities_to_retire: tuple[UUID, ...]
    valid_room_entity_links: tuple[RoomEntityLink, ...]
    source_collision_device_ids: tuple[UUID, ...]
    source_collision_entity_ids: tuple[UUID, ...]
    orphan_entity_ids: tuple[UUID, ...]
    domain_mutation_conflict_entity_ids: tuple[UUID, ...]
    dangling_room_entity_links: tuple[RoomEntityLink, ...]
    retirement_suppressed_reason: str | None
    retirement_ratio: float
    would_retire_device_count: int
    would_retire_entity_count: int


def _device_needs_update(
    incoming: OperationalDeviceSnapshot,
    existing: ExistingDeviceRecord,
    target_lifecycle: LifecycleStatus,
) -> bool:
    return (
        incoming.name != existing.name
        or incoming.protocol_type != existing.protocol_type
        or incoming.is_enabled != existing.is_enabled
        or existing.lifecycle_status != target_lifecycle
        or incoming.tenant_id != existing.tenant_id
        or incoming.site_id != existing.site_id
    )


def _entity_needs_update(
    incoming: OperationalEntitySnapshot,
    existing: ExistingEntityRecord,
) -> bool:
    return (
        incoming.device_id != existing.device_id
        or incoming.name != existing.name
        or incoming.protocol_type != existing.protocol_type
        or incoming.entity_domain != existing.entity_domain
        or tuple(incoming.features) != tuple(existing.features)
        or incoming.properties != existing.properties
        or existing.lifecycle_status != "active"
    )


def plan_metadata_reconciliation(
    batch: MetadataSyncBatch,
    *,
    existing_devices: Iterable[ExistingDeviceRecord] = (),
    existing_entities: Iterable[ExistingEntityRecord] = (),
    known_room_ids: AbstractSet[UUID] | None = None,
    allow_retirement: bool = True,
    max_retirement_ratio: float = 0.25,
    allow_entity_domain_mutation: bool = False,
) -> ReconciliationPlan:
    """Compute a deterministic, side-effect-free reconciliation plan for a sync batch."""
    if (
        not math.isfinite(max_retirement_ratio)
        or max_retirement_ratio < 0.0
        or max_retirement_ratio > 1.0
    ):
        raise ValueError("max_retirement_ratio must be finite and between 0.0 and 1.0")

    seen_batch_devices: set[UUID] = set()
    for dev in batch.devices:
        if dev.device_id in seen_batch_devices:
            raise ValueError(f"Duplicate device_id in MetadataSyncBatch: {dev.device_id}")
        seen_batch_devices.add(dev.device_id)

    seen_batch_entities: set[UUID] = set()
    for ent in batch.entities:
        if ent.entity_id in seen_batch_entities:
            raise ValueError(f"Duplicate entity_id in MetadataSyncBatch: {ent.entity_id}")
        seen_batch_entities.add(ent.entity_id)

    protected_device_ids: set[UUID] = set()
    backend_devices: dict[UUID, ExistingDeviceRecord] = {}
    for rec in existing_devices:
        if rec.device_id in protected_device_ids or rec.device_id in backend_devices:
            raise ValueError(f"Duplicate existing device_id: {rec.device_id}")
        if rec.source_system != BACKEND_SOURCE:
            protected_device_ids.add(rec.device_id)
        else:
            backend_devices[rec.device_id] = rec

    protected_entity_ids: set[UUID] = set()
    backend_entities: dict[UUID, ExistingEntityRecord] = {}
    for rec in existing_entities:
        if rec.entity_id in protected_entity_ids or rec.entity_id in backend_entities:
            raise ValueError(f"Duplicate existing entity_id: {rec.entity_id}")
        if rec.source_system != BACKEND_SOURCE:
            protected_entity_ids.add(rec.entity_id)
        else:
            backend_entities[rec.entity_id] = rec

    devices_to_insert: list[OperationalDeviceSnapshot] = []
    devices_to_update: list[OperationalDeviceSnapshot] = []
    devices_to_disable: list[OperationalDeviceSnapshot] = []
    collision_device_ids: list[UUID] = []
    valid_parent_device_ids: set[UUID] = set()

    for incoming_dev in batch.devices:
        if incoming_dev.device_id in protected_device_ids:
            collision_device_ids.append(incoming_dev.device_id)
            continue

        valid_parent_device_ids.add(incoming_dev.device_id)
        existing_dev = backend_devices.get(incoming_dev.device_id)
        target_lifecycle: LifecycleStatus = "active" if incoming_dev.is_enabled else "disabled"

        if existing_dev is None:
            devices_to_insert.append(incoming_dev)
            if not incoming_dev.is_enabled:
                devices_to_disable.append(incoming_dev)
        else:
            if not incoming_dev.is_enabled and (
                existing_dev.is_enabled or existing_dev.lifecycle_status != "disabled"
            ):
                devices_to_disable.append(incoming_dev)
            elif _device_needs_update(incoming_dev, existing_dev, target_lifecycle):
                devices_to_update.append(incoming_dev)

    if not batch.is_complete_snapshot:
        # Partial delta snapshots may reference already-synced active/disabled backend devices.
        for dev_id, rec in backend_devices.items():
            if rec.lifecycle_status != "retired":
                valid_parent_device_ids.add(dev_id)

    entities_to_insert: list[OperationalEntitySnapshot] = []
    entities_to_update: list[OperationalEntitySnapshot] = []
    collision_entity_ids: list[UUID] = []
    orphan_entity_ids: list[UUID] = []
    domain_conflict_ids: list[UUID] = []
    valid_entity_ids: set[UUID] = set()

    for incoming_ent in batch.entities:
        if incoming_ent.entity_id in protected_entity_ids:
            collision_entity_ids.append(incoming_ent.entity_id)
            continue
        if incoming_ent.device_id not in valid_parent_device_ids:
            orphan_entity_ids.append(incoming_ent.entity_id)
            continue

        existing_ent = backend_entities.get(incoming_ent.entity_id)
        if existing_ent is None:
            entities_to_insert.append(incoming_ent)
            valid_entity_ids.add(incoming_ent.entity_id)
        else:
            if (
                not allow_entity_domain_mutation
                and incoming_ent.entity_domain != existing_ent.entity_domain
            ):
                domain_conflict_ids.append(incoming_ent.entity_id)
                continue
            valid_entity_ids.add(incoming_ent.entity_id)
            if _entity_needs_update(incoming_ent, existing_ent):
                entities_to_update.append(incoming_ent)

    if not batch.is_complete_snapshot:
        for ent_id, rec in backend_entities.items():
            if rec.lifecycle_status != "retired" and ent_id not in domain_conflict_ids:
                valid_entity_ids.add(ent_id)

    valid_links: list[RoomEntityLink] = []
    dangling_links: list[RoomEntityLink] = []
    seen_room_entity_roles: dict[tuple[UUID, UUID], str | None] = {}

    for link in batch.room_entity_links:
        room_ok = known_room_ids is None or link.room_id in known_room_ids
        entity_ok = link.entity_id in valid_entity_ids
        if not (room_ok and entity_ok):
            dangling_links.append(link)
            continue

        pair = (link.room_id, link.entity_id)
        if pair in seen_room_entity_roles:
            if seen_room_entity_roles[pair] != link.association_role:
                raise ValueError(
                    f"Conflicting association_role for room_id={link.room_id}, entity_id={link.entity_id}"
                )
            continue
        seen_room_entity_roles[pair] = link.association_role
        valid_links.append(link)

    non_retired_devices = [
        dev_id for dev_id, rec in backend_devices.items() if rec.lifecycle_status != "retired"
    ]
    non_retired_entities = [
        ent_id for ent_id, rec in backend_entities.items() if rec.lifecycle_status != "retired"
    ]

    retirement_suppressed_reason: str | None = None
    devices_to_retire: list[UUID] = []
    entities_to_retire: list[UUID] = []
    retirement_ratio = 0.0

    if not batch.is_complete_snapshot:
        retirement_suppressed_reason = "incomplete_snapshot"
    elif not allow_retirement:
        retirement_suppressed_reason = "retirement_disabled"
    else:
        devices_to_retire = sorted(
            (dev_id for dev_id in non_retired_devices if dev_id not in seen_batch_devices),
            key=str,
        )
        entities_to_retire = sorted(
            (ent_id for ent_id in non_retired_entities if ent_id not in seen_batch_entities),
            key=str,
        )
        dev_ratio = (
            len(devices_to_retire) / len(non_retired_devices)
            if non_retired_devices
            else 0.0
        )
        ent_ratio = (
            len(entities_to_retire) / len(non_retired_entities)
            if non_retired_entities
            else 0.0
        )
        retirement_ratio = round(max(dev_ratio, ent_ratio), 6)

        if retirement_ratio > max_retirement_ratio:
            return ReconciliationPlan(
                snapshot_id=batch.snapshot_id,
                status="aborted_circuit_breaker",
                is_complete_snapshot=batch.is_complete_snapshot,
                preserved_non_backend_devices=len(protected_device_ids),
                preserved_non_backend_entities=len(protected_entity_ids),
                devices_to_insert=(),
                devices_to_update=(),
                devices_to_disable=(),
                devices_to_retire=(),
                entities_to_insert=(),
                entities_to_update=(),
                entities_to_retire=(),
                valid_room_entity_links=(),
                source_collision_device_ids=tuple(collision_device_ids),
                source_collision_entity_ids=tuple(collision_entity_ids),
                orphan_entity_ids=tuple(orphan_entity_ids),
                domain_mutation_conflict_entity_ids=tuple(domain_conflict_ids),
                dangling_room_entity_links=tuple(dangling_links),
                retirement_suppressed_reason="circuit_breaker_tripped",
                retirement_ratio=retirement_ratio,
                would_retire_device_count=len(devices_to_retire),
                would_retire_entity_count=len(entities_to_retire),
            )

    return ReconciliationPlan(
        snapshot_id=batch.snapshot_id,
        status="ready",
        is_complete_snapshot=batch.is_complete_snapshot,
        preserved_non_backend_devices=len(protected_device_ids),
        preserved_non_backend_entities=len(protected_entity_ids),
        devices_to_insert=tuple(devices_to_insert),
        devices_to_update=tuple(devices_to_update),
        devices_to_disable=tuple(devices_to_disable),
        devices_to_retire=tuple(devices_to_retire),
        entities_to_insert=tuple(entities_to_insert),
        entities_to_update=tuple(entities_to_update),
        entities_to_retire=tuple(entities_to_retire),
        valid_room_entity_links=tuple(valid_links),
        source_collision_device_ids=tuple(collision_device_ids),
        source_collision_entity_ids=tuple(collision_entity_ids),
        orphan_entity_ids=tuple(orphan_entity_ids),
        domain_mutation_conflict_entity_ids=tuple(domain_conflict_ids),
        dangling_room_entity_links=tuple(dangling_links),
        retirement_suppressed_reason=retirement_suppressed_reason,
        retirement_ratio=retirement_ratio,
        would_retire_device_count=len(devices_to_retire),
        would_retire_entity_count=len(entities_to_retire),
    )
