import math
import os

from dotenv import load_dotenv
from psycopg.conninfo import make_conninfo

load_dotenv()


def _positive_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    value = default if raw is None else int(raw)
    if value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


def _positive_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    value = default if raw is None else float(raw)
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be finite and positive")
    return value


class MQTTSettings:
    def __init__(self) -> None:
        self.broker_host = os.getenv("MQTT_BROKER_HOST", "localhost").strip()
        if not self.broker_host:
            raise ValueError("MQTT_BROKER_HOST cannot be empty")
        self.broker_port = _positive_int("MQTT_BROKER_PORT", 1883)
        if self.broker_port > 65535:
            raise ValueError("MQTT_BROKER_PORT must be <= 65535")
        self.topic = os.getenv("MQTT_TOPIC", "nexuscore/telemetry").strip()
        if not self.topic:
            raise ValueError("MQTT_TOPIC cannot be empty")
        self.client_id = os.getenv("MQTT_CLIENT_ID", "nexuscore-ingestion").strip()
        if not self.client_id:
            raise ValueError("MQTT_CLIENT_ID cannot be empty")
        self.keepalive = _positive_int("MQTT_KEEPALIVE", 60)

        default_timeout = min(10.0, float(self.keepalive))
        self.connect_timeout = _positive_float("MQTT_CONNECT_TIMEOUT", default_timeout)
        self.suback_timeout = _positive_float("MQTT_SUBACK_TIMEOUT", default_timeout)
        if self.connect_timeout > self.keepalive:
            raise ValueError("MQTT_CONNECT_TIMEOUT must be <= MQTT_KEEPALIVE")
        if self.suback_timeout > self.keepalive:
            raise ValueError("MQTT_SUBACK_TIMEOUT must be <= MQTT_KEEPALIVE")

        self.reconnect_base_delay = _positive_float("MQTT_RECONNECT_BASE_SECONDS", 1.0)
        self.reconnect_max_delay = _positive_float("MQTT_RECONNECT_MAX_SECONDS", 60.0)
        if self.reconnect_max_delay < self.reconnect_base_delay:
            raise ValueError(
                "MQTT_RECONNECT_MAX_SECONDS must be >= MQTT_RECONNECT_BASE_SECONDS"
            )


class Settings:
    database_url: str = os.getenv("DATABASE_URL") or make_conninfo(
        host="localhost",
        port=5432,
        dbname="nexuscore",
        user="nexuscore",
        password=os.getenv("POSTGRES_PASSWORD"),
    )
    db_connect_timeout: int = _positive_int("DB_CONNECT_TIMEOUT", 5)
    db_pool_timeout: float = _positive_float("DB_POOL_TIMEOUT", 5.0)
    db_lock_timeout_ms: int = _positive_int("DB_LOCK_TIMEOUT_MS", 2000)
    db_statement_timeout_ms: int = _positive_int("DB_STATEMENT_TIMEOUT_MS", 5000)


settings = Settings()
