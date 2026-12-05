#!/usr/bin/env python3
"""Smoke-test ClickHouse using origin/main's clickhouse.local.json pattern."""

from __future__ import annotations

from pathlib import Path

from sentinel.storage.client import get_client, write_json_from_env


def main() -> None:
    config = Path("clickhouse.local.json")
    if not config.exists():
        write_json_from_env(config)
        print(f"Created {config} from .env")
    print(f"Using {config} (secure TLS, port from file)")
    ch = get_client(force_new=True, config_path=config)
    print("SELECT 1 =>", ch.command("SELECT 1"))
    ch.apply_ddl()
    tables = [r[0] for r in ch.query("SHOW TABLES").result_rows]
    print("tables:", tables)


if __name__ == "__main__":
    main()
