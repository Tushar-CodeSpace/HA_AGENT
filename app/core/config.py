from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


BASE_DIR = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    """Runtime configuration loaded from environment variables and .env."""

    SELF_NODE_IP: str = ""
    OTHER_NODE_IP: str = ""
    ARBITOR_NODE_IP: str = ""
    PING_INTERVAL: int = 5
    PING_FAILURE_THRESHOLD: int = 3
    DB_FAILURE_THRESHOLD: int = 3
    FAILOVER_COOLDOWN_SECONDS: int = 30
    VIP_ADDRESS: str = ""

    WEB_SERVER_HOST: str = "0.0.0.0"
    WEB_SERVER_PORT: int = 8000
    PRIMARY_AGENT_URL: str = ""

    MONGO_URI: str = "mongodb://localhost:27017"
    MONGO_TIMEOUT_MS: int = 1000
    MONGO_USERNAME: str = "nido"
    MONGO_PASSWORD: str = "nido@123"
    MONGO_AUTH_SOURCE: str = "admin"
    MONGO_REPLICA_SET_NAME: str = "rs0"
    MONGO_PORT: int = 27017
    ARBITOR_PORT: int = 27018

    MONGO_CONTAINER_NAME: str = "mongo"
    MONGO_COMPOSE_FILE: str = "mongo.yml"
    ARBITOR_CONTAINER_NAME: str = "arbitor"
    ARBITOR_COMPOSE_FILE: str = "arbitor.yml"

    KEEPALIVED_SERVICE_NAME: str = "keepalived"
    KEEPALIVED_USE_SUDO: bool | None = None

    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


settings = Settings()
