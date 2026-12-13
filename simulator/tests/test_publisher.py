from datetime import UTC, datetime
from threading import Event
from unittest.mock import Mock, patch
from uuid import UUID

import paho.mqtt.client as mqtt
import pytest

from nexuscore_ingestion.config import MQTTSettings
from nexuscore_ingestion.provision import SITE_ID, TENANT_ID
from nexuscore_ingestion.schemas import TelemetryEvent

from simulator.__main__ import parse_args
from simulator.inventory import Device
from simulator.publisher import TIMEOUT, publish, publisher, simulate
from simulator.telemetry import TelemetryGenerator


def device(number):
    return Device(UUID(int=number), TENANT_ID, SITE_ID, "hvac", UUID(int=1), "office")


@pytest.fixture
def client():
    client = Mock(spec=mqtt.Client)
    client.connect.return_value = mqtt.MQTT_ERR_SUCCESS
    client.is_connected.return_value = True

    def start():
        client.on_connect(client, None, None, Mock(is_failure=False), None)
        return mqtt.MQTT_ERR_SUCCESS

    client.loop_start.side_effect = start
    client.publish.return_value.rc = mqtt.MQTT_ERR_SUCCESS
    client.publish.return_value.is_published.return_value = True
    return client


@pytest.fixture
def event():
    return TelemetryGenerator(10).next_event(device(1), datetime.now(UTC))


def test_publish_waits_for_puback_and_closes_session(client, event, monkeypatch):
    monkeypatch.setenv("MQTT_BROKER_HOST", "broker")
    monkeypatch.setenv("MQTT_BROKER_PORT", "1884")
    monkeypatch.setenv("MQTT_TOPIC", "test/topic")
    config = MQTTSettings()
    with patch("simulator.publisher.mqtt.Client", return_value=client) as create:
        with publisher(config) as connected:
            publish(connected, config.topic, event)
    assert create.call_args.kwargs["clean_session"] is True
    assert "client_id" not in create.call_args.kwargs
    client.connect.assert_called_once_with("broker", 1884, config.keepalive)
    client.publish.assert_called_once_with(
        "test/topic", event.model_dump_json(), qos=1, retain=False
    )
    info = client.publish.return_value
    info.wait_for_publish.assert_called_once_with(timeout=TIMEOUT)
    info.is_published.assert_called_once_with()
    client.disconnect.assert_called_once()
    client.loop_stop.assert_called_once()


@pytest.mark.parametrize("failure", ["connect", "refused", "network"])
def test_connection_failure(client, failure):
    if failure == "connect":
        client.connect.return_value = mqtt.MQTT_ERR_NO_CONN
    elif failure == "refused":
        client.is_connected.return_value = False
    else:
        client.connect.side_effect = ConnectionRefusedError()
    with patch("simulator.publisher.mqtt.Client", return_value=client):
        with pytest.raises(ConnectionError):
            with publisher(MQTTSettings()):
                pytest.fail("Publisher started without a connection")
    client.publish.assert_not_called()
    client.loop_stop.assert_called_once()


def test_queue_failure(client, event):
    info = client.publish.return_value
    info.rc = mqtt.MQTT_ERR_QUEUE_SIZE
    with pytest.raises(RuntimeError, match="MQTT publish failed"):
        publish(client, "topic", event)
    info.wait_for_publish.assert_not_called()


@pytest.mark.parametrize("timeout", [True, False])
def test_confirmation_failure_closes_session(client, event, timeout):
    info = client.publish.return_value
    if timeout:
        info.is_published.return_value = False
    else:
        info.wait_for_publish.side_effect = RuntimeError("disconnected")
    with patch("simulator.publisher.mqtt.Client", return_value=client):
        with pytest.raises(TimeoutError if timeout else RuntimeError):
            with publisher(MQTTSettings()) as connected:
                publish(connected, "topic", event)
    client.publish.assert_called_once()
    client.disconnect.assert_called_once()
    client.loop_stop.assert_called_once()


def test_even_spacing_and_no_catch_up_after_slow_puback(client):
    devices = [device(i) for i in range(100)]
    clock = 0.0
    starts = []

    def advance(seconds):
        nonlocal clock
        clock += seconds

    def confirm(timeout):
        starts.append(clock)
        advance(1 if len(starts) == 1 else 0.02)

    stop = Mock(spec=Event)
    stop.wait.side_effect = advance
    client.publish.return_value.wait_for_publish.side_effect = confirm
    with patch("simulator.publisher.monotonic", side_effect=lambda: clock):
        count = simulate(
            client, "topic", devices, TelemetryGenerator(10), stop, cycles=2
        )
    assert count == 200
    assert starts == pytest.approx([0] + [1 + i / 10 for i in range(199)])
    events = [
        TelemetryEvent.model_validate_json(call.args[1])
        for call in client.publish.call_args_list
    ]
    assert [e.device_id for e in events] == [d.device_id for d in devices] * 2
    assert [e.sequence_number for e in events] == [1] * 100 + [2] * 100


def test_shutdown_interrupts_schedule(client):
    stop = Mock(spec=Event)
    stop.wait.side_effect = [False, True]
    with patch("simulator.publisher.mqtt.Client", return_value=client):
        with publisher(MQTTSettings()) as connected:
            generator = TelemetryGenerator(10)
            assert simulate(connected, "topic", [device(1)], generator, stop) == 1
    client.publish.assert_called_once()
    client.disconnect.assert_called_once()
    client.loop_stop.assert_called_once()


def test_options(monkeypatch):
    monkeypatch.setenv("SIMULATOR_MAX_DEVICES", "3")
    monkeypatch.setenv("SIMULATOR_INTERVAL", "1.5")
    monkeypatch.setenv("SIMULATOR_SEED", "42")
    args = parse_args(["--cycles", "2"])
    assert (args.max_devices, args.interval, args.seed, args.cycles) == (3, 1.5, 42, 2)
    assert parse_args(["--max-devices", "1"]).max_devices == 1


@pytest.mark.parametrize(
    "args",
    [
        ["--interval", "0"],
        ["--interval", "nan"],
        ["--max-devices", "-1"],
        ["--cycles", "0"],
    ],
)
def test_reject_invalid_options(args):
    with pytest.raises(SystemExit):
        parse_args(args)
