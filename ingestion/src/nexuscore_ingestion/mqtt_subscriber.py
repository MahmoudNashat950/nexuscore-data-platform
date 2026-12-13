import logging

import paho.mqtt.client as mqtt

from nexuscore_ingestion.config import MQTTSettings


logger = logging.getLogger(__name__)
QOS = 1


def on_connect(
    client: mqtt.Client,
    topic: str,
    flags: mqtt.ConnectFlags,
    reason_code: mqtt.ReasonCode,
    properties: mqtt.Properties | None,
) -> None:
    if reason_code.is_failure:
        logger.error("MQTT connection refused (%s)", reason_code)
        return

    logger.info("Connected to MQTT broker (session present=%s)", flags.session_present)
    result, _ = client.subscribe(topic, qos=QOS)
    if result != mqtt.MQTT_ERR_SUCCESS:
        logger.error(
            "Failed to request subscription to %s (%s)",
            topic,
            mqtt.error_string(result),
        )


def on_subscribe(
    client: mqtt.Client,
    topic: str,
    mid: int,
    reason_codes: list[mqtt.ReasonCode],
    properties: mqtt.Properties | None,
) -> None:
    if len(reason_codes) != 1 or reason_codes[0] != QOS:
        logger.error(
            "Broker did not grant QoS %d for %s (mid=%d, result=%s)",
            QOS,
            topic,
            mid,
            reason_codes,
        )
        return

    logger.info("Subscribed to %s at QoS %d (mid=%d)", topic, QOS, mid)


def create_client(config: MQTTSettings) -> mqtt.Client:
    client = mqtt.Client(
        callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
        client_id=config.client_id,
        protocol=mqtt.MQTTv311,
        clean_session=False,
        manual_ack=True,
        userdata=config.topic,
    )
    client.on_connect = on_connect
    client.on_subscribe = on_subscribe
    return client


def run_subscriber() -> None:
    config = MQTTSettings()
    client = create_client(config)
    client.connect(config.broker_host, config.broker_port, config.keepalive)
    try:
        client.loop_forever()
    finally:
        client.disconnect()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    run_subscriber()
