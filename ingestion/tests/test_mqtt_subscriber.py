import json
import logging
from threading import Event
from unittest.mock import ANY, DEFAULT, MagicMock, Mock, call, patch

import paho.mqtt.client as mqtt
import pytest
from paho.mqtt.packettypes import PacketTypes
from psycopg import OperationalError, errors

from nexuscore_ingestion import mqtt_subscriber
from nexuscore_ingestion.config import MQTTSettings
from nexuscore_ingestion.mqtt_subscriber import (
    FatalSubscriberError,
    ProcessingOutcome,
    SubscriberSession,
    create_client,
    process_telemetry,
    run_subscriber,
)
from nexuscore_ingestion.repositories import quarantine as quarantine_repository
from nexuscore_ingestion.repositories import telemetry as telemetry_repository
from nexuscore_ingestion.schemas import TelemetryEvent


@pytest.fixture(autouse=True)
def clear_mqtt_environment(monkeypatch):
    for name in (
        "MQTT_BROKER_HOST",
        "MQTT_BROKER_PORT",
        "MQTT_TOPIC",
        "MQTT_CLIENT_ID",
        "MQTT_KEEPALIVE",
        "MQTT_CONNECT_TIMEOUT",
        "MQTT_SUBACK_TIMEOUT",
        "MQTT_RECONNECT_BASE_SECONDS",
        "MQTT_RECONNECT_MAX_SECONDS",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def client():
    session = SubscriberSession(
        topic="nexuscore/telemetry", connected=True, subscription_ready=True
    )
    client = create_client(MQTTSettings(), session=session)
    client.subscribe = Mock(return_value=(mqtt.MQTT_ERR_SUCCESS, 7))
    client.ack = Mock(return_value=mqtt.MQTT_ERR_SUCCESS)
    client.disconnect = Mock(return_value=mqtt.MQTT_ERR_SUCCESS)
    return client


@pytest.fixture
def mock_pool():
    with (
        patch.object(mqtt_subscriber, "pool") as pool,
        patch.object(mqtt_subscriber, "require_initialized"),
    ):
        yield pool


def test_subscriber_defaults(mock_pool):
    stop = Event()
    with patch.object(mqtt, "Client", autospec=True) as constructor:
        instance = constructor.return_value
        instance.connect.return_value = mqtt.MQTT_ERR_SUCCESS

        def one_loop(timeout=1.0):
            stop.set()
            return mqtt.MQTT_ERR_SUCCESS

        instance.loop.side_effect = one_loop
        run_subscriber(stop_event=stop)

    constructor.assert_called_once_with(
        callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
        client_id="nexuscore-ingestion",
        protocol=mqtt.MQTTv311,
        clean_session=False,
        reconnect_on_failure=False,
        manual_ack=True,
        userdata=ANY,
    )
    session = constructor.call_args.kwargs["userdata"]
    assert isinstance(session, SubscriberSession)
    assert session.topic == "nexuscore/telemetry"
    assert instance.connect_timeout == 10.0
    instance.connect.assert_called_once_with("localhost", 1883, 60)
    instance.loop.assert_called_once()
    instance.disconnect.assert_called_once_with()
    mock_pool.__enter__.assert_called_once_with()
    mock_pool.__exit__.assert_called_once_with(None, None, None)


def test_uninitialized_database_prevents_mqtt_connection(mock_pool):
    mqtt_subscriber.require_initialized.side_effect = RuntimeError("missing schema")
    with patch.object(mqtt, "Client", autospec=True) as constructor:
        with pytest.raises(FatalSubscriberError, match="missing schema"):
            run_subscriber(stop_event=Event())

    mqtt_subscriber.require_initialized.assert_called_once_with(
        mock_pool.connection.return_value.__enter__.return_value
    )
    constructor.return_value.connect.assert_not_called()
    constructor.return_value.loop.assert_not_called()
    mock_pool.__exit__.assert_called_once()


def test_subscriber_uses_environment(monkeypatch, mock_pool):
    monkeypatch.setenv("MQTT_BROKER_HOST", "broker")
    monkeypatch.setenv("MQTT_BROKER_PORT", "1884")
    monkeypatch.setenv("MQTT_TOPIC", "test/telemetry")
    monkeypatch.setenv("MQTT_CLIENT_ID", "test-ingestion")
    monkeypatch.setenv("MQTT_KEEPALIVE", "30")

    stop = Event()
    with patch.object(mqtt, "Client", autospec=True) as constructor:
        instance = constructor.return_value
        instance.connect.return_value = mqtt.MQTT_ERR_SUCCESS
        instance.loop.side_effect = lambda timeout=1.0: (
            stop.set() or mqtt.MQTT_ERR_SUCCESS
        )
        run_subscriber(stop_event=stop)

    assert constructor.call_args.kwargs["client_id"] == "test-ingestion"
    assert constructor.call_args.kwargs["userdata"].topic == "test/telemetry"
    instance.connect.assert_called_once_with("broker", 1884, 30)


def test_loop_failure_disconnects_and_closes_pool(mock_pool):
    with patch.object(mqtt, "Client", autospec=True) as constructor:
        instance = constructor.return_value
        instance.connect.return_value = mqtt.MQTT_ERR_SUCCESS
        instance.loop.side_effect = RuntimeError("loop failed")
        with pytest.raises(RuntimeError, match="loop failed"):
            run_subscriber(stop_event=Event())

    instance.disconnect.assert_called_once_with()
    mock_pool.__exit__.assert_called_once()


@pytest.mark.parametrize("session_present", [False, True])
def test_subscribes_after_successful_connection(client, session_present, caplog):
    flags = mqtt.ConnectFlags(session_present=session_present)
    success = mqtt.ReasonCode(PacketTypes.CONNACK)
    client.subscribe.assert_not_called()

    with caplog.at_level(logging.INFO):
        client.on_connect(client, client.user_data_get(), flags, success, None)

    client.subscribe.assert_called_once_with("nexuscore/telemetry", qos=1)
    assert "Connected to MQTT broker" in caplog.text
    assert "Subscribed to" not in caplog.text


def test_refused_connection_skips_subscription(client, caplog):
    refused = mqtt.ReasonCode(PacketTypes.CONNACK, "Not authorized")
    flags = mqtt.ConnectFlags(session_present=False)
    client.on_connect(client, client.user_data_get(), flags, refused, None)

    client.subscribe.assert_not_called()
    assert "MQTT connection refused (Not authorized)" in caplog.text


def test_subscription_request_failure(client, caplog):
    client.subscribe.return_value = (mqtt.MQTT_ERR_NO_CONN, None)
    success = mqtt.ReasonCode(PacketTypes.CONNACK)
    flags = mqtt.ConnectFlags(session_present=False)
    client.on_connect(client, client.user_data_get(), flags, success, None)

    assert "Failed to request subscription to nexuscore/telemetry" in caplog.text


def test_subscription_confirmed_at_qos_one(client, caplog):
    granted = mqtt.ReasonCode(PacketTypes.SUBACK, "Granted QoS 1")
    with caplog.at_level(logging.INFO):
        client.on_subscribe(client, client.user_data_get(), 7, [granted], None)

    assert "Subscribed to nexuscore/telemetry at QoS 1" in caplog.text


@pytest.mark.parametrize("result", ["Unspecified error", "Granted QoS 0"])
def test_rejected_or_downgraded_subscription(client, caplog, result):
    reason = mqtt.ReasonCode(PacketTypes.SUBACK, result)
    with caplog.at_level(logging.INFO):
        client.on_subscribe(client, client.user_data_get(), 7, [reason], None)

    assert "Broker did not grant QoS 1 for nexuscore/telemetry" in caplog.text
    assert "Subscribed to" not in caplog.text


@pytest.fixture
def telemetry():
    return {
        "event_id": "550e8400-e29b-41d4-a716-446655440000",
        "device_id": "550e8400-e29b-41d4-a716-446655440001",
        "tenant_id": "550e8400-e29b-41d4-a716-446655440010",
        "site_id": "550e8400-e29b-41d4-a716-446655440020",
        "timestamp": "2026-11-02T10:00:00Z",
        "sequence_number": 1,
        "device_type": "environmental_sensor",
        "measurements": {"temperature": 25.5},
    }


@pytest.fixture
def save():
    with patch.object(mqtt_subscriber, "save_telemetry", autospec=True) as save:
        yield save


@pytest.fixture
def quarantine():
    with patch.object(mqtt_subscriber, "save_quarantine", autospec=True) as store:
        store.return_value = True
        yield store


@pytest.mark.parametrize(
    "stored, expected, log_message",
    [
        (True, ProcessingOutcome.PERSISTED, "Persisted telemetry event"),
        (False, ProcessingOutcome.DUPLICATE, "Duplicate telemetry event"),
    ],
)
def test_valid_telemetry(telemetry, save, caplog, stored, expected, log_message):
    save.return_value = stored
    with caplog.at_level(logging.INFO):
        outcome = process_telemetry(json.dumps(telemetry).encode())

    assert outcome is expected
    save.assert_called_once_with(TelemetryEvent.model_validate(telemetry))
    assert f"{log_message} {telemetry['event_id']}" in caplog.text


@pytest.mark.parametrize(
    "payload, reason",
    [
        (b'{"event_id":', "JSON"),
        (b'{"event_id":"\xff"}', "UTF-8"),
        (b"{}", "validation failed"),
        (b"[]", "validation failed"),
    ],
)
def test_invalid_payload(payload, reason, save, quarantine, caplog):
    assert process_telemetry(payload) is ProcessingOutcome.QUARANTINED
    save.assert_not_called()
    quarantine.assert_called_once_with(payload, ANY)
    assert reason in quarantine.call_args.args[1]
    assert reason in caplog.text


@pytest.mark.parametrize(
    "changes",
    [
        {"device_type": "unsupported"},
        {"sequence_number": 2**63},
        {"sequence_number": True},
        {"sequence_number": "1"},
        {"measurements": {"voltage": 220}},
        {"measurements": {"temperature": "hot"}},
        {"measurements": {"temperature": True}},
    ],
)
def test_schema_rejection(telemetry, changes, save, quarantine):
    payload = json.dumps(telemetry | changes).encode()
    assert process_telemetry(payload) is ProcessingOutcome.QUARANTINED
    save.assert_not_called()
    quarantine.assert_called_once_with(payload, ANY)
    assert next(iter(changes)) in quarantine.call_args.args[1]


@pytest.mark.parametrize("mode", ["co\x00ol", "\ud800"])
def test_invalid_hvac_string_reaches_quarantine(telemetry, mode, save, quarantine):
    telemetry.update(device_type="hvac", measurements={"mode": mode})
    payload = json.dumps(telemetry).encode()
    assert process_telemetry(payload) is ProcessingOutcome.QUARANTINED
    save.assert_not_called()
    quarantine.assert_called_once_with(payload, ANY)
    assert "measurements" in quarantine.call_args.args[1]


@pytest.mark.parametrize(
    "number",
    [b"NaN", b"Infinity", b"-Infinity", b"1e999", b"-1e999", b"1e-999", b"-0.1E-999"],
)
def test_invalid_numeric_measurement(telemetry, number, save, quarantine):
    payload = json.dumps(telemetry).encode().replace(b"25.5", number)
    assert process_telemetry(payload) is ProcessingOutcome.QUARANTINED
    quarantine.assert_called_once_with(payload, ANY)
    save.assert_not_called()


@pytest.mark.parametrize(
    "number, expected",
    [(b"0.0", 0.0), (b"-0.00E-999", -0.0), (b"5e-324", 5e-324), (b"1e308", 1e308)],
)
def test_finite_float_measurement(telemetry, number, expected, save, quarantine):
    payload = json.dumps(telemetry).encode().replace(b"25.5", number)
    save.return_value = True
    assert process_telemetry(payload) is ProcessingOutcome.PERSISTED
    temperature = save.call_args.args[0].measurements["temperature"]
    assert isinstance(temperature, float)
    assert temperature == expected
    quarantine.assert_not_called()


@pytest.mark.parametrize(
    "error", [OperationalError("unavailable"), RuntimeError("failed")]
)
def test_repository_exception(telemetry, save, error, caplog):
    save.side_effect = error
    outcome = process_telemetry(json.dumps(telemetry).encode())

    assert outcome is ProcessingOutcome.PERSISTENCE_ERROR
    save.assert_called_once_with(TelemetryEvent.model_validate(telemetry))
    assert "Failed to persist" in caplog.text


def test_unexpected_repository_result(telemetry, save):
    save.return_value = None
    outcome = process_telemetry(json.dumps(telemetry).encode())

    assert outcome is ProcessingOutcome.PERSISTENCE_ERROR
    save.assert_called_once()


@pytest.mark.parametrize("error", [RuntimeError, ValueError])
def test_unexpected_processing_exception(telemetry, save, quarantine, caplog, error):
    with patch.object(TelemetryEvent, "model_validate", side_effect=error):
        outcome = process_telemetry(json.dumps(telemetry).encode())

    assert outcome is ProcessingOutcome.PROCESSING_ERROR
    save.assert_not_called()
    quarantine.assert_not_called()
    assert "Unexpected error processing" in caplog.text


@pytest.fixture
def message(telemetry):
    message = mqtt.MQTTMessage(mid=42, topic=b"nexuscore/telemetry")
    message.qos = 1
    message.payload = json.dumps(telemetry).encode()
    return message


@pytest.mark.parametrize(
    "outcome",
    [
        ProcessingOutcome.PERSISTED,
        ProcessingOutcome.DUPLICATE,
        ProcessingOutcome.QUARANTINED,
    ],
)
@pytest.mark.parametrize("mid, qos", [(42, 1), (1234, 2)])
def test_ack_after_processing(client, message, outcome, mid, qos, caplog):
    message.mid = mid
    message.qos = qos
    order = Mock()
    order.process.return_value = outcome
    order.attach_mock(client.ack, "ack")
    with (
        patch.object(mqtt_subscriber, "process_telemetry", order.process),
        caplog.at_level(logging.INFO),
    ):
        client.on_message(client, client.user_data_get(), message)

    assert order.mock_calls == [call.process(message.payload), call.ack(mid, qos)]
    assert "Paho accepted MQTT acknowledgment" in caplog.text
    assert f"mid={mid}, qos={qos}, outcome={outcome.value}" in caplog.text


@pytest.mark.parametrize(
    "outcome",
    [
        ProcessingOutcome.INVALID_PAYLOAD,
        ProcessingOutcome.PERSISTENCE_ERROR,
        ProcessingOutcome.PROCESSING_ERROR,
    ],
)
def test_unsuccessful_outcomes_are_not_acknowledged(client, message, outcome):
    with patch.object(mqtt_subscriber, "process_telemetry", return_value=outcome):
        client.on_message(client, client.user_data_get(), message)

    client.ack.assert_not_called()


def test_qos_zero_is_processed_without_ack(client, message, save):
    message.qos = 0
    save.return_value = True

    client.on_message(client, client.user_data_get(), message)

    save.assert_called_once()
    client.ack.assert_not_called()


def test_processing_exception_skips_ack(client, message, caplog):
    with patch.object(mqtt_subscriber, "process_telemetry", side_effect=RuntimeError):
        client.on_message(client, client.user_data_get(), message)

    client.ack.assert_not_called()
    assert "Unexpected MQTT processing failure (mid=42)" in caplog.text


def test_callback_latches_and_blocks_further_deliveries_after_database_failure(
    client, message, telemetry, save
):
    save.side_effect = [OperationalError("unavailable"), True]

    client.on_message(client, client.user_data_get(), message)
    client.ack.assert_not_called()
    assert client.user_data_get().failed is True
    client.disconnect.assert_called_once_with()

    # Subsequent deliveries on the same failed session must be ignored without ACK.
    client.on_message(client, client.user_data_get(), message)

    event = TelemetryEvent.model_validate(telemetry)
    assert save.call_args_list == [call(event)]
    client.ack.assert_not_called()


@pytest.fixture
def transaction():
    from uuid import UUID

    def cur(row):
        m = Mock()
        m.fetchone.return_value = row
        return m

    with patch.object(telemetry_repository, "pool") as pool:
        conn = pool.connection.return_value.__enter__.return_value
        conn.closed = False
        reg_row = (
            UUID("550e8400-e29b-41d4-a716-446655440010"),
            UUID("550e8400-e29b-41d4-a716-446655440020"),
            "environmental_sensor",
            "active",
        )
        conn.execute.side_effect = [
            cur(reg_row),
            cur((UUID("550e8400-e29b-41d4-a716-446655440000"),)),
            cur(None),
            cur(None),
        ]
        conn._reg_row = reg_row
        conn._cur = cur
        conn._pool = pool
        yield conn.transaction.return_value


@pytest.mark.parametrize("duplicate", [False, True])
def test_ack_waits_for_transaction_and_pool_exit(client, message, transaction, duplicate):
    from uuid import UUID

    conn = telemetry_repository.pool.connection.return_value.__enter__.return_value
    if duplicate:
        conn.execute.side_effect = [
            conn._cur(conn._reg_row),
            conn._cur(None),
            conn._cur((UUID("550e8400-e29b-41d4-a716-446655440001"),)),
        ]
    order = Mock()
    order.attach_mock(transaction.__exit__, "commit")
    order.attach_mock(telemetry_repository.pool.connection.return_value.__exit__, "pool_exit")
    order.attach_mock(client.ack, "ack")

    client.on_message(client, client.user_data_get(), message)

    assert order.mock_calls == [
        call.commit(None, None, None),
        call.pool_exit(None, None, None),
        call.ack(42, 1),
    ]


@pytest.mark.parametrize("duplicate", [False, True])
@pytest.mark.parametrize("failure", ["commit", "pool_exit", "closed"])
def test_uncertain_telemetry_outcome_skips_ack(
    client, message, transaction, duplicate, failure
):
    from uuid import UUID

    conn = telemetry_repository.pool.connection.return_value.__enter__.return_value
    if duplicate:
        conn.execute.side_effect = [
            conn._cur(conn._reg_row),
            conn._cur(None),
            conn._cur((UUID("550e8400-e29b-41d4-a716-446655440001"),)),
        ]
    if failure == "commit":
        transaction.__exit__.side_effect = OperationalError("commit failed")
    elif failure == "pool_exit":
        telemetry_repository.pool.connection.return_value.__exit__.side_effect = (
            OperationalError("pool exit failed")
        )
    else:
        transaction.__exit__.side_effect = lambda *args: setattr(conn, "closed", True)

    client.on_message(client, client.user_data_get(), message)

    client.ack.assert_not_called()


@pytest.fixture
def quarantine_conn():
    with patch.object(quarantine_repository, "pool") as pool:
        conn = pool.connection.return_value.__enter__.return_value
        conn.closed = False
        conn.transaction.side_effect = lambda name=None: MagicMock() if name else DEFAULT
        yield conn


@pytest.mark.parametrize("payload", [b'{"broken":', b"\x80\xff", b"{}"])
def test_invalid_delivery_commits_before_ack(
    client, message, payload, quarantine_conn, save
):
    message.payload = payload
    order = Mock()
    order.attach_mock(quarantine_conn.execute, "insert")
    order.attach_mock(quarantine_conn.transaction.return_value.__exit__, "commit")
    order.attach_mock(client.ack, "ack")

    client.on_message(client, client.user_data_get(), message)

    save.assert_not_called()
    assert order.mock_calls == [
        call.insert(ANY, ANY),
        call.insert().fetchone(),
        call.commit(None, None, None),
        call.ack(42, 1),
    ]


@pytest.mark.parametrize("commit_fails", [False, True])
def test_literal_wrapper_ack_waits_for_commit(
    client, message, quarantine_conn, save, commit_fails
):
    message.payload = b'{"encoding":"base64","data":"/w=="}'
    commit = quarantine_conn.transaction.return_value.__exit__
    if commit_fails:
        commit.side_effect = OperationalError("commit failed")
    order = Mock()
    order.attach_mock(commit, "commit")
    order.attach_mock(client.ack, "ack")

    client.on_message(client, client.user_data_get(), message)

    save.assert_not_called()
    quarantine_conn.execute.assert_called_once()
    stored = json.loads(quarantine_conn.execute.call_args.args[1][2])
    assert quarantine_repository.decode_quarantine_payload(stored) == message.payload
    if commit_fails:
        assert order.mock_calls == [call.commit(None, None, None)]
    else:
        assert order.mock_calls == [call.commit(None, None, None), call.ack(42, 1)]


@pytest.mark.parametrize("failure", [None, "fallback", "commit"])
def test_jsonb_fallback_ack_requires_outer_commit(
    client, message, quarantine_conn, save, failure
):
    message.payload = b'{"temperature":1e-999999}'
    diagnostic = Mock()
    diagnostic.fetchone.return_value = ("22003",)
    quarantine_conn.execute.side_effect = [
        errors.NumericValueOutOfRange(),
        diagnostic,
        OperationalError("offline") if failure == "fallback" else DEFAULT,
    ]
    commit = quarantine_conn.transaction.return_value.__exit__
    if failure == "commit":
        commit.side_effect = OperationalError("commit failed")
    order = Mock()
    order.attach_mock(commit, "commit")
    order.attach_mock(client.ack, "ack")

    client.on_message(client, client.user_data_get(), message)

    save.assert_not_called()
    assert quarantine_conn.execute.call_count == 3
    if failure:
        client.ack.assert_not_called()
    else:
        assert order.mock_calls == [call.commit(None, None, None), call.ack(42, 1)]


@pytest.mark.parametrize("stage", ["insert", "commit"])
def test_quarantine_failure_latches_session_and_skips_ack(
    client, message, quarantine_conn, stage, caplog
):
    message.payload = b"{}"
    operation = (
        quarantine_conn.execute
        if stage == "insert"
        else quarantine_conn.transaction.return_value.__exit__
    )
    operation.side_effect = OperationalError(f"{stage} failed")
    client.on_message(client, client.user_data_get(), message)

    client.ack.assert_not_called()
    assert "Failed to quarantine" in caplog.text
    assert client.user_data_get().failed is True
    client.disconnect.assert_called_once_with()

    operation.side_effect = None
    client.on_message(client, client.user_data_get(), message)
    client.ack.assert_not_called()


def test_unconfirmed_quarantine_skips_ack(client, message, quarantine):
    quarantine.return_value = False
    message.payload = b"{}"
    client.on_message(client, client.user_data_get(), message)
    quarantine.assert_called_once_with(message.payload, ANY)
    client.ack.assert_not_called()


def test_failed_quarantine_leaves_payload_invalid(quarantine):
    quarantine.side_effect = OperationalError("unavailable")
    assert process_telemetry(b"{}") is ProcessingOutcome.INVALID_PAYLOAD


def test_ack_exception_after_quarantine_latches_session(
    client, message, quarantine
):
    message.payload = b"{}"
    client.ack.side_effect = [RuntimeError("ack failed"), mqtt.MQTT_ERR_SUCCESS]
    client.on_message(client, client.user_data_get(), message)
    client.ack.assert_called_once_with(42, 1)
    assert client.user_data_get().failed is True
    client.disconnect.assert_called_once_with()

    message.mid = 43
    client.on_message(client, client.user_data_get(), message)
    assert quarantine.call_count == 1
    assert client.ack.call_args_list == [call(42, 1)]


def test_qos_zero_quarantines_without_ack(client, message, quarantine):
    message.qos = 0
    message.payload = b"invalid"
    client.on_message(client, client.user_data_get(), message)
    quarantine.assert_called_once_with(message.payload, ANY)
    client.ack.assert_not_called()


@pytest.mark.parametrize(
    "failure, expected_log",
    [
        (mqtt.MQTT_ERR_NO_CONN, mqtt.error_string(mqtt.MQTT_ERR_NO_CONN)),
        (RuntimeError("ack error"), "acknowledgment raised an exception"),
    ],
)
def test_ack_failure_latches_session_and_blocks_next_delivery(
    client, message, save, failure, expected_log, caplog
):
    save.side_effect = [True, False]
    client.ack.side_effect = [failure, mqtt.MQTT_ERR_SUCCESS]

    with caplog.at_level(logging.INFO):
        client.on_message(client, client.user_data_get(), message)
        client.ack.assert_called_once_with(42, 1)
        assert expected_log in caplog.text
        assert "mid=42, qos=1, outcome=persisted" in caplog.text
        assert "Paho accepted MQTT acknowledgment" not in caplog.text
        assert client.user_data_get().failed is True
        client.disconnect.assert_called_once_with()

        message.mid = 43
        client.on_message(client, client.user_data_get(), message)

    assert save.call_count == 1
    assert client.ack.call_args_list == [call(42, 1)]


@pytest.mark.parametrize(
    "payload",
    [
        b'{"event_id":"550e8400-e29b-41d4-a716-446655440000","device_id":"550e8400-e29b-41d4-a716-446655440001","tenant_id":"T","site_id":"S","timestamp":"2026-11-02T10:00:00Z","sequence_number":1,"device_type":"environmental_sensor","measurements":{"temperature":21.0,"temperature":99.0}}',
        b'{"device_id":"550e8400-e29b-41d4-a716-446655440001","device_id":"550e8400-e29b-41d4-a716-446655440002"}',
        br'{"\u0061":1,"a":2}',
    ],
)
@pytest.mark.parametrize("commit_fails", [False, True])
def test_duplicate_json_key_quarantines_before_ack(
    client, message, quarantine_conn, save, payload, commit_fails
):
    message.payload = payload
    commit = quarantine_conn.transaction.return_value.__exit__
    if commit_fails:
        commit.side_effect = OperationalError("commit failed")
    order = Mock()
    order.attach_mock(commit, "commit")
    order.attach_mock(client.ack, "ack")

    client.on_message(client, client.user_data_get(), message)

    save.assert_not_called()
    quarantine_conn.execute.assert_called_once()
    event_id, device_id, encoded, reason = quarantine_conn.execute.call_args.args[1]
    assert event_id is None
    assert device_id is None
    assert "Duplicate JSON key" in reason
    assert "Invalid numeric" not in reason
    assert quarantine_repository.decode_quarantine_payload(json.loads(encoded)) == payload
    if commit_fails:
        assert order.mock_calls == [call.commit(None, None, None)]
        assert client.user_data_get().failed is True
    else:
        assert order.mock_calls == [call.commit(None, None, None), call.ack(42, 1)]


@pytest.mark.parametrize("quarantine_fails", [False, True])
def test_device_registry_rejection_quarantines_before_ack(
    client, message, quarantine_conn, save, quarantine_fails
):
    save.side_effect = telemetry_repository.DeviceRegistryError("Unknown device_id")
    commit = quarantine_conn.transaction.return_value.__exit__
    if quarantine_fails:
        commit.side_effect = OperationalError("quarantine commit failed")
    order = Mock()
    order.attach_mock(commit, "commit")
    order.attach_mock(client.ack, "ack")

    client.on_message(client, client.user_data_get(), message)

    quarantine_conn.execute.assert_called_once()
    stored_payload = json.loads(quarantine_conn.execute.call_args.args[1][2])
    assert stored_payload == json.loads(message.payload)
    assert "Unknown device_id" in quarantine_conn.execute.call_args.args[1][3]
    if quarantine_fails:
        assert order.mock_calls == [call.commit(None, None, None)]
        assert client.user_data_get().failed is True
        client.disconnect.assert_called_once_with()
    else:
        assert order.mock_calls == [call.commit(None, None, None), call.ack(42, 1)]
        assert client.user_data_get().failed is False


@pytest.mark.parametrize(
    "obsolete_topic",
    [
        b"legacy/telemetry",
        b"nexuscore/telemetry/extra",
        b"",
        b"a" * 200,
    ],
)
@pytest.mark.parametrize("commit_fails", [False, True])
def test_unexpected_topic_quarantines_exact_bytes_without_valid_path_or_unsubscribe(
    client, message, quarantine_conn, save, obsolete_topic, commit_fails
):
    message.topic = obsolete_topic
    client.unsubscribe = Mock()
    commit = quarantine_conn.transaction.return_value.__exit__
    if commit_fails:
        commit.side_effect = OperationalError("quarantine commit failed")
    order = Mock()
    order.attach_mock(commit, "commit")
    order.attach_mock(client.ack, "ack")

    client.on_message(client, client.user_data_get(), message)

    save.assert_not_called()
    client.unsubscribe.assert_not_called()
    quarantine_conn.execute.assert_called_once()
    _, _, encoded, reason = quarantine_conn.execute.call_args.args[1]
    assert "Unexpected MQTT topic" in reason
    assert len(reason) <= 320
    # Force-raw Base64 wrapper preserves exact original wire bytes.
    wrapper = json.loads(encoded)
    assert wrapper["encoding"] == "base64"
    assert quarantine_repository.decode_quarantine_payload(wrapper) == message.payload
    if commit_fails:
        assert order.mock_calls == [call.commit(None, None, None)]
        assert client.user_data_get().failed is True
        client.disconnect.assert_called_once_with()
    else:
        assert order.mock_calls == [call.commit(None, None, None), call.ack(42, 1)]
        assert client.user_data_get().failed is False


def test_unexpected_topic_qos_zero_logs_policy_violation_and_skips_ack(
    client, message, quarantine_conn, save, caplog
):
    message.topic = b"obsolete/topic"
    message.qos = 0
    with caplog.at_level(logging.WARNING):
        client.on_message(client, client.user_data_get(), message)

    save.assert_not_called()
    quarantine_conn.execute.assert_called_once()
    client.ack.assert_not_called()
    assert "Policy violation: unexpected topic" in caplog.text
    assert "QoS 0" in caplog.text
