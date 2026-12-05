"""Provision the live EC2 service's dedicated Langfuse project credentials."""
import argparse
import json
from pathlib import Path

import boto3

from sentinel.risk_observability import LangfuseTransport


SECRET = "sentinel/live/langfuse"
FIELDS = ("LANGFUSE_BASE_URL", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY")
OWNER = {"Key": "Application", "Value": "SentinelLive"}


def provision(store, role_arn, source):
    config = {name: source.get(name) for name in FIELDS}
    LangfuseTransport(config)  # Apply the same origin and field checks as the service.
    try:
        meta = store.describe_secret(SecretId=SECRET)
    except store.exceptions.ResourceNotFoundException:
        try:
            store.create_secret(Name=SECRET, SecretString=json.dumps(config), Tags=[OWNER])
        except store.exceptions.ResourceExistsException:
            pass
        meta = store.describe_secret(SecretId=SECRET)
    if OWNER not in meta.get("Tags", []):
        raise RuntimeError("The Langfuse secret name is already in use by another application")
    arn = meta["ARN"]
    policy = {"Version": "2012-10-17", "Statement": [{
        "Sid": "SentinelLiveRiskObservability", "Effect": "Allow",
        "Principal": {"AWS": role_arn}, "Action": "secretsmanager:GetSecretValue", "Resource": arn,
    }]}
    current_policy = store.get_resource_policy(SecretId=arn).get("ResourcePolicy")
    if current_policy and json.loads(current_policy) != policy:
        raise RuntimeError("The Langfuse secret already has a different access policy")
    current = json.loads(store.get_secret_value(SecretId=arn)["SecretString"])
    if set(current) != set(FIELDS):
        raise RuntimeError("The destination secret contains unexpected fields")
    if current != config:
        store.put_secret_value(SecretId=arn, SecretString=json.dumps(config))
    if not current_policy:
        store.put_resource_policy(SecretId=arn, ResourcePolicy=json.dumps(policy), BlockPublicPolicy=True)
    applied = json.loads(store.get_resource_policy(SecretId=arn)["ResourcePolicy"])
    if applied != policy or json.loads(store.get_secret_value(SecretId=arn)["SecretString"]) != config:
        raise RuntimeError("Could not verify the live observability secret and access policy")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--region", default="eu-west-3")
    parser.add_argument("--profile")
    parser.add_argument("--stack", default="sentinel-timestral")
    parser.add_argument("--env-file", type=Path, help="Read Langfuse fields from this file instead of sentinel/integrations")
    args = parser.parse_args()
    aws = boto3.Session(profile_name=args.profile, region_name=args.region)
    role = aws.client("cloudformation").describe_stack_resource(
        StackName=args.stack, LogicalResourceId="HostRole")["StackResourceDetail"]
    if role["ResourceType"] != "AWS::IAM::Role":
        raise RuntimeError("The Timestral host role was not found")
    role_arn = aws.client("iam").get_role(RoleName=role["PhysicalResourceId"])["Role"]["Arn"]
    store = aws.client("secretsmanager")
    if args.env_file:
        from dotenv import dotenv_values

        source = dotenv_values(args.env_file, encoding="utf-8-sig", interpolate=False)
    else:
        source = json.loads(store.get_secret_value(SecretId="sentinel/integrations")["SecretString"])
    provision(store, role_arn, source)
    print("Verified the dedicated Langfuse secret and the Timestral EC2 role's scoped access.")


if __name__ == "__main__":
    main()
