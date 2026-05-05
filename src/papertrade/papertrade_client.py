from __future__ import annotations

import base64
import json
import os
import socket
from dataclasses import dataclass
from typing import Any

import requests


@dataclass(frozen=True)
class PapertradeConfig:
    rest_base_url: str
    socket_connect_host: str
    socket_connect_port: int
    target_comp_id: str
    sender_comp_id_env: str
    username_env: str
    password_env: str
    account_env: str


class PapertradeClient:
    """Small connector wrapper.

    This is intentionally lightweight: it wires REST health checks and prepares a raw
    FIX-style socket connection. Real order entry fields depend on the user's account.
    """

    def __init__(self, cfg: PapertradeConfig):
        self.cfg = cfg

    def credentials(self) -> dict[str, str | None]:
        return {
            "sender_comp_id": os.getenv(self.cfg.sender_comp_id_env),
            "username": os.getenv(self.cfg.username_env),
            "password": os.getenv(self.cfg.password_env),
            "account": os.getenv(self.cfg.account_env),
        }

    def rest_healthcheck(self) -> dict[str, Any]:
        url = self.cfg.rest_base_url.rstrip("/")
        try:
            response = requests.get(url, timeout=10)
            return {
                "ok": response.ok,
                "status_code": response.status_code,
                "content_type": response.headers.get("content-type"),
                "url": response.url,
            }
        except requests.RequestException as exc:
            return {"ok": False, "error": str(exc), "url": url}

    def open_socket(self, timeout: float = 5.0) -> socket.socket:
        sock = socket.create_connection(
            (self.cfg.socket_connect_host, self.cfg.socket_connect_port),
            timeout=timeout,
        )
        return sock

    def build_fix_logon_message(self, heartbeat_sec: int = 30, seq_num: int = 1) -> bytes:
        creds = self.credentials()
        missing = [k for k, v in creds.items() if not v and k != "account"]
        if missing:
            raise RuntimeError(f"Missing env vars for: {', '.join(missing)}")

        fields = [
            (35, "A"),
            (34, str(seq_num)),
            (49, str(creds["sender_comp_id"])),
            (56, self.cfg.target_comp_id),
            (98, "0"),
            (108, str(heartbeat_sec)),
            (553, str(creds["username"])),
            (554, str(creds["password"])),
        ]
        body = "\x01".join(f"{tag}={value}" for tag, value in fields) + "\x01"
        head = f"8=FIX.4.4\x019={len(body)}\x01"
        checksum = sum(bytearray((head + body).encode("ascii"))) % 256
        message = f"{head}{body}10={checksum:03d}\x01"
        return message.encode("ascii")

    def export_connection_bundle(self) -> str:
        payload = {
            "rest_base_url": self.cfg.rest_base_url,
            "socket_connect_host": self.cfg.socket_connect_host,
            "socket_connect_port": self.cfg.socket_connect_port,
            "target_comp_id": self.cfg.target_comp_id,
            "env_vars": self.credentials(),
        }
        return json.dumps(payload, indent=2)
