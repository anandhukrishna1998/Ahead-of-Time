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
TABLES = ["agentlogs_sessions", "agentlogs_tool_calls"]
BATCH_ROWS = 100_000


def statements(path: Path) -> list[str]:
    text = "\n".join(l for l in path.read_text().splitlines() if not l.strip().startswith("--"))
    return [s.strip() for s in re.split(r";\s*(?:\n|$)", text) if s.strip()]


class Cloud:
    def __init__(self, config: Path) -> None:
        from sentinel.storage import connect

        self.client = connect(config)

    def run(self, sql: str) -> None:
        self.client.command(sql)

    def query(self, sql: str):
        return self.client.query(sql).result_rows

    def load(self, table: str, path: Path) -> None:
        import pyarrow as pa

        pf = pq.ParquetFile(path)
        for i, batch in enumerate(pf.iter_batches(batch_size=BATCH_ROWS)):
            self.client.insert_arrow(table, pa.Table.from_batches([batch]), database="sentinel")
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
        self.s.query(f"INSERT INTO sentinel.{table} ({cols}) SELECT {cols} FROM file('{path}', Parquet)")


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
        path = CLEAN / f"{table}.parquet"
        if not path.exists():
            raise SystemExit(f"{path} missing: run python -m sentinel.history.prepare first")
        print(f"Loading {table} ...")
        db.run(f"TRUNCATE TABLE sentinel.{table}")
        db.load(table, path)

    print("Building target series ...")
    for sql in statements(HERE / "features.sql"):
        db.run(sql)

    for table in TABLES + ["sessions_hourly", "tool_calls_daily"]:
        n = db.query(f"SELECT count() FROM sentinel.{table}")[0][0]
        print(f"  sentinel.{table}: {int(n):,} rows")


if __name__ == "__main__":
    main()
