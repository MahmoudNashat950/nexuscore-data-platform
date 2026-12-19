"""Candidate v2.0 integration contracts (INT-00..03 prep — NOT wired to live subscriber).

All models strictly enforce ``extra="forbid"`` to reject unexpected or sensitive
fields (e.g., credentials, tokens, EndpointFields) at the integration boundary.
"""

from __future__ import annotations

import math
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ObservationProvenance(StrEnum):
    PHYSICAL = "physical"
    OPTIMISTIC_COMMAND = "optimistic_command"
    SIMULATED = "simulated"
    MANUAL_OVERRIDE = "manual_override"


class OperationalDeviceSnapshot(BaseModel):
    """Minimal read-only projection of Software Backend devices."Devices"."""

    model_config = ConfigDict(extra="forbid")

    device_id: UUID
    name: str = Field(min_length=1, max_length=200)
    protocol_type: str = Field(min_length=1, max_length=64)
    is_enabled: bool
    tenant_id: UUID | None = None
    site_id: UUID | None = None


class OperationalEntitySnapshot(BaseModel):
    """Minimal read-only projection of Software Backend devices."Entities"."""

    model_config = ConfigDict(extra="forbid")

    entity_id: UUID
    device_id: UUID
    name: str = Field(min_length=1, max_length=200)
    protocol_type: str = Field(min_length=1, max_length=64)
    entity_domain: str = Field(min_length=1, max_length=64)
    features: list[str] = Field(default_factory=list)
    properties: dict[str, Any] = Field(default_factory=dict)


class RoomEntityLink(BaseModel):
    """Read-only projection of M:N spaces.room_entities (excluding SortOrder)."""

    model_config = ConfigDict(extra="forbid")

    room_id: UUID
    entity_id: UUID
    association_role: Literal["primary", "served", "located_in"] | None = None


class MetadataSyncBatch(BaseModel):
    """Snapshot batch envelope enforcing completeness and source attribution."""

    model_config = ConfigDict(extra="forbid")

    contract_version: Literal["1.0"] = "1.0"
    source_system: Literal["software_backend"] = "software_backend"
    snapshot_id: UUID
    captured_at: datetime
    is_complete_snapshot: bool
    devices: list[OperationalDeviceSnapshot]
    entities: list[OperationalEntitySnapshot]
    room_entity_links: list[RoomEntityLink] = Field(default_factory=list)

    @field_validator("captured_at")
    @classmethod
    def require_tz_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("captured_at must include a timezone")
        return value


class TelemetryEventV2(BaseModel):
    """Candidate v2.0 Entity-aware telemetry envelope coexisting with legacy v1.0."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["2.0"] = "2.0"
    event_id: UUID
    device_id: UUID
    entity_id: UUID | None = None
    tenant_id: UUID | None = None
    site_id: UUID | None = None
    timestamp: datetime
    sequence_number: int = Field(strict=True, ge=1, le=9_223_372_036_854_775_807)
    # Distinct concepts: DE 5-value hardware class vs Software Backend Entities.Domain.
    device_type: str | None = Field(default=None, min_length=1, max_length=64)
    entity_domain: str | None = Field(default=None, min_length=1, max_length=64)
    provenance: ObservationProvenance
    measurements: dict[str, Any]
    units: dict[str, str] = Field(default_factory=dict)

    @field_validator("timestamp")
    @classmethod
    def validate_timestamp(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("timestamp must include a timezone")
        return value

    @field_validator("measurements")
    @classmethod
    def validate_measurements(cls, value: dict[str, Any]) -> dict[str, Any]:
        if not value:
            raise ValueError("measurements cannot be empty")
        for key, item in value.items():
            if not isinstance(key, str) or not key:
                raise ValueError("measurement keys must be non-empty strings")
            if isinstance(item, float) and not math.isfinite(item):
                raise ValueError(f"Non-finite measurement '{key}'")
            if isinstance(item, str) and "\x00" in item:
                raise ValueError(f"Measurement '{key}' contains NUL")
        return value
