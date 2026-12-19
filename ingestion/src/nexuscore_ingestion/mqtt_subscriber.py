import json
import logging
import math
import random
import signal
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from threading import Event
from time import monotonic

import paho.mqtt.client as mqtt
import psycopg
from psycopg_pool import PoolTimeout
from pydantic import ValidationError

from nexuscore_ingestion.config import MQTTSettings, settings
from nexuscore_ingestion.database import pool
from nexuscore_ingestion.migrations import require_initialized
from nexuscore_ingestion.repositories.quarantine import (
    DuplicateJsonKeyError,
    reject_duplicate_json_keys,
    save_quarantine,
)
from nexuscore_ingestion.repositories.telemetry import (
    DeviceRegistryError,
    save_telemetry,
)
from nexuscore_ingestion.schemas import TelemetryEvent


logger = logging.getLogger(__name__)
QOS = 1
MAX_PRE_SUBACK_BUFFERED = 64

_FATAL_CONNACK_REASONS = frozenset(
    {
        "Unsupported protocol version",
        "Client identifier not valid",
        "Bad user name or password",
        "Not authorized",
        "Banned",
        "Bad authentication method",
        "Malformed packet",
        "Protocol error",
    }
)


class FatalSubscriberError(RuntimeError):
    """Raised when the subscriber must fail closed with a non-zero exit."""


class ProcessingOutcome(StrEnum):
    PERSISTED = "persisted"
    DUPLICATE = "duplicate"
    QUARANTINED = "quarantined"
    INVALID_PAYLOAD = "invalid_payload"
    PERSISTENCE_ERROR = "persistence_error"
    PROCESSING_ERROR = "processing_error"


@dataclass
class SubscriberSession:
    """Per-connection session state with generation guard and failure latch."""

    topic: str
    generation: int = 1
    active_generation_fn: Callable[[], int] | None = None
    expected_session_present: bool = False
    connected: bool = False
    session_established: bool = False
    subscription_ready: bool = False
    processed_ok: bool = False
    pending_subscribe_mid: int | None = None
    failed: bool = False
    fatal: bool = False
    failure_reason: str | None = None
    stop_event: Event = field(default_factory=Event)
    connected_event: Event = field(default_factory=Event)
    subscribed_event: Event = field(default_factory=Event)
    disconnected_event: Event = field(default_factory=Event)
    buffered_messages: deque[mqtt.MQTTMessage] = field(default_factory=deque)
    max_buffered_messages: int = MAX_PRE_SUBACK_BUFFERED

    def is_current(self) -> bool:
        if self.active_generation_fn is None:
            return True
        return self.active_generation_fn() == self.generation

    @property
    def is_ready(self) -> bool:
        return (
            self.connected
            and self.subscription_ready
            and not self.failed
            and not self.stop_event.is_set()
        )

    def trip_failure(self, reason: str, *, fatal: bool = False) -> None:
        self.failed = True
        self.subscription_ready = False
        if fatal:
            self.fatal = True
        if self.failure_reason is None:
            self.failure_reason = reason


def _session_from_userdata(userdata: SubscriberSession | str) -> SubscriberSession:
    if isinstance(userdata, SubscriberSession):
        return userdata
    return SubscriberSession(topic=str(userdata), connected=True, subscription_ready=True)


def compute_backoff(
    attempt: int,
    base: float = 1.0,
    cap: float = 60.0,
    rand: Callable[[], float] = random.random,
) -> float:
    """Return bounded equal-jitter exponential backoff in seconds."""
    exponent = min(max(0, attempt - 1), 62)
    ceiling = min(cap, base * (2 ** exponent))
    sample = min(1.0, max(0.0, float(rand())))
    return ceiling * (0.5 + 0.5 * sample)


def _safe_disconnect(client: mqtt.Client) -> None:
    try:
        client.disconnect()
    except Exception:
        logger.debug("Ignoring exception while disconnecting MQTT client", exc_info=True)


def _parse_json_float(value: str) -> float:
    # Python's JSON decoder accepts NaN and infinities, but JSONB rejects them.
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Non-finite JSON number")
    if number == 0.0:
        # Only the significand matters here. For example, 0e-999 is exactly zero.
        significand = value.lower().partition("e")[0]
        if any(digit in "123456789" for digit in significand):
            raise ValueError("JSON number underflowed to zero")
    return number


def _quarantine_invalid(
    payload: bytes, reason: str, *, force_raw: bool = False
) -> ProcessingOutcome:
    try:
        if force_raw:
            stored = save_quarantine(payload, reason, force_raw=True)
        else:
            stored = save_quarantine(payload, reason)
    except Exception:
        logger.exception("Failed to quarantine invalid telemetry")
        return ProcessingOutcome.INVALID_PAYLOAD

    if stored is not True:
        logger.error("Quarantine repository did not confirm persistence")
        return ProcessingOutcome.INVALID_PAYLOAD

    logger.info("Quarantined invalid telemetry")
    return ProcessingOutcome.QUARANTINED


def _bounded_preview(text: str, max_len: int = 128) -> str:
    return text if len(text) <= max_len else f"{text[: max_len - 3]}..."


def _message_topic(message: mqtt.MQTTMessage) -> str | None:
    try:
        return message.topic
    except UnicodeDecodeError:
        return None


def _topic_matches(expected_filter: str, actual_topic: str | None) -> bool:
    if not actual_topic:
        return False
    return mqtt.topic_matches_sub(expected_filter, actual_topic)


def process_telemetry(payload: bytes) -> ProcessingOutcome:
    """Validate and persist one payload independently of MQTT delivery."""
    try:
        data = json.loads(
            payload.decode("utf-8"),
            parse_constant=_parse_json_float,
            parse_float=_parse_json_float,
            object_pairs_hook=reject_duplicate_json_keys,
        )
    except UnicodeDecodeError as exc:
        logger.warning("Rejected telemetry payload with invalid UTF-8")
        return _quarantine_invalid(payload, f"Invalid UTF-8 at byte {exc.start}")
    except json.JSONDecodeError as exc:
        logger.warning("Rejected invalid telemetry JSON")
        return _quarantine_invalid(
            payload, f"Invalid JSON at character {exc.pos} ({exc.msg})"
        )
    except DuplicateJsonKeyError as exc:
        logger.warning("Rejected telemetry JSON with duplicate key")
        return _quarantine_invalid(payload, str(exc))
    except (ValueError, RecursionError):
        logger.warning("Rejected invalid or excessively nested telemetry JSON")
        return _quarantine_invalid(
            payload, "Invalid numeric value or excessive JSON nesting"
        )
    except Exception:
        logger.exception("Unexpected error decoding telemetry payload")
        return ProcessingOutcome.PROCESSING_ERROR

    try:
        event = TelemetryEvent.model_validate(data)
    except ValidationError as exc:
        logger.warning("Telemetry validation failed (%d errors)", exc.error_count())
        errors = exc.errors(
            include_input=False, include_context=False, include_url=False
        )
        return _quarantine_invalid(
            payload, f"Telemetry validation failed {json.dumps(errors)}"
        )
    except Exception:
        logger.exception("Unexpected error processing telemetry payload")
        return ProcessingOutcome.PROCESSING_ERROR

    try:
        stored = save_telemetry(event)
    except DeviceRegistryError as exc:
        logger.warning(
            "Rejected telemetry event %s by device registry: %s",
            event.event_id,
            exc,
        )
        return _quarantine_invalid(payload, str(exc))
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


def _handle_delivery(
    client: mqtt.Client, session: SubscriberSession, message: mqtt.MQTTMessage
) -> None:
    if not session.is_current() or session.failed or session.stop_event.is_set():
        return

    actual_topic = _message_topic(message)
    if not _topic_matches(session.topic, actual_topic):
        topic_label = (
            _bounded_preview(actual_topic)
            if actual_topic is not None
            else "<invalid-utf8-topic>"
        )
        reason = (
            f"Unexpected MQTT topic {topic_label!r} "
            f"(expected {_bounded_preview(session.topic)!r})"
        )
        if message.qos <= 0:
            logger.warning(
                "Policy violation: unexpected topic %r received at QoS 0 "
                "(not recoverable by MQTT)",
                topic_label,
            )
        else:
            logger.warning(
                "Quarantining delivery on unexpected MQTT topic %r (mid=%d, qos=%d)",
                topic_label,
                message.mid,
                message.qos,
            )
        outcome = _quarantine_invalid(message.payload, reason, force_raw=True)
    else:
        try:
            outcome = process_telemetry(message.payload)
        except Exception:
            logger.exception("Unexpected MQTT processing failure (mid=%d)", message.mid)
            session.trip_failure(
                f"Unexpected MQTT processing failure (mid={message.mid})", fatal=False
            )
            _safe_disconnect(client)
            return

    if (
        outcome is not ProcessingOutcome.PERSISTED
        and outcome is not ProcessingOutcome.DUPLICATE
        and outcome is not ProcessingOutcome.QUARANTINED
    ):
        session.trip_failure(
            f"Recoverable delivery failure (mid={message.mid}, outcome={outcome.value})",
            fatal=False,
        )
        _safe_disconnect(client)
        return

    if message.qos <= 0:
        return

    if not session.is_current() or session.failed:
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
        session.trip_failure(
            f"MQTT acknowledgment raised an exception (mid={message.mid})",
            fatal=False,
        )
        _safe_disconnect(client)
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
        session.trip_failure(
            f"MQTT acknowledgment failed (mid={message.mid}, rc={result})",
            fatal=False,
        )
        _safe_disconnect(client)
        return

    logger.info(
        "Paho accepted MQTT acknowledgment (mid=%d, qos=%d, outcome=%s)",
        message.mid,
        message.qos,
        outcome,
    )
    session.processed_ok = True


def on_message(
    client: mqtt.Client,
    userdata: SubscriberSession | str,
    message: mqtt.MQTTMessage,
) -> None:
    session = _session_from_userdata(userdata)
    if not session.is_current() or session.failed or session.stop_event.is_set():
        return

    if not session.subscription_ready:
        if len(session.buffered_messages) >= session.max_buffered_messages:
            logger.error(
                "Pre-SUBACK buffer limit (%d) exceeded; triggering recovery",
                session.max_buffered_messages,
            )
            session.trip_failure("Pre-SUBACK message buffer exceeded", fatal=False)
            _safe_disconnect(client)
            return
        logger.info(
            "Buffering pre-SUBACK MQTT delivery (mid=%d, qos=%d, dup=%s)",
            message.mid,
            message.qos,
            message.dup,
        )
        session.buffered_messages.append(message)
        return

    _handle_delivery(client, session, message)


def on_connect(
    client: mqtt.Client,
    userdata: SubscriberSession | str,
    flags: mqtt.ConnectFlags,
    reason_code: mqtt.ReasonCode,
    properties: mqtt.Properties | None,
) -> None:
    session = _session_from_userdata(userdata)
    if not session.is_current() or session.failed or session.stop_event.is_set():
        return

    session.subscription_ready = False
    session.pending_subscribe_mid = None

    if reason_code.is_failure:
        logger.error("MQTT connection refused (%s)", reason_code)
        fatal = str(reason_code) in _FATAL_CONNACK_REASONS
        session.trip_failure(f"MQTT connection refused ({reason_code})", fatal=fatal)
        session.connected_event.set()
        _safe_disconnect(client)
        return

    if session.expected_session_present and not flags.session_present:
        logger.critical(
            "MQTT persistent session lost (session_present=False after prior session); "
            "stopping subscriber"
        )
        session.trip_failure("MQTT persistent session continuity lost", fatal=True)
        session.connected_event.set()
        _safe_disconnect(client)
        return

    session.connected = True
    session.session_established = True
    session.connected_event.set()
    logger.info("Connected to MQTT broker (session present=%s)", flags.session_present)

    result, mid = client.subscribe(session.topic, qos=QOS)
    if result != mqtt.MQTT_ERR_SUCCESS:
        logger.error(
            "Failed to request subscription to %s (%s)",
            session.topic,
            mqtt.error_string(result),
        )
        session.trip_failure(
            f"Failed to request subscription ({mqtt.error_string(result)})",
            fatal=False,
        )
        _safe_disconnect(client)
        return

    session.pending_subscribe_mid = mid


def on_subscribe(
    client: mqtt.Client,
    userdata: SubscriberSession | str,
    mid: int,
    reason_codes: list[mqtt.ReasonCode],
    properties: mqtt.Properties | None,
) -> None:
    session = _session_from_userdata(userdata)
    if not session.is_current() or session.failed or session.stop_event.is_set():
        return

    if session.pending_subscribe_mid is not None and mid != session.pending_subscribe_mid:
        logger.warning(
            "Ignoring SUBACK for unexpected mid=%d (expected %d)",
            mid,
            session.pending_subscribe_mid,
        )
        return

    if len(reason_codes) != 1 or reason_codes[0] != QOS:
        logger.error(
            "Broker did not grant QoS %d for %s (mid=%d, result=%s)",
            QOS,
            session.topic,
            mid,
            reason_codes,
        )
        downgraded = len(reason_codes) == 1 and reason_codes[0] == 0
        auth_denied = any(str(code) == "Not authorized" for code in reason_codes)
        session.trip_failure(
            f"Broker did not grant QoS {QOS} ({reason_codes})",
            fatal=downgraded or auth_denied,
        )
        session.subscribed_event.set()
        _safe_disconnect(client)
        return

    session.subscription_ready = True
    session.subscribed_event.set()
    logger.info("Subscribed to %s at QoS %d (mid=%d)", session.topic, QOS, mid)

    while (
        session.buffered_messages
        and session.is_current()
        and not session.failed
        and not session.stop_event.is_set()
    ):
        buffered = session.buffered_messages.popleft()
        _handle_delivery(client, session, buffered)


def on_disconnect(
    client: mqtt.Client,
    userdata: SubscriberSession | str,
    disconnect_flags: mqtt.DisconnectFlags,
    reason_code: mqtt.ReasonCode,
    properties: mqtt.Properties | None,
) -> None:
    session = _session_from_userdata(userdata)
    if not session.is_current():
        return

    session.connected = False
    session.subscription_ready = False
    session.disconnected_event.set()
    if not session.stop_event.is_set() and not session.failed:
        logger.warning("Unexpected MQTT disconnect (%s)", reason_code)
        session.trip_failure(f"Unexpected MQTT disconnect ({reason_code})", fatal=False)


def create_client(
    config: MQTTSettings,
    session: SubscriberSession | None = None,
) -> mqtt.Client:
    if session is None:
        session = SubscriberSession(topic=config.topic)
    client = mqtt.Client(
        callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
        client_id=config.client_id,
        protocol=mqtt.MQTTv311,
        clean_session=False,
        reconnect_on_failure=False,
        manual_ack=True,
        userdata=session,
    )
    client.connect_timeout = config.connect_timeout
    client.on_connect = on_connect
    client.on_subscribe = on_subscribe
    client.on_message = on_message
    client.on_disconnect = on_disconnect
    return client


def _verify_database_ready() -> None:
    """Verify PostgreSQL connectivity and initialized schema before MQTT connect."""
    try:
        with pool.connection(timeout=settings.db_pool_timeout) as conn:
            require_initialized(conn)
    except (RuntimeError, psycopg.ProgrammingError) as exc:
        raise FatalSubscriberError(f"Database initialization check failed: {exc}") from exc


def _run_session(
    client: mqtt.Client,
    config: MQTTSettings,
    session: SubscriberSession,
    stop_event: Event,
    clock: Callable[[], float],
    loop_step: float,
) -> bool:
    """Run one MQTT session generation; return True if it reached full readiness."""
    reached_ready = False
    try:
        rc = client.connect(config.broker_host, config.broker_port, config.keepalive)
        if rc != mqtt.MQTT_ERR_SUCCESS:
            session.trip_failure(
                f"MQTT connect failed ({mqtt.error_string(rc)})", fatal=False
            )
            return False

        connect_deadline = clock() + config.connect_timeout
        suback_deadline: float | None = None

        while not stop_event.is_set() and not session.failed:
            now = clock()
            if not session.connected_event.is_set():
                remaining = connect_deadline - now
                if remaining <= 0:
                    logger.error(
                        "MQTT CONNACK timed out after %.1fs", config.connect_timeout
                    )
                    session.trip_failure("MQTT CONNACK timed out", fatal=False)
                    break
                step = min(loop_step, remaining)
            elif not session.subscribed_event.is_set():
                if suback_deadline is None:
                    suback_deadline = now + config.suback_timeout
                remaining = suback_deadline - now
                if remaining <= 0:
                    logger.error(
                        "MQTT SUBACK timed out after %.1fs", config.suback_timeout
                    )
                    session.trip_failure("MQTT SUBACK timed out", fatal=False)
                    break
                step = min(loop_step, remaining)
            else:
                if session.is_ready:
                    reached_ready = True
                step = loop_step

            loop_rc = client.loop(timeout=max(0.0, step))
            if session.is_ready:
                reached_ready = True
            if loop_rc != mqtt.MQTT_ERR_SUCCESS:
                if not stop_event.is_set() and not session.failed:
                    fatal = loop_rc == mqtt.MQTT_ERR_PROTOCOL
                    logger.warning(
                        "MQTT network loop exited (%s)", mqtt.error_string(loop_rc)
                    )
                    session.trip_failure(
                        f"MQTT network loop exited ({mqtt.error_string(loop_rc)})",
                        fatal=fatal,
                    )
                break
    except (OSError, ConnectionError, TimeoutError) as exc:
        logger.warning("MQTT connection error: %s", exc)
        session.trip_failure(f"MQTT connection error: {exc}", fatal=False)
    finally:
        _safe_disconnect(client)

    return reached_ready


def run_subscriber(
    stop_event: Event | None = None,
    *,
    config: MQTTSettings | None = None,
    sleep_rand: Callable[[], float] = random.random,
    clock: Callable[[], float] = monotonic,
    loop_step: float = 0.2,
) -> None:
    try:
        mqtt_config = config or MQTTSettings()
    except ValueError as exc:
        raise FatalSubscriberError(f"Invalid MQTT configuration: {exc}") from exc

    shutdown = stop_event or Event()
    installed_signals: list[tuple[int, object]] = []
    if stop_event is None and threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGINT, signal.SIGTERM):
            installed_signals.append((sig, signal.getsignal(sig)))
            signal.signal(sig, lambda *_: shutdown.set())

    generation = 0
    prior_session_established = False
    attempt = 0

    try:
        with pool:
            while not shutdown.is_set():
                try:
                    _verify_database_ready()
                except FatalSubscriberError:
                    raise
                except (
                    psycopg.OperationalError,
                    psycopg.InterfaceError,
                    PoolTimeout,
                    OSError,
                ) as exc:
                    attempt += 1
                    delay = compute_backoff(
                        attempt,
                        mqtt_config.reconnect_base_delay,
                        mqtt_config.reconnect_max_delay,
                        sleep_rand,
                    )
                    logger.warning(
                        "Database unavailable (%s); retrying in %.2fs",
                        type(exc).__name__,
                        delay,
                    )
                    if shutdown.wait(delay):
                        break
                    continue

                generation += 1
                session = SubscriberSession(
                    topic=mqtt_config.topic,
                    generation=generation,
                    active_generation_fn=lambda: generation,
                    expected_session_present=prior_session_established,
                    stop_event=shutdown,
                )
                client = create_client(mqtt_config, session=session)
                reached_ready = _run_session(
                    client, mqtt_config, session, shutdown, clock, loop_step
                )

                if session.session_established:
                    prior_session_established = True
                if reached_ready and (session.processed_ok or not session.failed):
                    attempt = 0

                if session.fatal:
                    raise FatalSubscriberError(
                        session.failure_reason or "Fatal MQTT subscriber error"
                    )

                if shutdown.is_set():
                    break

                attempt += 1
                delay = compute_backoff(
                    attempt,
                    mqtt_config.reconnect_base_delay,
                    mqtt_config.reconnect_max_delay,
                    sleep_rand,
                )
                logger.warning(
                    "MQTT session ended (%s); recovering in %.2fs",
                    session.failure_reason or "unknown",
                    delay,
                )
                if shutdown.wait(delay):
                    break
    finally:
        for sig, previous in installed_signals:
            signal.signal(sig, previous)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    try:
        run_subscriber()
    except FatalSubscriberError as error:
        logger.critical("Subscriber stopped fatally: %s", error)
        raise SystemExit(1) from error
