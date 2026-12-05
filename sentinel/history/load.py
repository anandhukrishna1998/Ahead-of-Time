"""Load the clean parquet files into ClickHouse and build the target series.

    # ClickHouse Cloud, using the shared clickhouse.local.json connection file
    python -m sentinel.history.load

    # Local test with embedded ClickHouse (chDB), no server or credentials needed
    python -m sentinel.history.load --local

Re-running is safe: the raw tables are truncated before loading.
"""

import argparse
import re
from pathlib import Path

import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parents[2]
CLEAN = ROOT / "data" / "clean"
HERE = Path(__file__).resolve().parent
DB = "agentlogs"
# ClickHouse table -> clean parquet file written by prepare.py
TABLES = {"sessions": "agentlogs_sessions", "tool_calls": "agentlogs_tool_calls"}
BATCH_ROWS = 100_000


def statements(path: Path) -> list[str]:
    text = "\n".join(l for l in path.read_text().splitlines() if not l.strip().startswith("--"))
    return [s.strip() for s in re.split(r";\s*(?:\n|$)", text) if s.strip()]


def read_env(path: Path) -> dict[str, str]:
    """Parse simple KEY=VALUE lines from a .env file."""
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
    return values


class Cloud:
    def __init__(self, config: Path) -> None:
        if config.exists():
            from sentinel.storage import connect

            self.client = connect(config)
            return
        env_path = ROOT / ".env"
        if not env_path.exists():
            raise SystemExit(f"No ClickHouse credentials: create {config.name} or .env")
        import clickhouse_connect

        env = read_env(env_path)
        host = env["CLICKHOUSE_HOST"].removeprefix("https://").removeprefix("http://").split("/")[0].split(":")[0]
        port = int(env.get("CLICKHOUSE_PORT") or 8443)
        # Some networks (e.g. venue Wi-Fi) block 8443; ClickHouse Cloud also serves HTTPS on 443.
        for attempt in dict.fromkeys([port, 443]):
            try:
                self.client = clickhouse_connect.get_client(
                    host=host, port=attempt, secure=True, verify=True,
                    username=env.get("CLICKHOUSE_USER") or "default", password=env["CLICKHOUSE_PASSWORD"],
                    connect_timeout=15, send_receive_timeout=300,
                )
                print(f"Connected to ClickHouse Cloud on port {attempt}")
                return
            except clickhouse_connect.driver.exceptions.OperationalError:
                print(f"Port {attempt} unreachable, trying next ...")
        raise SystemExit("Could not reach ClickHouse Cloud on any port")

    def run(self, sql: str) -> None:
        self.client.command(sql)

    def query(self, sql: str):
        return self.client.query(sql).result_rows

    def load(self, table: str, path: Path) -> None:
        import pyarrow as pa

        pf = pq.ParquetFile(path)
        for i, batch in enumerate(pf.iter_batches(batch_size=BATCH_ROWS)):
            self.client.insert_arrow(table, pa.Table.from_batches([batch]), database=DB)
            print(f"  {table}: batch {i + 1} ({batch.num_rows:,} rows)")


class Local:
    def __init__(self) -> None:
        from chdb import session

        self.s = session.Session(str(ROOT / "data" / "chdb"))

    def run(self, sql: str) -> None:
        self.s.query(sql)

    def query(self, sql: str):
        out = self.s.query(sql, "TabSeparated").bytes().decode().strip()
        return [line.split("\t") for line in out.splitlines()]

    def load(self, table: str, path: Path) -> None:
        cols = ", ".join(pq.read_schema(path).names)
        self.s.query(f"INSERT INTO {DB}.{table} ({cols}) SELECT {cols} FROM file('{path}', Parquet)")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--local", action="store_true", help="use embedded chDB instead of ClickHouse Cloud")
    ap.add_argument("--config", type=Path, default=ROOT / "clickhouse.local.json")
    args = ap.parse_args()
    db = Local() if args.local else Cloud(args.config)

    print("Creating schema ...")
    for sql in statements(HERE / "schema.sql"):
        db.run(sql)

    for table in TABLES:
        path = CLEAN / f"{TABLES[table]}.parquet"
        if not path.exists():
            raise SystemExit(f"{path} missing: run python -m sentinel.history.prepare first")
        print(f"Loading {table} ...")
        db.run(f"TRUNCATE TABLE {DB}.{table}")
        db.load(table, path)

    print("Building target series ...")
    for sql in statements(HERE / "features.sql"):
        db.run(sql)

    for table in [*TABLES, "forecast_input"]:
        n = db.query(f"SELECT count() FROM {DB}.{table}")[0][0]
        print(f"  {DB}.{table}: {int(n):,} rows")


if __name__ == "__main__":
    main()
