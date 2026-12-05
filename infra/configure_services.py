"""Provision the AWS worker's secret and scoped ClickHouse database login."""
import argparse
import hashlib
import json
import re
import secrets
import time
from pathlib import Path
from urllib.parse import urlsplit

import boto3
from dotenv import dotenv_values

from sentinel.storage import connect_settings


KEY_FIELDS = ("MISTRAL_API_KEY", "LANGFUSE_BASE_URL", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY")
SECRET_NAME = "sentinel/integrations"


def provision(store, admin, keys):
    base = urlsplit(keys["LANGFUSE_BASE_URL"])
    if base.scheme != "https" or not base.hostname or base.username or base.password or base.query or base.fragment:
        raise ValueError("Set LANGFUSE_BASE_URL to the HTTPS project origin")
    try:
        meta = store.describe_secret(SecretId=SECRET_NAME)
    except store.exceptions.ResourceNotFoundException:
        initial = dict(keys, CLICKHOUSE_HOST=admin["host"], CLICKHOUSE_PORT=str(admin.get("port", 8443)),
                       CLICKHOUSE_USERNAME="sentinel_reader_" + secrets.token_hex(6),
                       CLICKHOUSE_PASSWORD=secrets.token_urlsafe(36))
        try:
            store.create_secret(Name=SECRET_NAME, SecretString=json.dumps(initial),
                                Tags=[{"Key": "Application", "Value": "SentinelIntegrations"}])
        except store.exceptions.ResourceExistsException:
            pass
        meta = store.describe_secret(SecretId=SECRET_NAME)
    if {"Key": "Application", "Value": "SentinelIntegrations"} not in meta.get("Tags", []):
        raise RuntimeError("The chosen secret name is already in use by another application")
    for attempt in range(6):
        try:
            old = json.loads(store.get_secret_value(SecretId=meta["ARN"])["SecretString"])
            break
        except store.exceptions.ResourceNotFoundException:
            if attempt == 5:
                raise
            time.sleep(2)
    username = old["CLICKHOUSE_USERNAME"]
    if not re.fullmatch(r"sentinel_reader_[0-9a-f]{12}", username) or admin["host"] != old["CLICKHOUSE_HOST"]:
        raise ValueError("The existing secret belongs to a different ClickHouse connection")
    password = old["CLICKHOUSE_PASSWORD"]
    digest = hashlib.sha256(password.encode()).hexdigest()
    with connect_settings(admin) as db:
        db.command(f"CREATE USER IF NOT EXISTS {username} IDENTIFIED WITH sha256_hash BY '{digest}'")
        for table in ("agent_events", "agent_inventory", "dataset_releases"):
            db.command(f"GRANT SELECT ON sentinel.{table} TO {username}")
    reader = dict(admin, username=username, password=password)
    with connect_settings(reader) as db:
        checks = {"SELECT ON sentinel.agent_events": 1, "INSERT ON sentinel.agent_events": 0,
                  "SELECT ON sentinel_eval.eval_truth": 0, "SELECT ON sentinel_eval.scenario_splits": 0}
        for access, expected in checks.items():
            if db.query("CHECK GRANT " + access).first_row[0] != expected:
                raise RuntimeError("The worker's database permissions failed verification")
    updated = dict(old, **keys, CLICKHOUSE_PORT=str(admin.get("port", 8443)))
    if updated != old:
        store.put_secret_value(SecretId=meta["ARN"], SecretString=json.dumps(updated))
    return meta["ARN"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--region", required=True)
    parser.add_argument("--profile")
    parser.add_argument("--env-file", type=Path, default=Path("key.env"))
    parser.add_argument("--config", type=Path, default=Path("clickhouse.local.json"))
    args = parser.parse_args()
    config = dotenv_values(args.env_file, encoding="utf-8-sig", interpolate=False)
    if not all(config.get(key) for key in KEY_FIELDS):
        raise ValueError("The env file needs the Mistral and Langfuse connection fields")
    store = boto3.Session(profile_name=args.profile, region_name=args.region).client("secretsmanager")
    print(provision(store, json.loads(args.config.read_text(encoding="utf-8-sig")),
                    {key: config[key] for key in KEY_FIELDS}))


if __name__ == "__main__":
    main()
