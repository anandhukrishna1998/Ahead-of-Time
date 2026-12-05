import argparse
import json
from datetime import datetime
from pathlib import Path

from .bundle import prepare
from .storage import connect, features, load


def main():
    parser = argparse.ArgumentParser(description="Prepare and load Sentinel telemetry")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("prepare", "load", "check", "features"):
        command = commands.add_parser(name)
        if name in {"prepare", "load"}:
            command.add_argument("--bundle", type=Path, default=Path("build/sentinel-dataset.zip"))
        if name == "prepare":
            command.add_argument("--calibration", type=Path, default=None,
                                 help="replay profile JSON, e.g. sentinel/history/calibration.json")
        if name != "prepare":
            command.add_argument("--config", type=Path, default=Path("clickhouse.local.json"))
        if name == "features":
            command.add_argument("--dataset", required=True)
            command.add_argument("--scenario", required=True)
            command.add_argument("--cutoff", type=datetime.fromisoformat, required=True)
            command.add_argument("--minutes", type=int, default=120)
    args = parser.parse_args()
    if args.command == "prepare":
        print(json.dumps(prepare(args.bundle, args.calibration), indent=2))
        return
    with connect(args.config) as client:
        if args.command == "check":
            print("SELECT 1 =", client.query("SELECT 1").first_row[0])
        elif args.command == "load":
            print(json.dumps(load(client, args.bundle), indent=2))
        else:
            result = features(client, args.dataset, args.scenario, args.cutoff, args.minutes)
            for row in result.named_results():
                print(json.dumps(row, default=str))


if __name__ == "__main__":
    main()
