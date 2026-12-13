import os

from dotenv import load_dotenv

load_dotenv()


class MQTTSettings:
    def __init__(self) -> None:
        self.broker_host = os.getenv("MQTT_BROKER_HOST", "localhost")
        self.broker_port = int(os.getenv("MQTT_BROKER_PORT", "1883"))
        self.topic = os.getenv("MQTT_TOPIC", "nexuscore/telemetry")
        self.client_id = os.getenv("MQTT_CLIENT_ID", "nexuscore-ingestion")
        self.keepalive = int(os.getenv("MQTT_KEEPALIVE", "60"))


class Settings:
    database_url: str = os.getenv(
        "DATABASE_URL",
        "postgresql://nexuscore:nexuscore_dev_password@localhost:5432/nexuscore",
    )


settings = Settings()