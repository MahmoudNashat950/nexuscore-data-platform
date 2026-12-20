import json
import logging
from threading import Event
from unittest.mock import Mock, call, patch

import paho.mqtt.client as mqtt
import pytest
from paho.mqtt.packettypes import PacketTypes
from psycopg import OperationalError
from psycopg_pool import PoolTimeout

from nexuscore_ingestion import database, mqtt_subscriber
from nexuscore_ingestion.config import MQTTSettings
from nexuscore_ingestion.mqtt_subscriber import (
    FatalSubscriberError,
    SubscriberSession,
    compute_backoff,
    create_client,
    run_subscriber,
)


@pytest.fixture(autouse=True)
def clear_env(monkeypatch):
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


def make_message(
    mid: int,
    payload: bytes,
    qos: int = 1,
    dup: bool = False,
    topic: bytes = b"nexuscore/telemetry",
):
    msg = mqtt.MQTTMessage(mid=mid, topic=topic)
    msg.qos = qos
    msg.dup = dup
    msg.payload = payload
    return msg


def valid_payload(event_id: str = "550e8400-e29b-41d4-a716-446655440000") -> bytes:
    return json.dumps(
        {
            "event_id": event_id,
            "device_id": "550e8400-e29b-41d4-a716-446655440001",
            "tenant_id": "TEN-001",
            "site_id": "SITE-001",
            "timestamp": "2026-11-02T10:00:00Z",
            "sequence_number": 1,
            "device_type": "environmental_sensor",
            "measurements": {"temperature": 23.0},
        }
    ).encode()


def test_config_validation_and_default_timeout_clamping(monkeypatch):
    monkeypatch.setenv("MQTT_KEEPALIVE", "5")
    cfg = MQTTSettings()
    assert cfg.connect_timeout == 5.0
    assert cfg.suback_timeout == 5.0

    monkeypatch.setenv("MQTT_CONNECT_TIMEOUT", "6")
    with pytest.raises(ValueError, match="MQTT_CONNECT_TIMEOUT"):
        MQTTSettings()

    monkeypatch.delenv("MQTT_CONNECT_TIMEOUT")
    monkeypatch.setenv("MQTT_CLIENT_ID", "   ")
    with pytest.raises(ValueError, match="MQTT_CLIENT_ID"):
        MQTTSettings()


def test_configure_database_connection_applies_bounded_timeouts():
    conn = Mock()
    conn.autocommit = False
    database._configure_connection(conn)
    sql, params = conn.execute.call_args.args
    assert "lock_timeout" in sql and "statement_timeout" in sql
    assert params == ("2000ms", "5000ms")
    conn.commit.assert_called_once_with()

    autocommit_conn = Mock()
    autocommit_conn.autocommit = True
    database._configure_connection(autocommit_conn)
    autocommit_conn.commit.assert_not_called()


def test_compute_backoff_exponential_jitter_and_cap():
    assert compute_backoff(1, base=1.0, cap=60.0, rand=lambda: 0.0) == 0.5
    assert compute_backoff(1, base=1.0, cap=60.0, rand=lambda: 1.0) == 1.0
    assert compute_backoff(2, base=1.0, cap=60.0, rand=lambda: 1.0) == 2.0
    assert compute_backoff(3, base=1.0, cap=60.0, rand=lambda: 0.5) == 3.0
    assert compute_backoff(10, base=1.0, cap=60.0, rand=lambda: 1.0) == 60.0
    assert compute_backoff(10, base=1.0, cap=60.0, rand=lambda: 0.0) == 30.0
    # Prolonged outage must never raise OverflowError.
    assert compute_backoff(1025, base=1.0, cap=60.0, rand=lambda: 1.0) == 60.0
    assert compute_backoff(10000, base=1.0, cap=60.0, rand=lambda: 0.0) == 30.0


def test_stale_generation_callbacks_are_ignored():
    active_gen = 2
    stale = SubscriberSession(
        topic="nexuscore/telemetry",
        generation=1,
        active_generation_fn=lambda: active_gen,
        connected=True,
        subscription_ready=True,
    )
    client = create_client(MQTTSettings(), session=stale)
    client.subscribe = Mock(return_value=(mqtt.MQTT_ERR_SUCCESS, 1))
    client.ack = Mock(return_value=mqtt.MQTT_ERR_SUCCESS)
    client.disconnect = Mock()

    with patch.object(mqtt_subscriber, "save_telemetry", return_value=True) as save:
        client.on_connect(
            client,
            stale,
            mqtt.ConnectFlags(session_present=False),
            mqtt.ReasonCode(PacketTypes.CONNACK),
            None,
        )
        client.on_subscribe(
            client,
            stale,
            1,
            [mqtt.ReasonCode(PacketTypes.SUBACK, "Granted QoS 1")],
            None,
        )
        client.on_message(client, stale, make_message(10, valid_payload()))
        client.on_disconnect(
            client,
            stale,
            mqtt.DisconnectFlags(is_disconnect_packet_from_server=True),
            mqtt.ReasonCode(PacketTypes.DISCONNECT),
            None,
        )

    save.assert_not_called()
    client.subscribe.assert_not_called()
    client.ack.assert_not_called()
    client.disconnect.assert_not_called()
    assert stale.failed is False


def test_pre_suback_retained_deliveries_buffered_and_drained_fifo_on_suback():
    session = SubscriberSession(topic="nexuscore/telemetry", connected=True)
    client = create_client(MQTTSettings(), session=session)
    client.subscribe = Mock(return_value=(mqtt.MQTT_ERR_SUCCESS, 9))
    client.ack = Mock(return_value=mqtt.MQTT_ERR_SUCCESS)
    client.disconnect = Mock()

    # Simulate CONNACK with session_present=True; SUBACK not yet received.
    client.on_connect(
        client,
        session,
        mqtt.ConnectFlags(session_present=True),
        mqtt.ReasonCode(PacketTypes.CONNACK),
        None,
    )
    assert session.subscription_ready is False

    msg1 = make_message(11, valid_payload("550e8400-e29b-41d4-a716-446655440001"), dup=True)
    msg2 = make_message(12, valid_payload("550e8400-e29b-41d4-a716-446655440002"), dup=True)

    with patch.object(mqtt_subscriber, "save_telemetry", return_value=True) as save:
        client.on_message(client, session, msg1)
        client.on_message(client, session, msg2)
        # Neither processed nor ACKed before SUBACK.
        save.assert_not_called()
        client.ack.assert_not_called()
        assert len(session.buffered_messages) == 2

        # Matching QoS 1 SUBACK marks ready and drains FIFO.
        client.on_subscribe(
            client,
            session,
            9,
            [mqtt.ReasonCode(PacketTypes.SUBACK, "Granted QoS 1")],
            None,
        )

    assert session.is_ready is True
    assert len(session.buffered_messages) == 0
    assert [c.args[0].event_id.hex for c in save.call_args_list] == [
        "550e8400e29b41d4a716446655440001",
        "550e8400e29b41d4a716446655440002",
    ]
    assert client.ack.call_args_list == [call(11, 1), call(12, 1)]


def test_pre_suback_buffer_overflow_trips_transient_failure():
    session = SubscriberSession(
        topic="nexuscore/telemetry", connected=True, max_buffered_messages=2
    )
    client = create_client(MQTTSettings(), session=session)
    client.disconnect = Mock()
    client.ack = Mock()

    client.on_message(client, session, make_message(1, valid_payload()))
    client.on_message(client, session, make_message(2, valid_payload()))
    assert session.failed is False

    client.on_message(client, session, make_message(3, valid_payload()))
    assert session.failed is True
    assert session.fatal is False
    client.ack.assert_not_called()
    client.disconnect.assert_called_once_with()


def test_pre_suback_drain_stops_on_first_persistence_failure():
    session = SubscriberSession(
        topic="nexuscore/telemetry", connected=True, pending_subscribe_mid=5
    )
    client = create_client(MQTTSettings(), session=session)
    client.ack = Mock(return_value=mqtt.MQTT_ERR_SUCCESS)
    client.disconnect = Mock()

    client.on_message(client, session, make_message(21, valid_payload()))
    client.on_message(client, session, make_message(22, valid_payload()))

    with patch.object(
        mqtt_subscriber, "save_telemetry", side_effect=[OperationalError("db down"), True]
    ) as save:
        client.on_subscribe(
            client,
            session,
            5,
            [mqtt.ReasonCode(PacketTypes.SUBACK, "Granted QoS 1")],
            None,
        )

    assert save.call_count == 1
    client.ack.assert_not_called()
    assert session.failed is True
    assert session.fatal is False
    client.disconnect.assert_called_once_with()


def test_mismatched_suback_mid_is_ignored():
    session = SubscriberSession(
        topic="nexuscore/telemetry", connected=True, pending_subscribe_mid=7
    )
    client = create_client(MQTTSettings(), session=session)
    client.on_subscribe(
        client,
        session,
        99,
        [mqtt.ReasonCode(PacketTypes.SUBACK, "Granted QoS 1")],
        None,
    )
    assert session.subscription_ready is False
    assert session.failed is False


@pytest.mark.parametrize(
    "suback_name, expect_fatal",
    [
        ("Granted QoS 0", True),
        ("Not authorized", True),
        ("Unspecified error", False),
    ],
)
def test_suback_downgrade_or_rejection_classification(suback_name, expect_fatal):
    session = SubscriberSession(
        topic="nexuscore/telemetry", connected=True, pending_subscribe_mid=4
    )
    client = create_client(MQTTSettings(), session=session)
    client.disconnect = Mock()
    client.on_message(client, session, make_message(1, valid_payload()))

    client.on_subscribe(
        client,
        session,
        4,
        [mqtt.ReasonCode(PacketTypes.SUBACK, suback_name)],
        None,
    )

    assert session.subscription_ready is False
    assert session.failed is True
    assert session.fatal is expect_fatal
    client.disconnect.assert_called_once_with()


def test_unexpected_disconnect_trips_transient_failure():
    session = SubscriberSession(
        topic="nexuscore/telemetry", connected=True, subscription_ready=True
    )
    client = create_client(MQTTSettings(), session=session)
    client.on_disconnect(
        client,
        session,
        mqtt.DisconnectFlags(is_disconnect_packet_from_server=True),
        mqtt.ReasonCode(PacketTypes.DISCONNECT, "Normal disconnection"),
        None,
    )
    assert session.connected is False
    assert session.subscription_ready is False
    assert session.failed is True
    assert session.fatal is False


def test_supervisor_recovers_from_transient_db_outage_then_stops_cleanly():
    stop = Event()
    waits = []
    orig_wait = stop.wait

    def record_wait(timeout=None):
        waits.append(timeout)
        return False

    stop.wait = record_wait

    with (
        patch.object(mqtt_subscriber, "pool"),
        patch.object(
            mqtt_subscriber,
            "require_initialized",
            side_effect=[PoolTimeout("db down"), OperationalError("still down"), None],
        ),
        patch.object(mqtt, "Client", autospec=True) as constructor,
    ):
        instance = constructor.return_value
        instance.connect.return_value = mqtt.MQTT_ERR_SUCCESS
        instance.loop.side_effect = lambda timeout=1.0: (
            stop.set() or mqtt.MQTT_ERR_SUCCESS
        )
        run_subscriber(stop_event=stop, sleep_rand=lambda: 1.0)

    assert waits == [1.0, 2.0]
    instance.connect.assert_called_once()
    stop.wait = orig_wait


def test_supervisor_stops_fatally_on_qos_zero_downgrade():
    stop = Event()
    with (
        patch.object(mqtt_subscriber, "pool"),
        patch.object(mqtt_subscriber, "require_initialized"),
        patch.object(mqtt, "Client", autospec=True) as constructor,
    ):
        instance = constructor.return_value
        instance.connect.return_value = mqtt.MQTT_ERR_SUCCESS
        instance.subscribe.return_value = (mqtt.MQTT_ERR_SUCCESS, 1)

        def drive(timeout=1.0):
            session = constructor.call_args.kwargs["userdata"]
            mqtt_subscriber.on_connect(
                instance,
                session,
                mqtt.ConnectFlags(session_present=False),
                mqtt.ReasonCode(PacketTypes.CONNACK),
                None,
            )
            mqtt_subscriber.on_subscribe(
                instance,
                session,
                1,
                [mqtt.ReasonCode(PacketTypes.SUBACK, "Granted QoS 0")],
                None,
            )
            return mqtt.MQTT_ERR_SUCCESS

        instance.loop.side_effect = drive
        with pytest.raises(FatalSubscriberError, match="QoS 1"):
            run_subscriber(stop_event=stop)

    assert constructor.call_count == 1


def test_supervisor_stops_fatally_on_persistent_session_loss(caplog):
    stop = Event()
    stop.wait = lambda timeout=None: False
    attempt_num = 0
    client_cls = mqtt.Client

    with (
        patch.object(mqtt_subscriber, "pool"),
        patch.object(mqtt_subscriber, "require_initialized"),
        patch.object(mqtt, "Client", autospec=True) as constructor,
        caplog.at_level(logging.CRITICAL),
    ):

        def make_client(*args, **kwargs):
            nonlocal attempt_num
            attempt_num += 1
            client_mock = Mock(spec=client_cls)
            client_mock.connect.return_value = mqtt.MQTT_ERR_SUCCESS
            client_mock.subscribe.return_value = (mqtt.MQTT_ERR_SUCCESS, attempt_num)
            session = kwargs["userdata"]

            if attempt_num == 1:
                # Session 1 establishes cleanly, then drops unexpectedly.
                calls = [0]

                def loop_one(timeout=1.0):
                    calls[0] += 1
                    if calls[0] == 1:
                        mqtt_subscriber.on_connect(
                            client_mock,
                            session,
                            mqtt.ConnectFlags(session_present=False),
                            mqtt.ReasonCode(PacketTypes.CONNACK),
                            None,
                        )
                        mqtt_subscriber.on_subscribe(
                            client_mock,
                            session,
                            1,
                            [mqtt.ReasonCode(PacketTypes.SUBACK, "Granted QoS 1")],
                            None,
                        )
                        return mqtt.MQTT_ERR_SUCCESS
                    mqtt_subscriber.on_disconnect(
                        client_mock,
                        session,
                        mqtt.DisconnectFlags(is_disconnect_packet_from_server=True),
                        mqtt.ReasonCode(PacketTypes.DISCONNECT),
                        None,
                    )
                    return mqtt.MQTT_ERR_CONN_LOST

                client_mock.loop.side_effect = loop_one
            else:
                # Session 2 reconnects with session_present=False -> CRITICAL fatal stop!
                def loop_two(timeout=1.0):
                    mqtt_subscriber.on_connect(
                        client_mock,
                        session,
                        mqtt.ConnectFlags(session_present=False),
                        mqtt.ReasonCode(PacketTypes.CONNACK),
                        None,
                    )
                    return mqtt.MQTT_ERR_SUCCESS

                client_mock.loop.side_effect = loop_two

            return client_mock

        constructor.side_effect = make_client
        with pytest.raises(FatalSubscriberError, match="session continuity lost"):
            run_subscriber(stop_event=stop, sleep_rand=lambda: 0.0)

    assert attempt_num == 2
    assert "MQTT persistent session lost" in caplog.text


@pytest.mark.parametrize("stage", ["connack", "suback"])
def test_supervisor_enforces_connack_and_suback_timeouts(stage):
    stop = Event()
    now = [0.0]

    def fake_clock():
        return now[0]

    def stop_on_backoff(timeout=None):
        stop.set()
        return True

    stop.wait = stop_on_backoff

    with (
        patch.object(mqtt_subscriber, "pool"),
        patch.object(mqtt_subscriber, "require_initialized"),
        patch.object(mqtt, "Client", autospec=True) as constructor,
    ):
        instance = constructor.return_value
        instance.connect.return_value = mqtt.MQTT_ERR_SUCCESS
        instance.subscribe.return_value = (mqtt.MQTT_ERR_SUCCESS, 1)

        def advance(timeout=1.0):
            session = constructor.call_args.kwargs["userdata"]
            if stage == "suback" and not session.connected_event.is_set():
                mqtt_subscriber.on_connect(
                    instance,
                    session,
                    mqtt.ConnectFlags(session_present=False),
                    mqtt.ReasonCode(PacketTypes.CONNACK),
                    None,
                )
            now[0] += 11.0
            return mqtt.MQTT_ERR_SUCCESS

        instance.loop.side_effect = advance
        run_subscriber(stop_event=stop, clock=fake_clock)

    session = constructor.call_args.kwargs["userdata"]
    assert session.failed is True
    assert session.fatal is False
    assert (
        "CONNACK timed out" if stage == "connack" else "SUBACK timed out"
    ) in session.failure_reason
    instance.disconnect.assert_called_once_with()


def test_supervisor_stops_fatally_on_auth_refusal():
    with (
        patch.object(mqtt_subscriber, "pool"),
        patch.object(mqtt_subscriber, "require_initialized"),
        patch.object(mqtt, "Client", autospec=True) as constructor,
    ):
        instance = constructor.return_value
        instance.connect.return_value = mqtt.MQTT_ERR_SUCCESS

        def refuse(timeout=1.0):
            session = constructor.call_args.kwargs["userdata"]
            mqtt_subscriber.on_connect(
                instance,
                session,
                mqtt.ConnectFlags(session_present=False),
                mqtt.ReasonCode(PacketTypes.CONNACK, "Not authorized"),
                None,
            )
            return mqtt.MQTT_ERR_SUCCESS

        instance.loop.side_effect = refuse
        with pytest.raises(FatalSubscriberError, match="Not authorized"):
            run_subscriber(stop_event=Event())

    assert constructor.call_count == 1


def test_supervisor_wraps_invalid_config_as_fatal(monkeypatch):
    monkeypatch.setenv("MQTT_KEEPALIVE", "0")
    with pytest.raises(FatalSubscriberError, match="Invalid MQTT configuration"):
        run_subscriber(stop_event=Event())


def test_supervisor_fails_fatally_on_db_programming_error():
    from psycopg import ProgrammingError

    with (
        patch.object(mqtt_subscriber, "pool"),
        patch.object(
            mqtt_subscriber,
            "require_initialized",
            side_effect=ProgrammingError("permission denied"),
        ),
        patch.object(mqtt, "Client", autospec=True) as constructor,
    ):
        with pytest.raises(FatalSubscriberError, match="permission denied"):
            run_subscriber(stop_event=Event())

    constructor.assert_not_called()


def test_supervisor_fails_fatally_on_protocol_error_loop_exit():
    with (
        patch.object(mqtt_subscriber, "pool"),
        patch.object(mqtt_subscriber, "require_initialized"),
        patch.object(mqtt, "Client", autospec=True) as constructor,
    ):
        instance = constructor.return_value
        instance.connect.return_value = mqtt.MQTT_ERR_SUCCESS
        instance.loop.return_value = mqtt.MQTT_ERR_PROTOCOL
        with pytest.raises(FatalSubscriberError, match="protocol"):
            run_subscriber(stop_event=Event())

    assert constructor.call_count == 1


def test_supervisor_recovers_from_transient_mqtt_error_and_cancels_on_shutdown():
    stop = Event()
    waits = []
    client_cls = mqtt.Client
    generations = []

    def fake_wait(timeout=None):
        waits.append(timeout)
        return False

    stop.wait = fake_wait

    with (
        patch.object(mqtt_subscriber, "pool"),
        patch.object(mqtt_subscriber, "require_initialized"),
        patch.object(mqtt, "Client", autospec=True) as constructor,
    ):
        attempt = 0

        def make_client(*args, **kwargs):
            nonlocal attempt
            attempt += 1
            session = kwargs["userdata"]
            generations.append(session.generation)
            client_mock = Mock(spec=client_cls)
            if attempt == 1:
                client_mock.connect.side_effect = OSError("connection refused")
            else:
                client_mock.connect.return_value = mqtt.MQTT_ERR_SUCCESS
                client_mock.subscribe.return_value = (mqtt.MQTT_ERR_SUCCESS, 2)

                def healthy_then_stop(timeout=1.0):
                    mqtt_subscriber.on_connect(
                        client_mock,
                        session,
                        mqtt.ConnectFlags(session_present=False),
                        mqtt.ReasonCode(PacketTypes.CONNACK),
                        None,
                    )
                    mqtt_subscriber.on_subscribe(
                        client_mock,
                        session,
                        2,
                        [mqtt.ReasonCode(PacketTypes.SUBACK, "Granted QoS 1")],
                        None,
                    )
                    stop.set()
                    return mqtt.MQTT_ERR_SUCCESS

                client_mock.loop.side_effect = healthy_then_stop
            return client_mock

        constructor.side_effect = make_client
        run_subscriber(stop_event=stop, sleep_rand=lambda: 1.0)

    assert generations == [1, 2]
    assert waits == [1.0]


def test_shutdown_interrupts_backoff_immediately():
    stop = Event()
    waited = []

    def interrupt_wait(timeout=None):
        waited.append(timeout)
        stop.set()
        return True

    stop.wait = interrupt_wait

    with (
        patch.object(mqtt_subscriber, "pool"),
        patch.object(
            mqtt_subscriber,
            "require_initialized",
            side_effect=OperationalError("db offline"),
        ),
    ):
        run_subscriber(stop_event=stop, sleep_rand=lambda: 1.0)

    assert waited == [1.0]
