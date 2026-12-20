import base64
import binascii
import json
from unittest.mock import ANY, DEFAULT, MagicMock, Mock, call, patch
from uuid import UUID

import pytest
from psycopg import OperationalError, errors

from nexuscore_ingestion.repositories import quarantine


@pytest.fixture
def savepoint():
    return MagicMock()


@pytest.fixture
def conn(savepoint):
    with patch.object(quarantine, "pool") as pool:
        connection = pool.connection.return_value.__enter__.return_value
        connection.closed = False
        connection.transaction.side_effect = (
            lambda name=None: savepoint if name else DEFAULT
        )
        yield connection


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


@pytest.mark.parametrize(
    "payload",
    [b"{}", b"null", b"[]", b'"text"', b"123", b"1e999", b"1e-999", br'"\ud83c\udf21"'],
)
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
        b'{"mode":"a\x00b"}',
        b'"\xed\xa0\x80"',
        b"",
        b'{"temperature":NaN}',
        br'{"invalid":["\u0000"]}',
        br'{"\ud800":0}',
        br'{"mode":"\udfff"}',
    ],
)
def test_bytes_unsuitable_for_jsonb_round_trip(conn, payload):
    quarantine.save_quarantine(payload, "Rejected")

    conn.execute.assert_called_once()
    event_id, device_id, encoded, reason = conn.execute.call_args.args[1]
    assert event_id is None and device_id is None
    assert reason == "Rejected"
    wrapper = json.loads(encoded)
    assert wrapper["encoding"] == "base64"
    assert base64.b64decode(wrapper["data"], validate=True) == payload
    assert quarantine.decode_quarantine_payload(wrapper) == payload


@pytest.mark.parametrize(
    "payload",
    [
        b'{"encoding":"base64","data":"not base64!"}',
        b'{"encoding":"base64","data":""}',
        b' { "data": "/w==", "encoding": "base64" }\n',
        br'{"enc\u006fding":"base\u00364","data":"YQ=="}',
    ],
)
def test_literal_wrapper_preserves_original_wire_bytes(conn, payload):
    assert quarantine.save_quarantine(payload, "Rejected") is True
    conn.execute.assert_called_once()
    stored = json.loads(conn.execute.call_args.args[1][2])
    assert stored == {"encoding": "base64", "data": base64.b64encode(payload).decode()}
    assert quarantine.decode_quarantine_payload(stored) == payload


def test_nested_wrapper_is_decoded_exactly_once(conn):
    inner = b'{"encoding":"base64","data":"/w=="}'
    payload = json.dumps(
        {"encoding": "base64", "data": base64.b64encode(inner).decode()}
    ).encode()
    quarantine.save_quarantine(payload, "Rejected")
    stored = json.loads(conn.execute.call_args.args[1][2])
    with patch.object(base64, "b64decode", wraps=base64.b64decode) as decode:
        assert quarantine.decode_quarantine_payload(stored) == payload
    decode.assert_called_once_with(stored["data"], validate=True)


@pytest.mark.parametrize(
    "value",
    [
        {"encoding": "base64", "data": "/w==", "extra": 1},
        {"encoding": "base64", "data": None},
        {"encoding": "base64"},
        {"encoding": "Base64", "data": "/w=="},
        {"nested": {"encoding": "base64", "data": "/w=="}},
        [{"encoding": "base64", "data": "/w=="}],
    ],
)
def test_non_reserved_json_stays_on_normal_path(conn, value):
    original = json.dumps(value)
    quarantine.save_quarantine(original.encode(), "Rejected")
    conn.execute.assert_called_once()
    assert conn.execute.call_args.args[1][2] == original
    assert quarantine.decode_quarantine_payload(value) == value


def diagnostic(code):
    result = Mock()
    result.fetchone.return_value = (code,)
    return result


def test_numeric_fallback_and_its_literal_wrapper_remain_distinct(conn):
    # The two deliveries produced identical JSONB and rejection metadata in Commit 10.
    first = b'{"encoding":0e-999999,"data":"abc"}'
    second = json.dumps(
        {"encoding": "base64", "data": base64.b64encode(first).decode()}
    ).encode()
    conn.execute.side_effect = [
        errors.NumericValueOutOfRange(), diagnostic("22003"), DEFAULT, DEFAULT
    ]
    assert quarantine.save_quarantine(first, "Rejected") is True
    assert quarantine.save_quarantine(second, "Rejected") is True

    _, _, fallback, literal = conn.execute.call_args_list
    stored_first = json.loads(fallback.args[1][2])
    stored_second = json.loads(literal.args[1][2])
    assert stored_first == json.loads(second)
    assert stored_first != stored_second
    assert quarantine.decode_quarantine_payload(stored_first) == first
    assert quarantine.decode_quarantine_payload(stored_second) == second


@pytest.mark.parametrize(
    "number", [b"1e999999", b"1e-999999", b"-2E+131072", b"1e-16384"]
)
def test_jsonb_range_error_rolls_back_before_lossless_retry(conn, savepoint, number):
    event_id = UUID(int=1)
    device_id = UUID(int=2)
    payload = (
        f' {{ "event_id":"{event_id}", "device_id":"{device_id}", "value":'.encode()
        + number
        + b" }\n"
    )
    error = errors.NumericValueOutOfRange()
    conn.execute.side_effect = [error, diagnostic("22003"), conn.execute.return_value]
    order = Mock()
    order.attach_mock(conn.execute, "execute")
    order.attach_mock(savepoint.__exit__, "rollback")
    order.attach_mock(conn.transaction.return_value.__exit__, "commit")

    assert quarantine.save_quarantine(payload, "Rejected") is True

    insert, check, fallback = conn.execute.call_args_list
    assert conn.transaction.call_args_list == [call(), call("quarantine_jsonb")]
    assert "INSERT INTO telemetry_quarantine" in insert.args[0]
    assert insert.args[1] == (event_id, device_id, payload.decode(), "Rejected")
    assert "pg_input_error_info" in check.args[0]
    assert check.args[1] == (payload.decode(),)
    assert fallback.args[0] == insert.args[0]
    assert fallback.args[1] == (event_id, device_id, ANY, "Rejected")
    wrapper = json.loads(fallback.args[1][2])
    assert wrapper["encoding"] == "base64"
    assert base64.b64decode(wrapper["data"], validate=True) == payload
    assert order.mock_calls == [
        call.execute(*insert.args),
        call.rollback(type(error), error, ANY),
        call.execute(*check.args),
        call.execute(*fallback.args),
        call.execute().fetchone(),
        call.commit(None, None, None),
    ]


@pytest.mark.parametrize(
    "error",
    [
        errors.ForeignKeyViolation(),
        errors.LockNotAvailable(),
        errors.InsufficientPrivilege(),
        errors.QueryCanceled(),
        OperationalError("offline"),
    ],
)
def test_unrelated_insert_error_never_retries(conn, error):
    conn.execute.side_effect = error
    with pytest.raises(type(error)) as caught:
        quarantine.save_quarantine(b"{}", "Rejected")
    assert caught.value is error
    conn.execute.assert_called_once()


@pytest.mark.parametrize("code", [None, "22P02"])
def test_insert_error_requires_matching_jsonb_diagnostic(conn, code):
    error = errors.NumericValueOutOfRange("unrelated overflow")
    conn.execute.side_effect = [error, diagnostic(code)]
    with pytest.raises(errors.NumericValueOutOfRange) as caught:
        quarantine.save_quarantine(b"{}", "Rejected")
    assert caught.value is error
    assert conn.execute.call_count == 2


@pytest.mark.parametrize("stage", ["diagnostic", "fallback", "commit"])
def test_jsonb_retry_failure_propagates(conn, stage):
    failure = OperationalError(f"{stage} failed")
    conn.execute.side_effect = [
        errors.NumericValueOutOfRange(),
        failure if stage == "diagnostic" else diagnostic("22003"),
        failure if stage == "fallback" else conn.execute.return_value,
    ]
    if stage == "commit":
        conn.transaction.return_value.__exit__.side_effect = failure
    with pytest.raises(OperationalError) as caught:
        quarantine.save_quarantine(b"1e999999", "Rejected")
    assert caught.value is failure
    assert conn.execute.call_count == (2 if stage == "diagnostic" else 3)


def test_fallback_representation_error_is_not_retried(conn):
    failure = errors.InvalidTextRepresentation()
    conn.execute.side_effect = [
        errors.NumericValueOutOfRange(), diagnostic("22003"), failure
    ]
    with pytest.raises(errors.InvalidTextRepresentation) as caught:
        quarantine.save_quarantine(b"1e999999", "Rejected")
    assert caught.value is failure
    assert conn.execute.call_count == 3


def test_fallback_without_returned_row_is_not_success(conn):
    conn.execute.return_value.fetchone.return_value = None
    conn.execute.side_effect = [errors.NumericValueOutOfRange(), diagnostic("22003"), DEFAULT]
    with pytest.raises(RuntimeError, match="returned no row"):
        quarantine.save_quarantine(b"1e-999999", "Rejected")


def test_closed_connection_cannot_confirm_commit(conn):
    def disconnect(*args):
        conn.closed = True

    conn.transaction.return_value.__exit__.side_effect = disconnect
    with pytest.raises(OperationalError, match="commit could not be confirmed"):
        quarantine.save_quarantine(b"{}", "Rejected")


def test_pool_context_exit_failure_propagates(conn):
    failure = OperationalError("pool exit failed")
    quarantine.pool.connection.return_value.__exit__.side_effect = failure
    with pytest.raises(OperationalError) as caught:
        quarantine.save_quarantine(b"{}", "Rejected")
    assert caught.value is failure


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


@pytest.mark.parametrize(
    "payload",
    [
        b'{"event_id":"550e8400-e29b-41d4-a716-446655440000","device_id":"550e8400-e29b-41d4-a716-446655440001","a":1,"a":2}',
        b'{"device_id":"550e8400-e29b-41d4-a716-446655440001","device_id":"550e8400-e29b-41d4-a716-446655440002"}',
        b'{"measurements":{"temperature":21.0,"temperature":99.0}}',
        b'[{"x":1,"x":2}]',
        br'{"\u0061":1,"a":2}',
        br'{"enc\u006fding":"base64","encoding":"other","data":"YQ=="}',
    ],
)
def test_duplicate_json_keys_wrap_exact_bytes_and_null_metadata(conn, payload):
    assert quarantine.save_quarantine(payload, "Duplicate JSON key") is True

    conn.execute.assert_called_once()
    event_id, device_id, encoded, reason = conn.execute.call_args.args[1]
    assert event_id is None
    assert device_id is None
    assert reason == "Duplicate JSON key"
    wrapper = json.loads(encoded)
    assert wrapper == {
        "encoding": "base64",
        "data": base64.b64encode(payload).decode("ascii"),
    }
    with patch.object(base64, "b64decode", wraps=base64.b64decode) as decode:
        assert quarantine.decode_quarantine_payload(wrapper) == payload
    decode.assert_called_once_with(wrapper["data"], validate=True)


@pytest.mark.parametrize("value", [None, True, False, 0, 123, 3.14, "plain text"])
def test_decode_quarantine_payload_returns_scalars_unchanged(value):
    assert quarantine.decode_quarantine_payload(value) == value


def test_decode_quarantine_payload_raises_on_invalid_legacy_base64():
    legacy_row = {"encoding": "base64", "data": "not base64!"}
    with pytest.raises(binascii.Error):
        quarantine.decode_quarantine_payload(legacy_row)
