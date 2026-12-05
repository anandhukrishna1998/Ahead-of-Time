"""Install the current committed model service on the stack's dedicated EC2 instance."""
import argparse
import re
import shlex
import subprocess
import tempfile
import time
from pathlib import Path

import boto3


ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--region", required=True)
    parser.add_argument("--profile")
    parser.add_argument("--stack", default="sentinel-timestral")
    args = parser.parse_args()
    aws = boto3.Session(profile_name=args.profile, region_name=args.region)
    stack = aws.client("cloudformation").describe_stacks(StackName=args.stack)["Stacks"][0]
    params = {p["ParameterKey"]: p["ParameterValue"] for p in stack["Parameters"]}
    outputs = {o["OutputKey"]: o["OutputValue"] for o in stack["Outputs"]}
    bucket, host = params["ArtifactBucket"], outputs["InstanceId"]
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    if not re.fullmatch("[0-9a-f]{40}", revision):
        raise ValueError("Invalid source revision")
    with tempfile.TemporaryDirectory() as work:
        archive = Path(work) / "source.zip"
        subprocess.run(["git", "archive", "--format=zip", f"--output={archive}", revision], cwd=ROOT, check=True)
        aws.client("s3").upload_file(str(archive), bucket, f"source/{revision}.zip")
    ssm = aws.client("ssm")
    for _ in range(60):
        nodes = ssm.describe_instance_information(Filters=[{"Key": "InstanceIds", "Values": [host]}])
        if any(n["PingStatus"] == "Online" for n in nodes["InstanceInformationList"]):
            break
        time.sleep(5)
    else:
        raise RuntimeError("The EC2 instance has not registered with Systems Manager")
    dest = f"/opt/sentinel-timestral/releases/{revision}"
    uri = shlex.quote(f"s3://{bucket}/source/{revision}.zip")
    commands = [
        "set -eu", f"install -d {dest}", f"cd {dest}",
        f"aws s3 cp {uri} source.zip --only-show-errors --region {shlex.quote(args.region)}",
        "python3 -m zipfile -e source.zip .",
        f"bash infra/install_timestral.sh {shlex.quote(bucket)} {shlex.quote(args.region)}",
    ]
    command = ssm.send_command(InstanceIds=[host], DocumentName="AWS-RunShellScript",
                               Comment="Install and verify Sentinel Timestral",
                               Parameters={"commands": commands, "executionTimeout": ["1200"]})["Command"]["CommandId"]
    print(f"Installing {revision[:10]} on {host} (SSM command {command})", flush=True)
    while True:
        try:
            result = ssm.get_command_invocation(CommandId=command, InstanceId=host)
        except ssm.exceptions.InvocationDoesNotExist:
            time.sleep(4)
            continue
        if result["Status"] == "Success":
            print(result["StandardOutputContent"][-600:])
            return
        if result["Status"] not in {"Pending", "InProgress", "Delayed"}:
            raise RuntimeError(f"{result['Status']}: {result['StandardErrorContent'][-2200:]}")
        time.sleep(7)


if __name__ == "__main__":
    main()
