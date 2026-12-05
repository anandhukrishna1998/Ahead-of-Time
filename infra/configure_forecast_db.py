"""Initialize the forecast table and scoped SQL login for the AWS forecast client."""
import argparse
import hashlib
import json
from pathlib import Path

import boto3

from sentinel.storage import SQL_DIR, connect_settings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--region", required=True)
    parser.add_argument("--profile")
    parser.add_argument("--stack", default="sentinel-timestral")
    parser.add_argument("--config", type=Path, default=Path("clickhouse.local.json"))
    args = parser.parse_args()
    aws = boto3.Session(profile_name=args.profile, region_name=args.region)
    stack = aws.client("cloudformation").describe_stacks(StackName=args.stack)["Stacks"][0]
    arn = next(x["OutputValue"] for x in stack["Outputs"] if x["OutputKey"] == "DatabaseSecretArn")
    store = aws.client("secretsmanager")
    previous = json.loads(store.get_secret_value(SecretId=arn)["SecretString"])
    admin = json.loads(args.config.read_text(encoding="utf-8-sig"))
    username = "sentinel_forecast_" + hashlib.sha256(arn.encode()).hexdigest()[:12]
    connection = {"username": username, "password": previous["password"],
                  "host": admin["host"], "port": int(admin.get("port", 8443))}
    if previous.get("host", admin["host"]) != admin["host"]:
        raise ValueError("The forecast secret already points to another ClickHouse service")
    digest = hashlib.sha256(connection["password"].encode()).hexdigest()
    with connect_settings(admin) as db:
        for statement in (SQL_DIR / "forecasts.sql").read_text().split(";"):
            if statement.strip():
                db.command(statement)
        db.command(f"CREATE USER IF NOT EXISTS {username} IDENTIFIED WITH sha256_hash BY '{digest}'")
        for table in ("agent_inventory", "agent_events", "dataset_releases"):
            db.command(f"GRANT SELECT ON sentinel.{table} TO {username}")
        for table in ("forecasts", "timestral_runs"):
            db.command(f"GRANT SELECT, INSERT ON sentinel.{table} TO {username}")
    with connect_settings(connection) as db:
        expected = {"INSERT ON sentinel.forecasts": 1, "SELECT ON sentinel.forecasts": 1,
                    "INSERT ON sentinel.agent_events": 0, "SELECT ON sentinel_eval.eval_truth": 0,
                    "SELECT ON sentinel_eval.scenario_splits": 0}
        for privilege, allowed in expected.items():
            if db.query("CHECK GRANT " + privilege).first_row[0] != allowed:
                raise RuntimeError("Unexpected ClickHouse forecast login grants")
    if previous != connection:
        store.put_secret_value(SecretId=arn, SecretString=json.dumps(connection))
    print(arn)


if __name__ == "__main__":
    main()
