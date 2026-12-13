import base64
import json
from uuid import UUID

from nexuscore_ingestion.database import pool


def _optional_uuid(value: object) -> UUID | None:
    if not isinstance(value, str):
        return None
    try:
        return UUID(value)
    except ValueError:
        return None


def _reject_constant(value: str) -> None:
    # Python's decoder otherwise accepts NaN and Infinity as JSON.
    raise ValueError(f"Invalid JSON constant {value}")


def _check_jsonb_text(value: object) -> None:
    # JSON escapes can decode to NUL or unpaired surrogates, even in keys.
    if isinstance(value, str):
        if "\x00" in value:
            raise ValueError("JSONB cannot store NUL")
        value.encode("utf-8")
    elif isinstance(value, dict):
        for key, item in value.items():
            _check_jsonb_text(key)
            _check_jsonb_text(item)
    elif isinstance(value, list):
        for item in value:
            _check_jsonb_text(item)


def save_quarantine(payload: bytes, rejection_reason: str) -> bool:
    """Return True only after the rejected delivery has been committed."""
    data = None
    try:
        original = payload.decode("utf-8")
        data = json.loads(original, parse_constant=_reject_constant)
        if "\\u" in original:
            _check_jsonb_text(data)
    except (ValueError, RecursionError):
        original = json.dumps(
            {"encoding": "base64", "data": base64.b64encode(payload).decode("ascii")}
        )

    fields = data if isinstance(data, dict) else {}
    event_id = _optional_uuid(fields.get("event_id"))
    device_id = _optional_uuid(fields.get("device_id"))

    # Pass the original JSON text to PostgreSQL to avoid float rounding and
    # preserve top-level JSON null separately from SQL NULL.
    with pool.connection() as conn:
        with conn.transaction():
            cursor = conn.execute(
                """
                INSERT INTO telemetry_quarantine (
                    event_id, device_id, original_payload, rejection_reason
                )
                VALUES (%s, %s, %s::jsonb, %s)
                RETURNING quarantine_id
                """,
                (event_id, device_id, original, rejection_reason),
            )
            if cursor.fetchone() is None:
                raise RuntimeError("Quarantine insert returned no row")

    return True
