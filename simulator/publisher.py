import logging
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from threading import Event
from time import monotonic

import paho.mqtt.client as mqtt

from nexuscore_ingestion.config import MQTTSettings
from nexuscore_ingestion.schemas import TelemetryEvent

from .inventory import Device
from .telemetry import TelemetryGenerator


logger = logging.getLogger(__name__)
TIMEOUT = 5


@contextmanager
def publisher(config: MQTTSettings) -> Iterator[mqtt.Client]:
    """Use a separate clean session so the ingestion client stays connected."""
    client = mqtt.Client(
        callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
        protocol=mqtt.MQTTv311,
        clean_session=True,
        reconnect_on_failure=False,
    )
    connected = Event()

    def on_connect(client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            logger.error("Broker refused simulator connection (%s)", reason_code)
        connected.set()

    client.on_connect = on_connect
    try:
        rc = client.connect(config.broker_host, config.broker_port, config.keepalive)
        if rc != mqtt.MQTT_ERR_SUCCESS:
            raise ConnectionError(mqtt.error_string(rc))
        rc = client.loop_start()
        if rc != mqtt.MQTT_ERR_SUCCESS:
            raise ConnectionError(mqtt.error_string(rc))
        if not connected.wait(TIMEOUT) or not client.is_connected():
            raise ConnectionError("MQTT connection was not established")
        yield client
    finally:
        client.disconnect()
        client.loop_stop()


def publish(client: mqtt.Client, topic: str, event: TelemetryEvent) -> None:
    info = client.publish(topic, event.model_dump_json(), qos=1, retain=False)
    if info.rc != mqtt.MQTT_ERR_SUCCESS:
        raise RuntimeError(f"MQTT publish failed: {mqtt.error_string(info.rc)}")
    info.wait_for_publish(timeout=TIMEOUT)
    if not info.is_published():
        raise TimeoutError(f"No MQTT PUBACK for event {event.event_id}")
    logger.debug("PUBACK event_id=%s device_id=%s", event.event_id, event.device_id)


def simulate(
    client: mqtt.Client,
    topic: str,
    devices: list[Device],
    generator: TelemetryGenerator,
    stop: Event,
    cycles: int | None = None,
) -> int:
    spacing = generator.interval / len(devices)
    confirmed = 0
    deadline = monotonic()
    while cycles is None or confirmed < cycles * len(devices):
        if stop.wait(max(0, deadline - monotonic())):
            break
        # Anchor each slot to its actual start. Never replay missed slots in a burst.
        deadline = monotonic() + spacing
        device = devices[confirmed % len(devices)]
        event = generator.next_event(device, datetime.now(UTC))
        publish(client, topic, event)
        confirmed += 1
    return confirmed
