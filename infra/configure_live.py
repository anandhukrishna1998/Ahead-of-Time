"""Provision the live console's ClickHouse writer and grant its EC2 role access."""
import argparse
import hashlib
import json
import re
import secrets
from pathlib import Path

import boto3

from sentinel.storage import SQL_DIR, connect_settings


SECRET = "sentinel/live/clickhouse"
OWNER = {"Key": "Application", "Value": "SentinelLive"}
SURGE_READS = (
    "SELECT(series_id, ts, sessions, split) ON agentlogs.forecast_input",
    "SELECT(created_at, model_family) ON agentlogs.sessions",
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--region", default="eu-west-3")
    parser.add_argument("--profile")
    parser.add_argument("--stack", default="sentinel-timestral")
    parser.add_argument("--config", type=Path, default=Path("clickhouse.local.json"))
    args = parser.parse_args()
    aws = boto3.Session(profile_name=args.profile, region_name=args.region)
    role_name = aws.client("cloudformation").describe_stack_resource(
        StackName=args.stack, LogicalResourceId="HostRole")["StackResourceDetail"]["PhysicalResourceId"]
    role_arn = aws.client("iam").get_role(RoleName=role_name)["Role"]["Arn"]
    store = aws.client("secretsmanager")
    admin = json.loads(args.config.read_text(encoding="utf-8-sig"))
    try:
        meta = store.describe_secret(SecretId=SECRET)
    except store.exceptions.ResourceNotFoundException:
        conn = {"host": admin["host"], "port": int(admin.get("port", 8443)),
                "username": "sentinel_live_" + secrets.token_hex(6), "password": secrets.token_urlsafe(36)}
        try:
            store.create_secret(Name=SECRET, SecretString=json.dumps(conn), Tags=[OWNER])
        except store.exceptions.ResourceExistsException:
            pass
        meta = store.describe_secret(SecretId=SECRET)
    if OWNER not in meta.get("Tags", []):
        raise ValueError("The live secret name belongs to another application")
    conn = json.loads(store.get_secret_value(SecretId=meta["ARN"])["SecretString"])
    username = conn["username"]
    if not re.fullmatch(r"sentinel_live_[0-9a-f]{12}", username) or admin["host"] != conn["host"]:
        raise ValueError("Unexpected live database identity")
    digest = hashlib.sha256(conn["password"].encode()).hexdigest()
    with connect_settings(admin) as db:
        db.command((SQL_DIR / "live.sql").read_text().strip().rstrip(";"))
        db.command(f"CREATE USER IF NOT EXISTS {username} IDENTIFIED WITH sha256_hash BY '{digest}'")
        for table in ("live_records", "forecasts"):
            db.command(f"GRANT SELECT, INSERT ON sentinel.{table} TO {username}")
        for grant in SURGE_READS:
            db.command(f"GRANT {grant} TO {username}")
    with connect_settings(conn) as client:
        for grant, expected in (("INSERT ON sentinel.live_records", 1), ("INSERT ON sentinel.forecasts", 1),
                                *((grant, 1) for grant in SURGE_READS),
                                ("SELECT(session_id) ON agentlogs.sessions", 0),
                                ("SELECT ON sentinel_eval.eval_truth", 0), ("INSERT ON sentinel.agent_events", 0)):
            if client.query("CHECK GRANT " + grant).first_row[0] != expected:
                raise RuntimeError("Unexpected live database privilege")
    policy = {"Version": "2012-10-17", "Statement": [{"Sid": "SentinelLiveModelHost", "Effect": "Allow",
              "Principal": {"AWS": role_arn}, "Action": "secretsmanager:GetSecretValue", "Resource": meta["ARN"]}]}
    old_policy = store.get_resource_policy(SecretId=meta["ARN"]).get("ResourcePolicy")
    if old_policy and json.loads(old_policy) != policy:
        raise RuntimeError("The live secret already has a different access policy")
    if not old_policy:
        store.put_resource_policy(SecretId=meta["ARN"], ResourcePolicy=json.dumps(policy), BlockPublicPolicy=True)
    print("Verified live ClickHouse writer and scoped EC2 secret access.")


if __name__ == "__main__":
    main()
