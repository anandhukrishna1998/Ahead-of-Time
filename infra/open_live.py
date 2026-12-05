"""Forward a loopback port to the running Sentinel console through AWS Session Manager."""
import argparse
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import boto3


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--region", default="eu-west-3")
    parser.add_argument("--profile")
    parser.add_argument("--stack", default="sentinel-timestral")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--plugin-dir", type=Path, help="Directory containing Amazon's Session Manager plugin")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("Choose a valid local port.")
    env = os.environ.copy()
    if args.plugin_dir:
        env["PATH"] = str(args.plugin_dir.resolve(strict=True)) + os.pathsep + env["PATH"]
    if not shutil.which("session-manager-plugin", path=env["PATH"]):
        parser.error("Install the AWS Session Manager plugin or pass --plugin-dir.")
    aws_cli = shutil.which("aws")
    if not aws_cli:
        parser.error("Install the AWS CLI.")
    session = boto3.Session(profile_name=args.profile, region_name=args.region)
    stack = session.client("cloudformation").describe_stacks(StackName=args.stack)["Stacks"][0]
    target = next(o["OutputValue"] for o in stack["Outputs"] if o["OutputKey"] == "InstanceId")
    opts = ["--region", args.region]
    if args.profile:
        opts.extend(["--profile", args.profile])
    cmd = [aws_cli, *opts, "ssm", "start-session", "--target", target,
           "--document-name", "AWS-StartPortForwardingSession", "--parameters",
           json.dumps({"portNumber": ["8765"], "localPortNumber": [str(args.port)]})]
    while True:
        started = time.monotonic()
        subprocess.run(cmd, env=env)
        if time.monotonic() - started < 10:
            raise SystemExit("Port forwarding could not start. Check the AWS login and local port.")
        time.sleep(2)


if __name__ == "__main__":
    main()
