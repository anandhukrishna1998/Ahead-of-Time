"""CLI: origin/main dataset commands + MVP cloud check helpers."""

from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description="Sentinel — dataset + ClickHouse Cloud tools")
    commands = parser.add_subparsers(dest="command", required=True)

    for name in ("prepare", "load", "check", "features", "sync-config"):
        command = commands.add_parser(name)
        if name in {"prepare", "load"}:
            command.add_argument("--bundle", type=Path, default=Path("build/sentinel-dataset.zip"))
        if name in {"load", "check", "features"}:
            command.add_argument("--config", type=Path, default=Path("clickhouse.local.json"))
        if name == "features":
            command.add_argument("--dataset", required=True)
            command.add_argument("--scenario", required=True)
            command.add_argument("--cutoff", type=datetime.fromisoformat, required=True)
            command.add_argument("--minutes", type=int, default=120)

    args = parser.parse_args()

    if args.command == "sync-config":
        # Import the function module directly — avoids pulling clickhouse_connect.
        from sentinel.storage.client import write_json_from_env

        path = write_json_from_env()
        print(f"Wrote {path} from .env")
        return

    if args.command == "prepare":
        from .bundle import prepare

        print(json.dumps(prepare(args.bundle), indent=2))
        return

    if args.command == "check":
        # Lightweight path — only needs clickhouse-connect, not the dataset stack.
        from .ch_import import connect

        with connect(args.config) as client:
            print("SELECT 1 =", client.query("SELECT 1").first_row[0])
        return

    from .ch_import import connect, features, load

    with connect(args.config) as client:
        if args.command == "load":
            print(json.dumps(load(client, args.bundle), indent=2))
        else:
            result = features(client, args.dataset, args.scenario, args.cutoff, args.minutes)
            for row in result.named_results():
                print(json.dumps(row, default=str))


if __name__ == "__main__":
    main()
