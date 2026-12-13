import logging
from unittest.mock import Mock, call, patch

import paho.mqtt.client as mqtt
import pytest
from paho.mqtt.packettypes import PacketTypes

from nexuscore_ingestion.config import MQTTSettings
from nexuscore_ingestion.mqtt_subscriber import create_client, run_subscriber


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
    return client


def test_subscriber_defaults():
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


def test_subscriber_uses_environment(monkeypatch):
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
