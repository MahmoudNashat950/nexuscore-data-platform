import json
import logging
import math
from enum import StrEnum

import paho.mqtt.client as mqtt
from pydantic import ValidationError

from nexuscore_ingestion.config import MQTTSettings
from nexuscore_ingestion.database import pool
from nexuscore_ingestion.repositories.telemetry import save_telemetry
from nexuscore_ingestion.schemas import TelemetryEvent


logger = logging.getLogger(__name__)
QOS = 1


class ProcessingOutcome(StrEnum):
    PERSISTED = "persisted"
    DUPLICATE = "duplicate"
    INVALID_PAYLOAD = "invalid_payload"
    PERSISTENCE_ERROR = "persistence_error"
    PROCESSING_ERROR = "processing_error"


def _parse_json_float(value: str) -> float:
    # Python's JSON decoder accepts NaN and infinities, but JSONB rejects them.
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Non-finite JSON number")
    return number


def process_telemetry(payload: bytes) -> ProcessingOutcome:
    """Validate and persist one payload independently of MQTT delivery."""
    try:
        data = json.loads(
            payload.decode("utf-8"),
            parse_constant=_parse_json_float,
            parse_float=_parse_json_float,
        )
        event = TelemetryEvent.model_validate(data)
    except UnicodeDecodeError:
        logger.warning("Rejected telemetry payload with invalid UTF-8")
        return ProcessingOutcome.INVALID_PAYLOAD
    except ValidationError as exc:
        logger.warning("Telemetry validation failed (%d errors)", exc.error_count())
        return ProcessingOutcome.INVALID_PAYLOAD
    except (ValueError, RecursionError):
        logger.warning("Rejected invalid or excessively nested telemetry JSON")
        return ProcessingOutcome.INVALID_PAYLOAD
    except Exception:
        logger.exception("Unexpected error processing telemetry payload")
        return ProcessingOutcome.PROCESSING_ERROR

    try:
        stored = save_telemetry(event)
    except Exception:
        logger.exception("Failed to persist telemetry event %s", event.event_id)
        return ProcessingOutcome.PERSISTENCE_ERROR

    if stored is True:
        logger.info("Persisted telemetry event %s", event.event_id)
        return ProcessingOutcome.PERSISTED
    if stored is False:
        logger.info("Duplicate telemetry event %s", event.event_id)
        return ProcessingOutcome.DUPLICATE

    logger.error("Unexpected repository result for telemetry event %s", event.event_id)
    return ProcessingOutcome.PERSISTENCE_ERROR


def on_message(client: mqtt.Client, topic: str, message: mqtt.MQTTMessage) -> None:
    try:
        outcome = process_telemetry(message.payload)
    except Exception:
        logger.exception("Unexpected MQTT processing failure (mid=%d)", message.mid)
        return

    if message.qos <= 0 or (
        outcome is not ProcessingOutcome.PERSISTED
        and outcome is not ProcessingOutcome.DUPLICATE
    ):
        return

    try:
        result = client.ack(message.mid, message.qos)
    except Exception:
        logger.exception(
            "MQTT acknowledgment raised an exception (mid=%d, qos=%d, outcome=%s)",
            message.mid,
            message.qos,
            outcome,
        )
        return

    if result != mqtt.MQTT_ERR_SUCCESS:
        logger.error(
            "MQTT acknowledgment failed (mid=%d, qos=%d, outcome=%s, rc=%s, %s)",
            message.mid,
            message.qos,
            outcome,
            result,
            mqtt.error_string(result),
        )
        return

    logger.info(
        "Paho accepted MQTT acknowledgment (mid=%d, qos=%d, outcome=%s)",
        message.mid,
        message.qos,
        outcome,
    )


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
    client.on_message = on_message
    return client


def run_subscriber() -> None:
    config = MQTTSettings()
    client = create_client(config)
    with pool:
        client.connect(config.broker_host, config.broker_port, config.keepalive)
        try:
            client.loop_forever()
        finally:
            client.disconnect()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    run_subscriber()
