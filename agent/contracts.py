"""Typed, versioned Pydantic v2 contracts for the Seven-Domain Business Agent (Increment 3.1).

All request, argument, and response models enforce ``extra="forbid"``. Tenant,
site, and role scope live exclusively on ``TrustedAuthContext`` and are never
accepted from user payloads or tool arguments.
"""

from __future__ import annotations

import math
import re
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


CONTRACT_VERSION = "1.0"
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class Domain(StrEnum):
    OPERATIONS = "operations"
    DEVICES_BUILDING_SYSTEMS = "devices_building_systems"
    ENERGY = "energy"
    CUSTOMERS_SERVICE_QUALITY = "customers_service_quality"
    PROJECTS_COMMISSIONING = "projects_commissioning"
    BUSINESS_PERFORMANCE = "business_performance"
    REPORTS_ANALYTICS = "reports_analytics"


class UserRole(StrEnum):
    OWNER = "owner"
    FACILITY_MGR = "facility_mgr"
    MAINTENANCE = "maintenance"
    COMMISSIONING = "commissioning"
    PM = "pm"
    DATA_ENG = "data_eng"
    EXECUTIVE = "executive"


# Strictly read-only permission grants per role.
# Unattributed quarantine (device_id IS NULL) is restricted exclusively to data_eng.
ROLE_PERMISSIONS: dict[UserRole, frozenset[str]] = {
    UserRole.OWNER: frozenset({"ops:read", "energy:read", "projects:read"}),
    UserRole.FACILITY_MGR: frozenset({"ops:read", "devices:read", "energy:read", "projects:read"}),
    UserRole.MAINTENANCE: frozenset({"ops:read", "devices:read", "projects:read"}),
    UserRole.COMMISSIONING: frozenset({"ops:read", "devices:read", "projects:read"}),
    UserRole.PM: frozenset({"ops:read", "projects:read", "customers:read"}),
    UserRole.EXECUTIVE: frozenset({"ops:read", "energy:read", "projects:read", "customers:read", "biz:read"}),
    UserRole.DATA_ENG: frozenset(
        {
            "ops:read",
            "devices:read",
            "energy:read",
            "projects:read",
            "reports:export:read",
            "reports:quarantine:read",
        }
    ),
}


class ToolAvailability(StrEnum):
    ACTIVE_DEMO = "active_demo"
    ACTIVE_LIVE = "active_live"
    UNAVAILABLE_MISSING_SOURCE = "unavailable_missing_source"


class AnswerStatus(StrEnum):
    ANSWERED = "answered"
    PARTIAL_ANSWER = "partial_answer"
    ABSTAINED_MISSING_DATA = "abstained_missing_data"
    ABSTAINED_UNAUTHORIZED = "abstained_unauthorized"
    ERROR_DEGRADED = "error_degraded"


class TrustedAuthContext(BaseModel):
    """Immutable server-constructed authorization context (never parsed from LLM/client args).

    Site authorization policy (fail-closed):
    - Non-empty ``allowed_site_ids`` restricts execution strictly to those sites.
    - Empty ``allowed_site_ids`` with ``allow_all_sites=False`` (default) DENIES access.
    - Empty ``allowed_site_ids`` with ``allow_all_sites=True`` explicitly grants
      tenant-wide access across all sites of ``tenant_id``.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    user_id: str = Field(min_length=1, max_length=128)
    role: UserRole
    tenant_id: UUID
    allowed_site_ids: tuple[UUID, ...] = ()
    allow_all_sites: bool = False
    demo_mode: bool = False

    def permissions(self) -> frozenset[str]:
        return ROLE_PERMISSIONS[self.role]

    def has_permissions(self, required: frozenset[str]) -> bool:
        return required.issubset(self.permissions())

    def has_site_scope(self) -> bool:
        return bool(self.allowed_site_ids) or self.allow_all_sites


class AgentAskRequest(BaseModel):
    """POST request schema for asking the Business Agent (extra='forbid'; zero scope fields)."""

    model_config = ConfigDict(extra="forbid")

    question: str | None = Field(default=None, min_length=1, max_length=500)
    question_id: str | None = Field(default=None, min_length=1, max_length=80)
    building_id: UUID | None = None
    device_id: UUID | None = None
    device_code: str | None = Field(default=None, min_length=1, max_length=64)
    hours: int = Field(default=2, ge=1, le=24)
    freshness_threshold_seconds: float = Field(default=30.0, gt=0.0, le=86400.0)

    @field_validator("question")
    @classmethod
    def sanitize_question(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = _CONTROL_CHARS_RE.sub("", value).strip()
        if not cleaned:
            raise ValueError("question cannot be empty after whitespace/control-char stripping")
        return cleaned

    @field_validator("freshness_threshold_seconds")
    @classmethod
    def finite_threshold(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("freshness_threshold_seconds must be finite")
        return value

    @model_validator(mode="after")
    def require_question_or_id(self) -> AgentAskRequest:
        if not self.question and not self.question_id:
            raise ValueError("Either 'question' or 'question_id' must be provided")
        return self


# ---- Typed Read-Only Tool Argument Schemas (Zero tenant/role/site scope fields) ----

class BaseToolArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class BuildingWindowArgs(BaseToolArgs):
    building_id: UUID | None = None
    hours: int = Field(default=2, ge=1, le=24)
    freshness_threshold_seconds: float = Field(default=30.0, gt=0.0, le=86400.0)


class DeviceListArgs(BaseToolArgs):
    building_id: UUID | None = None
    room_id: UUID | None = None
    device_type: Literal[
        "environmental_sensor",
        "energy_meter",
        "occupancy_sensor",
        "smart_lighting",
        "hvac",
    ] | None = None
    freshness: Literal["fresh", "stale", "never_seen", "clock_anomaly"] | None = None
    search: str | None = Field(default=None, max_length=100)
    freshness_threshold_seconds: float = Field(default=30.0, gt=0.0, le=86400.0)


class DeviceDetailArgs(BaseToolArgs):
    device_id: UUID | None = None
    device_code: str | None = Field(default=None, min_length=1, max_length=64)
    hours: int = Field(default=24, ge=1, le=24)
    freshness_threshold_seconds: float = Field(default=30.0, gt=0.0, le=86400.0)

    @model_validator(mode="after")
    def require_device_identifier(self) -> DeviceDetailArgs:
        if self.device_id is None and not self.device_code:
            raise ValueError("Either 'device_id' or 'device_code' must be provided")
        return self


class CommissioningArgs(BaseToolArgs):
    building_id: UUID | None = None
    freshness_threshold_seconds: float = Field(default=30.0, gt=0.0, le=86400.0)


class ExportPrepArgs(BaseToolArgs):
    fmt: Literal["csv", "json"] = "json"
    hours: int = Field(default=24, ge=1, le=2160)  # max 90 days
    limit: int = Field(default=500, ge=1, le=5000)
    building_id: UUID | None = None
    device_type: Literal[
        "environmental_sensor",
        "energy_meter",
        "occupancy_sensor",
        "smart_lighting",
        "hvac",
    ] | None = None


class PipelineHealthArgs(BaseToolArgs):
    hours: int = Field(default=24, ge=1, le=168)
    freshness_threshold_seconds: float = Field(default=30.0, gt=0.0, le=86400.0)


class StubEmptyArgs(BaseToolArgs):
    """Placeholder argument schema for unavailable future domain tools."""


# ---- Grounded Response, Predictive Signal & Decision Intelligence Contracts ----

class ToolEvidenceItem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    label: str
    value: str
    tool_id: str


class ToolSourceRef(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    tool_id: str
    contract_version: str = CONTRACT_VERSION
    data_source: str
    status: Literal["ok", "abstained_missing_data", "abstained_unauthorized", "timeout", "error"]
    row_count: int | None = None


class TimeRangeInfo(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    start: str
    end: str
    window_hours: int


class DataFreshnessInfo(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    reporting_devices: int | None = None
    total_devices: int | None = None
    silent_devices: int | None = None
    freshness_sla_seconds: float


class AbstentionDetail(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    domain: Domain
    tool_id: str | None = None
    reason: str
    category: Literal[
        "missing_data_source",
        "unauthorized",
        "excluded_capability",
        "tool_error",
        "clarification_required",
    ]


class GroundedAgentResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    contract_version: Literal["1.0"] = "1.0"
    request_id: str
    generated_at: str
    execution_mode: Literal["deterministic_tool_core", "llm_orchestrated"] = "deterministic_tool_core"
    llm_used: bool = False
    answer_status: AnswerStatus
    domains_matched: tuple[Domain, ...]
    direct_answer: str
    evidence: tuple[ToolEvidenceItem, ...] = ()
    sources: tuple[ToolSourceRef, ...] = ()
    time_range: TimeRangeInfo | None = None
    data_freshness: DataFreshnessInfo | None = None
    limitations: tuple[str, ...] = ()
    unknowns: tuple[str, ...] = ()
    abstentions: tuple[AbstentionDetail, ...] = ()
    recommended_next_step: str | None = None
    provenance: dict[str, Any]


class PredictiveSignal(BaseModel):
    """Read-only contract for future offline-validated predictive signals (excludes failure prediction)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    model_id: str
    model_version: str
    dataset_checksum_sha256: str
    approval_status: str = "PENDING (DEC-AI-01..08)"
    signal_type: Literal["energy_forecast", "contextual_anomaly"]
    input_window_start: datetime
    input_window_end: datetime
    prediction_horizon_minutes: int = Field(ge=1, le=10080)
    score_or_value: float
    unit: str
    calibration_status: Literal["uncalibrated_score", "calibrated_holdout"] = "uncalibrated_score"
    contributing_signals: tuple[str, ...]
    model_limitations: tuple[str, ...] = Field(min_length=1)


class DecisionAssessment(BaseModel):
    """Human-in-the-loop decision record combining observed facts & optional predictive signals."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    classification: Literal[
        "confirmed_fault",
        "operational_anomaly",
        "data_quality_issue",
        "unknown_condition",
    ]
    severity: Literal["critical", "high", "medium", "info"]
    what_happened: str
    where: str
    why_it_matters: str
    observed_evidence: tuple[str, ...]
    predictive_signals: tuple[PredictiveSignal, ...] = ()
    recommended_human_action: str
    uncertainties_and_unknowns: tuple[str, ...] = Field(min_length=1)
    requires_human_approval: Literal[True] = True
    autonomous_execution: Literal[False] = False
