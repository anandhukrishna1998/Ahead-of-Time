"""ClickHouse helpers. Heavy imports stay lazy so `sync-config` works without deps installed."""

from __future__ import annotations

from typing import Any

__all__ = [
    "ClickHouseClient",
    "connect_from_json",
    "get_client",
    "write_json_from_env",
]


def __getattr__(name: str) -> Any:
    if name == "write_json_from_env":
        from sentinel.storage.client import write_json_from_env

        return write_json_from_env
    if name in {"ClickHouseClient", "connect_from_json", "get_client"}:
        from sentinel.storage import client as _client

        return getattr(_client, name)
    raise AttributeError(name)
