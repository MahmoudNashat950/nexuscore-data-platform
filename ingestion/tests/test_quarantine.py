import base64
import json
from unittest.mock import patch
from uuid import UUID

import pytest
from psycopg import OperationalError

from nexuscore_ingestion.repositories import quarantine


@pytest.fixture
def conn():
    with patch.object(quarantine, "pool") as pool:
        yield pool.connection.return_value.__enter__.return_value


def test_store_original_json_and_reason(conn):
    event_id = UUID("550e8400-e29b-41d4-a716-446655440000")
    device_id = UUID("550e8400-e29b-41d4-a716-446655440001")
    payload = (
        f'{{"event_id":"{event_id}","device_id":"{device_id}",'
        '"unexpected":0.1234567890123456789}'
    ).encode()
    reason = "Telemetry validation failed (unexpected field)"

    assert quarantine.save_quarantine(payload, reason) is True

    conn.execute.assert_called_once()
    sql, params = conn.execute.call_args.args
    assert "INSERT INTO telemetry_quarantine" in sql
    assert "RETURNING quarantine_id" in sql
    assert params == (event_id, device_id, payload.decode(), reason)
    conn.transaction.return_value.__exit__.assert_called_once_with(None, None, None)


@pytest.mark.parametrize("payload", [b"{}", b"null", b"[]", b'"text"', b"123"])
def test_json_without_identifiers(conn, payload):
    quarantine.save_quarantine(payload, "Schema mismatch")
    params = conn.execute.call_args.args[1]
    assert params == (None, None, payload.decode(), "Schema mismatch")


@pytest.mark.parametrize("bad_id", ["bad UUID", None, 123, [], {}])
def test_extract_identifiers_independently(conn, bad_id):
    device_id = UUID("550e8400-e29b-41d4-a716-446655440001")
    payload = json.dumps({"device_id": str(device_id), "event_id": bad_id}).encode()

    quarantine.save_quarantine(payload, "Invalid event ID")

    assert conn.execute.call_args.args[1][:2] == (None, device_id)


@pytest.mark.parametrize(
    "payload",
    [
        b'{"broken":',
        b"\xff\x00\x80",
        b"",
        b'{"temperature":NaN}',
        br'{"invalid":["\u0000"]}',
        br'{"\ud800":0}',
    ],
)
def test_bytes_unsuitable_for_jsonb_round_trip(conn, payload):
    quarantine.save_quarantine(payload, "Rejected")

    event_id, device_id, encoded, reason = conn.execute.call_args.args[1]
    assert event_id is None and device_id is None
    assert reason == "Rejected"
    wrapper = json.loads(encoded)
    assert wrapper["encoding"] == "base64"
    assert base64.b64decode(wrapper["data"], validate=True) == payload


@pytest.mark.parametrize("stage", ["insert", "commit"])
def test_database_failure_propagates(conn, stage):
    failure = OperationalError(f"{stage} failed")
    if stage == "insert":
        conn.execute.side_effect = failure
    else:
        conn.transaction.return_value.__exit__.side_effect = failure

    with pytest.raises(OperationalError, match=f"{stage} failed"):
        quarantine.save_quarantine(b"{}", "Missing fields")


def test_no_inserted_row_is_not_success(conn):
    conn.execute.return_value.fetchone.return_value = None
    with pytest.raises(RuntimeError, match="returned no row"):
        quarantine.save_quarantine(b"{}", "Missing fields")
