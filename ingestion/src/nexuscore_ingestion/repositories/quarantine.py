import base64
import json
from uuid import UUID

from psycopg import OperationalError, errors

from nexuscore_ingestion.database import pool


_INSERT = """
    INSERT INTO telemetry_quarantine (
        event_id, device_id, original_payload, rejection_reason
    )
    VALUES (%s, %s, %s::jsonb, %s)
    RETURNING quarantine_id
"""

_JSONB_INPUT_ERRORS = (
    errors.NumericValueOutOfRange,
    errors.InvalidTextRepresentation,
    errors.UntranslatableCharacter,
    errors.CharacterNotInRepertoire,
    errors.InvalidJsonText,
    errors.ProgramLimitExceeded,
)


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


class DuplicateJsonKeyError(ValueError):
    """Raised when a JSON object contains duplicate keys at any depth."""

    def __init__(self, key: str) -> None:
        self.key = key
        preview = key if len(key) <= 128 else f"{key[:125]}..."
        super().__init__(f"Duplicate JSON key: {preview!r}")


def reject_duplicate_json_keys(
    pairs: list[tuple[str, object]],
) -> dict[str, object]:
    """object_pairs_hook that rejects duplicate keys before normalization."""
    obj: dict[str, object] = {}
    for key, value in pairs:
        if key in obj:
            raise DuplicateJsonKeyError(key)
        obj[key] = value
    return obj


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


def _base64_data(value: object) -> str | None:
    """Recognize only the reserved top-level shape, including an empty data string."""
    if (
        isinstance(value, dict)
        and value.keys() == {"encoding", "data"}
        and value["encoding"] == "base64"
        and isinstance(value["data"], str)
    ):
        return value["data"]
    return None


def decode_quarantine_payload(stored: object) -> object:
    """Unwrap a parsed JSONB value once. Recovered bytes are always terminal."""
    encoded = _base64_data(stored)
    if encoded is None:
        return stored
    return base64.b64decode(encoded, validate=True)


def save_quarantine(
    payload: bytes,
    rejection_reason: str,
    *,
    force_raw: bool = False,
) -> bool:
    """Return True only after the rejected delivery has been committed."""
    raw = bytes(payload)
    data = None
    try:
        original = raw.decode("utf-8")
        data = json.loads(
            original,
            parse_constant=_reject_constant,
            object_pairs_hook=reject_duplicate_json_keys,
        )
        if "\\u" in original:
            _check_jsonb_text(data)
        # Escape literal wrappers using the full original bytes, never their data.
        if force_raw or _base64_data(data) is not None:
            original = None
    except (ValueError, RecursionError):
        original = None

    fields = data if isinstance(data, dict) else {}
    event_id = _optional_uuid(fields.get("event_id"))
    device_id = _optional_uuid(fields.get("device_id"))

    with pool.connection() as conn:
        with conn.transaction():
            if original is not None:
                try:
                    # Nested Psycopg transactions roll back to a savepoint on error.
                    # Send untouched text to retain numeric precision and JSON null.
                    with conn.transaction("quarantine_jsonb"):
                        cursor = conn.execute(
                            _INSERT, (event_id, device_id, original, rejection_reason)
                        )
                except _JSONB_INPUT_ERRORS as exc:
                    # A trigger or another column can raise the same SQLSTATE.
                    # Confirm it against just the payload before retrying.
                    diagnostic = conn.execute(
                        """
                        SELECT sql_error_code
                        FROM pg_catalog.pg_input_error_info(%s, 'pg_catalog.jsonb')
                        """,
                        (original,),
                    ).fetchone()
                    if diagnostic is None or diagnostic[0] != exc.sqlstate:
                        raise
                    original = None

            if original is None:
                wrapper = json.dumps(
                    {"encoding": "base64", "data": base64.b64encode(raw).decode("ascii")}
                )
                cursor = conn.execute(
                    _INSERT, (event_id, device_id, wrapper, rejection_reason)
                )

            if cursor.fetchone() is None:
                raise RuntimeError("Quarantine insert returned no row")

        # Psycopg can skip COMMIT on a connection already marked closed.
        if conn.closed:
            raise OperationalError("Quarantine commit could not be confirmed")

    return True
