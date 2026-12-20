import json
import re
from uuid import UUID

from psycopg import OperationalError, errors

from nexuscore_ingestion.database import pool
from nexuscore_ingestion.schemas import TelemetryEvent


_DEVICE_FK_CONSTRAINTS = frozenset(
    {"fk_event_deduplication_device", "fk_telemetry_device"}
)
_TIMESCALE_CHUNK_FK_RE = re.compile(r"\A[0-9]+_[0-9]+_(?P<name>[A-Za-z0-9_]+)\Z")


def _is_device_fk_constraint(constraint_name: str | None) -> bool:
    """Match exact device FK names or TimescaleDB '<chunk>_<id>_<name>' clones."""
    if not isinstance(constraint_name, str) or not constraint_name:
        return False
    if constraint_name in _DEVICE_FK_CONSTRAINTS:
        return True
    match = _TIMESCALE_CHUNK_FK_RE.fullmatch(constraint_name)
    return match is not None and match.group("name") in _DEVICE_FK_CONSTRAINTS


class DeviceRegistryError(ValueError):
    """Domain rejection when a device is unknown, inactive, or scope-mismatched."""


def _parse_scope_uuid(label: str, raw: str) -> UUID:
    try:
        return UUID(raw)
    except (TypeError, ValueError) as exc:
        raise DeviceRegistryError(f"Invalid {label} UUID: {raw!r}") from exc


def _confirm_device_missing(device_id: UUID) -> bool:
    """Confirm absence of device_id in a fresh read-only query; never guess on error."""
    with pool.connection() as conn:
        row = conn.execute(
            "SELECT 1 FROM public.devices WHERE device_id = %s",
            (device_id,),
        ).fetchone()
        return row is None


def save_telemetry(event: TelemetryEvent) -> bool:
    """
    Validate registered device scope transactionally and persist a telemetry event.

    Returns:
        True: Event successfully stored and committed.
        False: Event was already processed for the same device and transaction committed.

    Raises:
        DeviceRegistryError: Confirmed unknown, inactive, scope-mismatched,
            device-type-mismatched, or cross-device duplicate event_id conflict.
    """
    tenant_uuid = _parse_scope_uuid("tenant_id", event.tenant_id)
    site_uuid = _parse_scope_uuid("site_id", event.site_id)
    measurements = json.dumps(event.measurements)

    try:
        with pool.connection() as conn:
            with conn.transaction():
                # 0. Lock and validate authoritative device registry row (prevents TOCTOU).
                device_row = conn.execute(
                    """
                    SELECT tenant_id, site_id, device_type, lifecycle_status
                    FROM public.devices
                    WHERE device_id = %s
                    FOR SHARE
                    """,
                    (event.device_id,),
                ).fetchone()

                if device_row is None:
                    raise DeviceRegistryError(f"Unknown device_id {event.device_id}")

                reg_tenant_id, reg_site_id, reg_device_type, lifecycle_status = (
                    device_row
                )

                if reg_tenant_id != tenant_uuid or reg_site_id != site_uuid:
                    raise DeviceRegistryError(
                        f"Registered scope mismatch for device {event.device_id}"
                    )

                if reg_device_type != event.device_type:
                    raise DeviceRegistryError(
                        f"Device type mismatch for device {event.device_id}: "
                        f"expected {reg_device_type}, got {event.device_type}"
                    )

                if lifecycle_status != "active":
                    raise DeviceRegistryError(
                        f"Device {event.device_id} is not active "
                        f"(lifecycle_status={lifecycle_status})"
                    )

                # 1. Deduplication
                cursor = conn.execute(
                    """
                    INSERT INTO event_deduplication (
                        event_id,
                        device_id,
                        event_timestamp
                    )
                    VALUES (%s, %s, %s)
                    ON CONFLICT (event_id) DO NOTHING
                    RETURNING event_id
                    """,
                    (
                        event.event_id,
                        event.device_id,
                        event.timestamp,
                    ),
                )

                inserted = cursor.fetchone() is not None

                if inserted:
                    # 2. Store telemetry
                    conn.execute(
                        """
                        INSERT INTO telemetry (
                            event_id,
                            device_id,
                            timestamp,
                            sequence_number,
                            device_type,
                            measurements
                        )
                        VALUES (%s, %s, %s, %s, %s, %s)
                        """,
                        (
                            event.event_id,
                            event.device_id,
                            event.timestamp,
                            event.sequence_number,
                            event.device_type,
                            measurements,
                        ),
                    )

                    # 3. Update latest device state
                    conn.execute(
                        """
                        UPDATE device_state
                        SET
                            connectivity_status = 'online',
                            last_seen_at = NOW(),
                            last_event_timestamp = %s,
                            latest_measurements = %s,
                            recovered_at = CASE
                                WHEN connectivity_status = 'offline' THEN NOW()
                                ELSE recovered_at
                            END,
                            offline_since = NULL,
                            updated_at = NOW()
                        WHERE device_id = %s
                          AND (
                              last_event_timestamp IS NULL
                              OR last_event_timestamp < %s
                          )
                        """,
                        (
                            event.timestamp,
                            measurements,
                            event.device_id,
                            event.timestamp,
                        ),
                    )
                else:
                    # Verify duplicate event_id belongs to the same device_id.
                    existing = conn.execute(
                        """
                        SELECT device_id
                        FROM event_deduplication
                        WHERE event_id = %s
                        """,
                        (event.event_id,),
                    ).fetchone()
                    if existing is None:
                        raise OperationalError(
                            f"Duplicate event_id {event.event_id} could not be confirmed"
                        )
                    if existing[0] != event.device_id:
                        raise DeviceRegistryError(
                            f"Duplicate event_id {event.event_id} conflicts with "
                            f"registered device {existing[0]}"
                        )

            # Psycopg can skip COMMIT on a connection already marked closed.
            if conn.closed:
                raise OperationalError("Telemetry commit could not be confirmed")
    except errors.ForeignKeyViolation as exc:
        constraint = getattr(getattr(exc, "diag", None), "constraint_name", None)
        if _is_device_fk_constraint(constraint) and _confirm_device_missing(
            event.device_id
        ):
            raise DeviceRegistryError(f"Unknown device_id {event.device_id}") from exc
        raise

    return inserted
