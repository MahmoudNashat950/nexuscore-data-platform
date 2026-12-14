import json
from unittest.mock import ANY, Mock, call, patch

import pytest
from psycopg import OperationalError

from nexuscore_ingestion.repositories import telemetry as telemetry_repository
from nexuscore_ingestion.schemas import TelemetryEvent


@pytest.fixture
def event():
    return TelemetryEvent(
        event_id="550e8400-e29b-41d4-a716-446655440000",
        device_id="550e8400-e29b-41d4-a716-446655440001",
        tenant_id="TEN-001",
        site_id="SITE-001",
        timestamp="2026-11-02T10:00:00Z",
        sequence_number=7,
        device_type="environmental_sensor",
        measurements={"temperature": 24.5, "humidity": 50},
    )


@pytest.fixture
def conn():
    with patch.object(telemetry_repository, "pool") as pool:
        connection = pool.connection.return_value.__enter__.return_value
        connection.closed = False
        connection.execute.return_value.fetchone.return_value = (1,)
        connection._pool = pool
        yield connection


def test_save_telemetry_persists_dedup_telemetry_and_state_after_contexts(conn, event):
    order = Mock()
    order.attach_mock(conn.execute, "execute")
    order.attach_mock(conn.transaction.return_value.__exit__, "tx_exit")
    order.attach_mock(conn._pool.connection.return_value.__exit__, "pool_exit")

    assert telemetry_repository.save_telemetry(event) is True

    assert conn.execute.call_count == 3
    dedup_sql, dedup_params = conn.execute.call_args_list[0].args
    tel_sql, tel_params = conn.execute.call_args_list[1].args
    state_sql, state_params = conn.execute.call_args_list[2].args

    assert "INSERT INTO event_deduplication" in dedup_sql
    assert "ON CONFLICT (event_id) DO NOTHING" in dedup_sql
    assert dedup_params == (event.event_id, event.device_id, event.timestamp)

    assert "INSERT INTO telemetry" in tel_sql
    assert tel_params == (
        event.event_id,
        event.device_id,
        event.timestamp,
        event.sequence_number,
        event.device_type,
        json.dumps(event.measurements),
    )

    assert "UPDATE device_state" in state_sql
    assert "last_event_timestamp IS NULL" in state_sql
    assert "last_event_timestamp < %s" in state_sql
    assert state_params == (
        event.timestamp,
        json.dumps(event.measurements),
        event.device_id,
        event.timestamp,
    )

    assert order.mock_calls[-2:] == [
        call.tx_exit(None, None, None),
        call.pool_exit(None, None, None),
    ]


def test_save_telemetry_duplicate_commits_and_exits_pool_before_returning_false(
    conn, event
):
    conn.execute.return_value.fetchone.return_value = None
    order = Mock()
    order.attach_mock(conn.execute, "execute")
    order.attach_mock(conn.transaction.return_value.__exit__, "tx_exit")
    order.attach_mock(conn._pool.connection.return_value.__exit__, "pool_exit")

    assert telemetry_repository.save_telemetry(event) is False

    assert conn.execute.call_count == 1
    assert order.mock_calls == [
        call.execute(ANY, (event.event_id, event.device_id, event.timestamp)),
        call.execute().fetchone(),
        call.tx_exit(None, None, None),
        call.pool_exit(None, None, None),
    ]


@pytest.mark.parametrize("duplicate", [False, True])
@pytest.mark.parametrize("stage", ["tx_exit", "pool_exit"])
def test_save_telemetry_context_exit_failure_propagates(conn, event, duplicate, stage):
    if duplicate:
        conn.execute.return_value.fetchone.return_value = None
    failure = OperationalError(f"{stage} failed")
    target = (
        conn.transaction.return_value.__exit__
        if stage == "tx_exit"
        else conn._pool.connection.return_value.__exit__
    )
    target.side_effect = failure

    with pytest.raises(OperationalError) as caught:
        telemetry_repository.save_telemetry(event)

    assert caught.value is failure


@pytest.mark.parametrize("duplicate", [False, True])
def test_save_telemetry_closed_connection_cannot_confirm_outcome(
    conn, event, duplicate
):
    if duplicate:
        conn.execute.return_value.fetchone.return_value = None

    def disconnect(*args):
        conn.closed = True

    conn.transaction.return_value.__exit__.side_effect = disconnect

    with pytest.raises(OperationalError, match="commit could not be confirmed"):
        telemetry_repository.save_telemetry(event)


def test_save_telemetry_execute_failure_propagates_with_rollback(conn, event):
    failure = OperationalError("insert failed")
    conn.execute.side_effect = [conn.execute.return_value, failure]

    with pytest.raises(OperationalError) as caught:
        telemetry_repository.save_telemetry(event)

    assert caught.value is failure
    conn.transaction.return_value.__exit__.assert_called_once_with(
        OperationalError, failure, ANY
    )
