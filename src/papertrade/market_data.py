from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class MarketDataConfig:
    bootstrap_servers_env: str
    username_env: str
    password_env: str
    env_id_env: str
    redis_host_env: str
    redis_port_env: str
    redis_password_env: str


class MarketDataConnector:
    def __init__(self, cfg: MarketDataConfig):
        self.cfg = cfg

    def env_snapshot(self) -> dict[str, Any]:
        return {
            "kafka_bootstrap_servers": os.getenv(self.cfg.bootstrap_servers_env),
            "kafka_username": os.getenv(self.cfg.username_env),
            "kafka_password": os.getenv(self.cfg.password_env),
            "paperbroker_env_id": os.getenv(self.cfg.env_id_env),
            "redis_host": os.getenv(self.cfg.redis_host_env),
            "redis_port": os.getenv(self.cfg.redis_port_env),
            "redis_password": os.getenv(self.cfg.redis_password_env),
        }

    def validate(self) -> list[str]:
        snap = self.env_snapshot()
        return [key for key, value in snap.items() if not value]

    def dump(self) -> str:
        return json.dumps(self.env_snapshot(), indent=2)
