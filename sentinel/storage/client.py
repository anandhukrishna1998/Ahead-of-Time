"""ClickHouse connectivity — Cloud-first, matching origin/main's working pattern."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Iterable, Sequence, TYPE_CHECKING

if TYPE_CHECKING:
    from clickhouse_connect.driver.client import Client

DDL_PATH = Path(__file__).with_name("init.sql")
DEFAULT_CONFIG = Path("clickhouse.local.json")


def _read_dotenv(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip("'").strip('"')
    return values


def write_json_from_env(path: Path | None = None) -> Path:
    """Materialize clickhouse.local.json from .env (gitignored). No ClickHouse import needed."""
    try:
        from dotenv import load_dotenv

        load_dotenv(Path(".env"), override=True)
    except ImportError:
        pass
    file_env = _read_dotenv(Path(".env"))
    out = path or DEFAULT_CONFIG
    host = os.environ.get("CLICKHOUSE_HOST") or file_env.get("CLICKHOUSE_HOST")
    password = os.environ.get("CLICKHOUSE_PASSWORD")
    if password is None:
        password = file_env.get("CLICKHOUSE_PASSWORD")
    if not host or password is None:
        raise ValueError("Set CLICKHOUSE_HOST and CLICKHOUSE_PASSWORD in .env first")
    cfg = {
        "host": host,
        "port": int(os.environ.get("CLICKHOUSE_PORT") or file_env.get("CLICKHOUSE_PORT", "443")),
        "username": os.environ.get("CLICKHOUSE_USER")
        or file_env.get("CLICKHOUSE_USER", "default"),
        "password": password,
        "database": os.environ.get("CLICKHOUSE_DATABASE")
        or file_env.get("CLICKHOUSE_DATABASE", "default"),
    }
    out.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    return out


def _load_json_settings(config_path: Path) -> dict[str, Any]:
    settings = json.loads(config_path.read_text(encoding="utf-8-sig"))
    if not all(settings.get(key) for key in ("host", "username", "password")):
        raise ValueError("clickhouse.local.json needs host, username and password")
    return settings


def connect_from_json(config_path: Path | None = None) -> "Client":
    """Cloud connection style (HTTPS 443, verify TLS)."""
    import clickhouse_connect

    path = config_path or DEFAULT_CONFIG
    settings = _load_json_settings(path)
    return clickhouse_connect.get_client(
        host=settings["host"],
        port=int(settings.get("port", 443)),
        secure=True,
        verify=True,
        username=settings["username"],
        password=settings["password"],
        database=settings.get("database", "default"),
        connect_timeout=15,
        send_receive_timeout=90,
    )


class ClickHouseClient:
    def __init__(self, client: "Client | None" = None, config_path: Path | None = None) -> None:
        from sentinel.config import get_settings

        self._settings = get_settings()
        self._config_path = config_path
        self._client = client or self._connect()

    def _env_kwargs(self, database: str) -> dict[str, Any]:
        s = self._settings
        cloud = ".clickhouse.cloud" in s.clickhouse_host or s.clickhouse_port in {443, 8443}
        secure = True if cloud else bool(s.clickhouse_secure)
        return {
            "host": s.clickhouse_host,
            "port": s.clickhouse_port,
            "username": s.clickhouse_user,
            "password": s.clickhouse_password or "",
            "database": database,
            "secure": secure,
            "verify": True if secure else False,
            "connect_timeout": 15,
            "send_receive_timeout": 90,
        }

    def _connect(self) -> "Client":
        import clickhouse_connect

        s = self._settings
        json_path = self._config_path or DEFAULT_CONFIG

        if json_path.exists():
            client = connect_from_json(json_path)
            try:
                client.command(f"CREATE DATABASE IF NOT EXISTS {s.clickhouse_database}")
            except Exception:
                pass
            if s.clickhouse_database and s.clickhouse_database != "default":
                settings = _load_json_settings(json_path)
                return clickhouse_connect.get_client(
                    host=settings["host"],
                    port=int(settings.get("port", 443)),
                    secure=True,
                    verify=True,
                    username=settings["username"],
                    password=settings["password"],
                    database=s.clickhouse_database,
                    connect_timeout=15,
                    send_receive_timeout=90,
                )
            return client

        bootstrap = clickhouse_connect.get_client(**self._env_kwargs("default"))
        try:
            bootstrap.command(f"CREATE DATABASE IF NOT EXISTS {s.clickhouse_database}")
        except Exception:
            pass
        return clickhouse_connect.get_client(**self._env_kwargs(s.clickhouse_database))

    @property
    def raw(self) -> "Client":
        return self._client

    def apply_ddl(self, path: Path | None = None) -> None:
        sql = (path or DDL_PATH).read_text()
        for stmt in sql.split(";"):
            cleaned = "\n".join(
                line for line in stmt.splitlines() if not line.strip().startswith("--")
            ).strip()
            if cleaned:
                self._client.command(cleaned)

    def command(self, sql: str, parameters: dict[str, Any] | None = None) -> Any:
        return self._client.command(sql, parameters=parameters)

    def query(self, sql: str, parameters: dict[str, Any] | None = None) -> Any:
        return self._client.query(sql, parameters=parameters)

    def query_df(self, sql: str, parameters: dict[str, Any] | None = None):
        return self._client.query_df(sql, parameters=parameters)

    def insert(
        self,
        table: str,
        rows: Sequence[Sequence[Any]],
        column_names: Sequence[str],
    ) -> None:
        if not rows:
            return
        self._client.insert(table, rows, column_names=list(column_names))

    def insert_dicts(self, table: str, rows: Iterable[dict[str, Any]], columns: Sequence[str]) -> None:
        materialised = [[row.get(c) for c in columns] for row in rows]
        self.insert(table, materialised, columns)


_client: ClickHouseClient | None = None


def get_client(force_new: bool = False, config_path: Path | None = None) -> ClickHouseClient:
    global _client
    if force_new or _client is None:
        _client = ClickHouseClient(config_path=config_path)
    return _client
