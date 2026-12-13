import os

from dotenv import load_dotenv
from psycopg.conninfo import make_conninfo

load_dotenv()


class MQTTSettings:
    def __init__(self) -> None:
        self.broker_host = os.getenv("MQTT_BROKER_HOST", "localhost")
        self.broker_port = int(os.getenv("MQTT_BROKER_PORT", "1883"))
        self.topic = os.getenv("MQTT_TOPIC", "nexuscore/telemetry")
        self.client_id = os.getenv("MQTT_CLIENT_ID", "nexuscore-ingestion")
        self.keepalive = int(os.getenv("MQTT_KEEPALIVE", "60"))


class Settings:
    database_url: str = os.getenv("DATABASE_URL") or make_conninfo(
        host="localhost",
        port=5432,
        dbname="nexuscore",
        user="nexuscore",
        password=os.getenv("POSTGRES_PASSWORD"),
    )


settings = Settings()
