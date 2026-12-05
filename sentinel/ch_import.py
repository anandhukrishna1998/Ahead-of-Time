"""Dataset bundle loader from origin/main (ClickHouse Cloud HTTPS client)."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import clickhouse_connect

from .bundle import read_bundle
from .model import TABLES

SQL_DIR = Path(__file__).with_name("sql")
DATE_FIELDS = {
    "event_ts",
    "ingested_at",
    "active_from",
    "active_until",
    "starts_at",
    "ends_at",
}
BATCH_SIZE = 5000


def connect(config_path: Path):
    """Working Cloud connection — verified TLS on 443."""
    settings = json.loads(Path(config_path).read_text(encoding="utf-8-sig"))
    if not all(settings.get(key) for key in ("host", "username", "password")):
        raise ValueError("The local ClickHouse connection needs host, username and password")
    return clickhouse_connect.get_client(
        host=settings["host"],
        port=int(settings.get("port", 443)),
        secure=True,
        verify=True,
        username=settings["username"],
        password=settings["password"],
        database="default",
        connect_timeout=15,
        send_receive_timeout=90,
    )


def load(client, path):
    manifest, tables = read_bundle(path)
    dataset = manifest["dataset_id"]
    for sql in (SQL_DIR / "schema.sql").read_text().split(";"):
        if sql.strip():
            client.command(sql)
    params = {"dataset": dataset}
    for name, namespace in TABLES.items():
        target = f"{namespace}.{name}"
        rows = tables[name]
        count_sql = f"SELECT count() FROM {target} FINAL WHERE dataset_id = {{dataset:String}}"
        count = client.query(count_sql, parameters=params).first_row[0]
        if count != len(rows):
            columns = list(rows[0]) if rows else []
            for start in range(0, len(rows), BATCH_SIZE):
                block = [
                    [
                        dataset,
                        *(
                            datetime.fromisoformat(row[c])
                            if c in DATE_FIELDS and row[c] is not None
                            else row[c]
                            for c in columns
                        ),
                    ]
                    for row in rows[start : start + BATCH_SIZE]
                ]
                client.insert(target, block, column_names=["dataset_id", *columns])
            count = client.query(count_sql, parameters=params).first_row[0]
        if count != len(rows):
            raise RuntimeError(f"{target} verification failed: expected {len(rows)}, found {count}")
    client.insert(
        "sentinel.dataset_releases",
        [[dataset, len(tables["agent_events"])]],
        column_names=["dataset_id", "event_rows"],
    )
    return manifest


def features(client, dataset, scenario, cutoff, minutes):
    if cutoff.tzinfo is None or cutoff.second or cutoff.microsecond:
        raise ValueError("Use a timezone-aware cutoff aligned to a full minute")
    if not 1 <= minutes <= 1440:
        raise ValueError("Lookback must be between 1 and 1440 minutes")
    return client.query(
        (SQL_DIR / "features_1m.sql").read_text(),
        parameters={
            "dataset": dataset,
            "scenario": scenario,
            "cutoff_ms": int(cutoff.timestamp()) * 1000,
            "minutes": minutes,
        },
    )
