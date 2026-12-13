import json
import logging
from unittest.mock import Mock, call, patch

import paho.mqtt.client as mqtt
import pytest
from paho.mqtt.packettypes import PacketTypes
from psycopg import OperationalError

from nexuscore_ingestion import mqtt_subscriber
from nexuscore_ingestion.config import MQTTSettings
from nexuscore_ingestion.mqtt_subscriber import (
    ProcessingOutcome,
    create_client,
    process_telemetry,
    run_subscriber,
)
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
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def client():
    client = create_client(MQTTSettings())
    client.subscribe = Mock(return_value=(mqtt.MQTT_ERR_SUCCESS, 7))
    client.ack = Mock(return_value=mqtt.MQTT_ERR_SUCCESS)
    return client


@pytest.fixture
def mock_pool():
    with patch.object(mqtt_subscriber, "pool") as pool:
        yield pool


def test_subscriber_defaults(mock_pool):
    with patch.object(mqtt, "Client", autospec=True) as constructor:
        run_subscriber()

    constructor.assert_called_once_with(
        callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
        client_id="nexuscore-ingestion",
        protocol=mqtt.MQTTv311,
        clean_session=False,
        manual_ack=True,
        userdata="nexuscore/telemetry",
    )
    assert constructor.return_value.method_calls == [
        call.connect("localhost", 1883, 60),
        call.loop_forever(),
        call.disconnect(),
    ]
    mock_pool.__enter__.assert_called_once_with()
    mock_pool.__exit__.assert_called_once_with(None, None, None)


def test_subscriber_uses_environment(monkeypatch, mock_pool):
    monkeypatch.setenv("MQTT_BROKER_HOST", "broker")
    monkeypatch.setenv("MQTT_BROKER_PORT", "1884")
    monkeypatch.setenv("MQTT_TOPIC", "test/telemetry")
    monkeypatch.setenv("MQTT_CLIENT_ID", "test-ingestion")
    monkeypatch.setenv("MQTT_KEEPALIVE", "30")

    with patch.object(mqtt, "Client", autospec=True) as constructor:
        run_subscriber()

    assert constructor.call_args.kwargs["client_id"] == "test-ingestion"
    assert constructor.call_args.kwargs["userdata"] == "test/telemetry"
    constructor.return_value.connect.assert_called_once_with("broker", 1884, 30)


def test_loop_failure_disconnects_and_closes_pool(mock_pool):
    with patch.object(mqtt, "Client", autospec=True) as constructor:
        constructor.return_value.loop_forever.side_effect = RuntimeError("loop failed")
        with pytest.raises(RuntimeError, match="loop failed"):
            run_subscriber()

    constructor.return_value.disconnect.assert_called_once_with()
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
        "tenant_id": "TEN-001",
        "site_id": "SITE-001",
        "timestamp": "2026-11-02T10:00:00Z",
        "sequence_number": 1,
        "device_type": "environmental_sensor",
        "measurements": {"temperature": 25.5},
    }


@pytest.fixture
def save():
    with patch.object(mqtt_subscriber, "save_telemetry", autospec=True) as save:
        yield save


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
def test_invalid_payload(payload, reason, save, caplog):
    assert process_telemetry(payload) is ProcessingOutcome.INVALID_PAYLOAD
    save.assert_not_called()
    assert reason in caplog.text


@pytest.mark.parametrize(
    "changes",
    [
        {"device_type": "unsupported"},
        {"measurements": {"voltage": 220}},
        {"measurements": {"temperature": "hot"}},
        {"measurements": {"temperature": True}},
    ],
)
def test_schema_rejection(telemetry, changes, save):
    payload = json.dumps(telemetry | changes).encode()
    assert process_telemetry(payload) is ProcessingOutcome.INVALID_PAYLOAD
    save.assert_not_called()


@pytest.mark.parametrize("number", [b"NaN", b"Infinity", b"1e999"])
def test_non_finite_measurement(telemetry, number, save):
    payload = json.dumps(telemetry).encode().replace(b"25.5", number)
    assert process_telemetry(payload) is ProcessingOutcome.INVALID_PAYLOAD
    save.assert_not_called()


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


def test_unexpected_processing_exception(telemetry, save, caplog):
    with patch.object(TelemetryEvent, "model_validate", side_effect=RuntimeError):
        outcome = process_telemetry(json.dumps(telemetry).encode())

    assert outcome is ProcessingOutcome.PROCESSING_ERROR
    save.assert_not_called()
    assert "Unexpected error processing" in caplog.text


@pytest.fixture
def message(telemetry):
    message = mqtt.MQTTMessage(mid=42)
    message.qos = 1
    message.payload = json.dumps(telemetry).encode()
    return message


@pytest.mark.parametrize(
    "outcome", [ProcessingOutcome.PERSISTED, ProcessingOutcome.DUPLICATE]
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


def test_callback_continues_after_database_failure(client, message, telemetry, save):
    save.side_effect = [OperationalError("unavailable"), True]

    client.on_message(client, client.user_data_get(), message)
    client.ack.assert_not_called()
    client.on_message(client, client.user_data_get(), message)

    event = TelemetryEvent.model_validate(telemetry)
    assert save.call_args_list == [call(event), call(event)]
    client.ack.assert_called_once_with(42, 1)


@pytest.fixture
def transaction():
    with patch.object(telemetry_repository, "pool") as pool:
        conn = pool.connection.return_value.__enter__.return_value
        conn.execute.return_value.fetchone.return_value = (1,)
        yield conn.transaction.return_value


def test_ack_waits_for_transaction_exit(client, message, transaction):
    order = Mock()
    order.attach_mock(transaction.__exit__, "commit")
    order.attach_mock(client.ack, "ack")

    client.on_message(client, client.user_data_get(), message)

    assert order.mock_calls == [call.commit(None, None, None), call.ack(42, 1)]


def test_commit_failure_skips_ack(client, message, transaction):
    transaction.__exit__.side_effect = OperationalError("commit failed")

    client.on_message(client, client.user_data_get(), message)

    transaction.__exit__.assert_called_once_with(None, None, None)
    client.ack.assert_not_called()


@pytest.mark.parametrize(
    "failure, expected_log",
    [
        (mqtt.MQTT_ERR_NO_CONN, mqtt.error_string(mqtt.MQTT_ERR_NO_CONN)),
        (RuntimeError("ack error"), "acknowledgment raised an exception"),
    ],
)
def test_ack_failure_allows_next_delivery(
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

        caplog.clear()
        message.mid = 43
        client.on_message(client, client.user_data_get(), message)

    assert client.ack.call_args_list == [call(42, 1), call(43, 1)]
    assert "Paho accepted MQTT acknowledgment" in caplog.text
    assert "mid=43, qos=1, outcome=duplicate" in caplog.text
