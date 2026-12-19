import json
from unittest.mock import ANY, Mock, call, patch
from uuid import UUID

import pytest
from psycopg import OperationalError, errors

from nexuscore_ingestion.repositories import telemetry as telemetry_repository
from nexuscore_ingestion.repositories.telemetry import DeviceRegistryError
from nexuscore_ingestion.schemas import TelemetryEvent


TENANT_UUID = UUID("550e8400-e29b-41d4-a716-446655440010")
SITE_UUID = UUID("550e8400-e29b-41d4-a716-446655440020")
DEVICE_UUID = UUID("550e8400-e29b-41d4-a716-446655440001")
OTHER_DEVICE_UUID = UUID("550e8400-e29b-41d4-a716-446655440099")


def _cursor(row):
    cur = Mock()
    cur.fetchone.return_value = row
    return cur


@pytest.fixture
def event():
    return TelemetryEvent(
        event_id="550e8400-e29b-41d4-a716-446655440000",
        device_id=str(DEVICE_UUID),
        tenant_id=str(TENANT_UUID),
        site_id=str(SITE_UUID),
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
        connection.execute.side_effect = [
            _cursor((TENANT_UUID, SITE_UUID, "environmental_sensor", "active")),
            _cursor((UUID("550e8400-e29b-41d4-a716-446655440000"),)),
            _cursor(None),
            _cursor(None),
        ]
        connection._pool = pool
        yield connection


def test_save_telemetry_locks_registry_and_persists_after_contexts(conn, event):
    order = Mock()
    order.attach_mock(conn.execute, "execute")
    order.attach_mock(conn.transaction.return_value.__exit__, "tx_exit")
    order.attach_mock(conn._pool.connection.return_value.__exit__, "pool_exit")

    assert telemetry_repository.save_telemetry(event) is True

    assert conn.execute.call_count == 4
    reg_sql, reg_params = conn.execute.call_args_list[0].args
    dedup_sql, dedup_params = conn.execute.call_args_list[1].args
    tel_sql, tel_params = conn.execute.call_args_list[2].args
    state_sql, state_params = conn.execute.call_args_list[3].args

    assert "FROM public.devices" in reg_sql and "FOR SHARE" in reg_sql
    assert reg_params == (event.device_id,)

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


def test_save_telemetry_duplicate_same_device_commits_and_exits_pool(conn, event):
    conn.execute.side_effect = [
        _cursor((TENANT_UUID, SITE_UUID, "environmental_sensor", "active")),
        _cursor(None),
        _cursor((DEVICE_UUID,)),
    ]
    order = Mock()
    order.attach_mock(conn.execute, "execute")
    order.attach_mock(conn.transaction.return_value.__exit__, "tx_exit")
    order.attach_mock(conn._pool.connection.return_value.__exit__, "pool_exit")

    assert telemetry_repository.save_telemetry(event) is False

    assert conn.execute.call_count == 3
    assert order.mock_calls[-2:] == [
        call.tx_exit(None, None, None),
        call.pool_exit(None, None, None),
    ]


def test_save_telemetry_duplicate_identity_conflict_raises_domain_error(conn, event):
    conn.execute.side_effect = [
        _cursor((TENANT_UUID, SITE_UUID, "environmental_sensor", "active")),
        _cursor(None),
        _cursor((OTHER_DEVICE_UUID,)),
    ]

    with pytest.raises(DeviceRegistryError, match="conflicts with registered device"):
        telemetry_repository.save_telemetry(event)


def test_save_telemetry_unknown_device_raises_domain_error(conn, event):
    conn.execute.side_effect = [_cursor(None)]
    with pytest.raises(DeviceRegistryError, match="Unknown device_id"):
        telemetry_repository.save_telemetry(event)
    assert conn.execute.call_count == 1


@pytest.mark.parametrize("status", ["disabled", "retired"])
def test_save_telemetry_inactive_device_raises_domain_error(conn, event, status):
    conn.execute.side_effect = [
        _cursor((TENANT_UUID, SITE_UUID, "environmental_sensor", status))
    ]
    with pytest.raises(DeviceRegistryError, match=f"lifecycle_status={status}"):
        telemetry_repository.save_telemetry(event)
    assert conn.execute.call_count == 1


@pytest.mark.parametrize(
    "tenant_id, site_id, expected",
    [
        ("not-a-uuid", str(SITE_UUID), "Invalid tenant_id UUID"),
        (str(TENANT_UUID), "not-a-uuid", "Invalid site_id UUID"),
        ("550e8400-e29b-41d4-a716-446655440098", str(SITE_UUID), "Registered scope mismatch"),
        (str(TENANT_UUID), "550e8400-e29b-41d4-a716-446655440098", "Registered scope mismatch"),
    ],
)
def test_save_telemetry_scope_mismatch_raises_domain_error(
    conn, event, tenant_id, site_id, expected
):
    bad = event.model_copy(update={"tenant_id": tenant_id, "site_id": site_id})
    with pytest.raises(DeviceRegistryError, match=expected):
        telemetry_repository.save_telemetry(bad)


def test_save_telemetry_device_type_mismatch_raises_domain_error(conn, event):
    conn.execute.side_effect = [
        _cursor((TENANT_UUID, SITE_UUID, "hvac", "active"))
    ]
    with pytest.raises(DeviceRegistryError, match="Device type mismatch"):
        telemetry_repository.save_telemetry(event)


@pytest.mark.parametrize(
    "constraint",
    [
        "fk_telemetry_device",
        "3_3_fk_telemetry_device",
        "123_456_fk_telemetry_device",
        "fk_event_deduplication_device",
        "7_12_fk_event_deduplication_device",
    ],
)
def test_is_device_fk_constraint_accepts_exact_and_chunk_prefixed_names(constraint):
    assert telemetry_repository._is_device_fk_constraint(constraint) is True


@pytest.mark.parametrize(
    "constraint",
    [
        None,
        "",
        "fk_other",
        "fk_devices_room_hierarchy",
        "3_3_fk_other",
        "3_3_fk_telemetry_device_extra",
        "prefix_fk_telemetry_device",
        "3_fk_telemetry_device",
        "3_3_3_fk_telemetry_device",
        "3_3_fk_telemetry_device\n",
        "٣_٣_fk_telemetry_device",
    ],
)
def test_is_device_fk_constraint_rejects_unrelated_or_malformed_names(constraint):
    assert telemetry_repository._is_device_fk_constraint(constraint) is False


@pytest.mark.parametrize(
    "constraint",
    [
        "fk_event_deduplication_device",
        "fk_telemetry_device",
        "3_3_fk_telemetry_device",
        "7_12_fk_event_deduplication_device",
    ],
)
def test_confirmed_device_fk_violation_raises_domain_error(conn, event, constraint):
    fk_error = errors.ForeignKeyViolation("missing device")
    with patch.object(type(fk_error), "diag", new=Mock(constraint_name=constraint)):
        conn.execute.side_effect = [
            _cursor((TENANT_UUID, SITE_UUID, "environmental_sensor", "active")),
            fk_error,
            _cursor(None),  # fresh lookup confirms device is absent
        ]
        with pytest.raises(DeviceRegistryError, match="Unknown device_id"):
            telemetry_repository.save_telemetry(event)


@pytest.mark.parametrize(
    "constraint",
    [
        "fk_other",
        "3_3_fk_other",
        "prefix_fk_telemetry_device",
        "3_3_fk_telemetry_device_extra",
        None,
    ],
)
def test_unrelated_or_malformed_fk_propagates_without_recheck(conn, event, constraint):
    fk_error = errors.ForeignKeyViolation("unrelated fk")
    with patch.object(type(fk_error), "diag", new=Mock(constraint_name=constraint)):
        conn.execute.side_effect = [
            _cursor((TENANT_UUID, SITE_UUID, "environmental_sensor", "active")),
            fk_error,
        ]
        with pytest.raises(errors.ForeignKeyViolation):
            telemetry_repository.save_telemetry(event)
    assert conn.execute.call_count == 2


@pytest.mark.parametrize(
    "constraint",
    ["fk_event_deduplication_device", "3_3_fk_telemetry_device"],
)
def test_ambiguous_fk_violation_or_failed_recheck_propagates(conn, event, constraint):
    present_fk = errors.ForeignKeyViolation("race")
    with patch.object(
        type(present_fk),
        "diag",
        new=Mock(constraint_name=constraint),
    ):
        conn.execute.side_effect = [
            _cursor((TENANT_UUID, SITE_UUID, "environmental_sensor", "active")),
            present_fk,
            _cursor((1,)),  # device still present -> do not misclassify
        ]
        with pytest.raises(errors.ForeignKeyViolation):
            telemetry_repository.save_telemetry(event)

    recheck_error = errors.ForeignKeyViolation("missing?")
    with patch.object(
        type(recheck_error),
        "diag",
        new=Mock(constraint_name=constraint),
    ):
        conn.execute.side_effect = [
            _cursor((TENANT_UUID, SITE_UUID, "environmental_sensor", "active")),
            recheck_error,
            OperationalError("recheck failed"),
        ]
        with pytest.raises(OperationalError, match="recheck failed"):
            telemetry_repository.save_telemetry(event)


def test_unconfirmable_duplicate_raises_operational_error(conn, event):
    conn.execute.side_effect = [
        _cursor((TENANT_UUID, SITE_UUID, "environmental_sensor", "active")),
        _cursor(None),
        _cursor(None),
    ]
    with pytest.raises(OperationalError, match="could not be confirmed"):
        telemetry_repository.save_telemetry(event)


@pytest.mark.parametrize("duplicate", [False, True])
@pytest.mark.parametrize("stage", ["tx_exit", "pool_exit"])
def test_save_telemetry_context_exit_failure_propagates(conn, event, duplicate, stage):
    if duplicate:
        conn.execute.side_effect = [
            _cursor((TENANT_UUID, SITE_UUID, "environmental_sensor", "active")),
            _cursor(None),
            _cursor((DEVICE_UUID,)),
        ]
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
        conn.execute.side_effect = [
            _cursor((TENANT_UUID, SITE_UUID, "environmental_sensor", "active")),
            _cursor(None),
            _cursor((DEVICE_UUID,)),
        ]

    def disconnect(*args):
        conn.closed = True

    conn.transaction.return_value.__exit__.side_effect = disconnect

    with pytest.raises(OperationalError, match="commit could not be confirmed"):
        telemetry_repository.save_telemetry(event)


def test_save_telemetry_execute_failure_propagates_with_rollback(conn, event):
    failure = OperationalError("insert failed")
    conn.execute.side_effect = [
        _cursor((TENANT_UUID, SITE_UUID, "environmental_sensor", "active")),
        _cursor((event.event_id,)),
        failure,
    ]

    with pytest.raises(OperationalError) as caught:
        telemetry_repository.save_telemetry(event)

    assert caught.value is failure
    conn.transaction.return_value.__exit__.assert_called_once_with(
        OperationalError, failure, ANY
    )
