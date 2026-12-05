"""Install the live operator console on the existing Timestral EC2 instance using SSM."""
import argparse
import base64
import hashlib
import io
from ipaddress import IPv4Address
from pathlib import Path
import re
import shlex
import subprocess
import time
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import boto3
from botocore.exceptions import ClientError


ROOT = Path(__file__).resolve().parents[1]
SOURCE_FILES = (
    "sentinel/__init__.py", "sentinel/live.py", "sentinel/live_agents.py",
    "sentinel/live_store.py", "sentinel/live_decisions.py", "sentinel/forecast.py",
    "sentinel/storage.py", "sentinel/model.py", "sentinel/timestral_contract.py",
    "sentinel/agent_risk.py", "sentinel/risk_timestral.py", "sentinel/risk_observability.py",
    "sentinel/local_timestral.py",
    "sentinel/surge/__init__.py", "sentinel/surge/dashboard.py", "sentinel/surge/data.py",
    "dashboard/index.html", "dashboard/live.js", "dashboard/live.css", "dashboard/agent-graph.js", "dashboard/explorer.js",
    "dashboard/risk.js", "dashboard/surge-widget.js", "dashboard/surge-widget.css",
    "data/experiments/covariates_series.json", "data/experiments/covariates_series48.json",
    "infra/install_live.sh",
)


def build_source(dashboard_revision=None):
    if dashboard_revision and not re.fullmatch(r"[a-f0-9]{40}", dashboard_revision):
        raise ValueError("Provide the full commit SHA for the published dashboard assets")
    stream = io.BytesIO()
    with ZipFile(stream, "w") as archive:
        for name in SOURCE_FILES:
            path = ROOT / name
            if path.resolve() != path or not path.is_file():
                raise ValueError(f"Missing or redirected live release input: {name}")
            entry = ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            entry.external_attr = 0o644 << 16
            if dashboard_revision and name.startswith("dashboard/"):
                data = subprocess.check_output(["git", "show", f"{dashboard_revision}:{name}"], cwd=ROOT)
            else:
                data = path.read_bytes()
            archive.writestr(entry, data.replace(b"\r\n", b"\n"), compress_type=ZIP_DEFLATED)
    return stream.getvalue()


def upload(s3, bucket, name, data):
    digest = hashlib.sha256(data).digest()
    key = f"source/live/{digest.hex()}/{name}"
    for attempt in range(3):
        try:
            s3.put_object(Bucket=bucket, Key=key, Body=data, IfNoneMatch="*",
                          ChecksumSHA256=base64.b64encode(digest).decode())
            break
        except ClientError as error:
            code = error.response["ResponseMetadata"]["HTTPStatusCode"]
            if code == 412:
                break
            if code != 409 or attempt == 2:
                raise
            time.sleep(2)
    return key, digest.hex()


def install_commands(bucket, code_key, code_hash, dataset_key, dataset_hash, region, private_ip):
    release = hashlib.sha256(f"{code_hash}:{dataset_hash}".encode()).hexdigest()
    code = shlex.quote(f"s3://{bucket}/{code_key}")
    dataset = shlex.quote(f"s3://{bucket}/{dataset_key}")
    region_arg = shlex.quote(region)
    # AWS-RunShellScript uses sh. Stage and verify both artifacts on the same filesystem
    # before publishing the root-owned release. flock serializes concurrent installations.
    commands = [
        "set -eu", "umask 022", "base=/opt/sentinel-live",
        'install -d -m 0755 "$base/releases"',
        'exec 9>"$base/deploy.lock"', "flock -w 180 9",
        f'dest="$base/releases/{release}"',
        'stage=$(mktemp -d "$base/.download.XXXXXX")',
        """trap 'rm -rf -- "$stage"' EXIT""",
        'if [ ! -d "$dest" ]; then',
        '  install -d -m 0755 "$stage/tree/build"',
        f'  aws s3 cp {code} "$stage/code.zip" --region {region_arg} --only-show-errors',
        f'  aws s3 cp {dataset} "$stage/tree/build/sentinel-dataset.zip" --region {region_arg} --only-show-errors',
        f'  echo "{code_hash}  $stage/code.zip" | sha256sum --check --status',
        f'  echo "{dataset_hash}  $stage/tree/build/sentinel-dataset.zip" | sha256sum --check --status',
        '  python3 -m zipfile -e "$stage/code.zip" "$stage/tree"',
        '  chmod 0755 "$stage/tree"',
        '  mv -T "$stage/tree" "$dest"',
        'fi', 'cd "$dest"', f'bash infra/install_live.sh {region_arg} {IPv4Address(private_ip)}',
    ]
    return release, commands


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--region", required=True)
    parser.add_argument("--profile")
    parser.add_argument("--stack", default="sentinel-timestral")
    parser.add_argument("--dashboard-revision", help="Keep the dashboard assets from this commit for a backend-only release")
    args = parser.parse_args()
    source = build_source(args.dashboard_revision)
    bundle = ROOT / "build/sentinel-dataset.zip"
    if bundle.resolve() != bundle or not bundle.is_file():
        raise ValueError("Provide the prepared dataset at build/sentinel-dataset.zip")
    aws = boto3.Session(profile_name=args.profile, region_name=args.region)
    stack = aws.client("cloudformation").describe_stacks(StackName=args.stack)["Stacks"][0]
    bucket = next(p["ParameterValue"] for p in stack["Parameters"] if p["ParameterKey"] == "ArtifactBucket")
    host = next(o["OutputValue"] for o in stack["Outputs"] if o["OutputKey"] == "InstanceId")
    private_ip = next(o["OutputValue"] for o in stack["Outputs"] if o["OutputKey"] == "PrivateIp")
    ssm = aws.client("ssm")
    for _ in range(36):
        info = ssm.describe_instance_information(Filters=[{"Key": "InstanceIds", "Values": [host]}])
        if any(n["PingStatus"] == "Online" for n in info["InstanceInformationList"]):
            break
        time.sleep(5)
    else:
        raise RuntimeError("The existing EC2 instance is offline in Systems Manager")
    s3 = aws.client("s3")
    code_key, code_hash = upload(s3, bucket, "console.zip", source)
    dataset_key, dataset_hash = upload(s3, bucket, "dataset.zip", bundle.read_bytes())
    release, commands = install_commands(bucket, code_key, code_hash, dataset_key, dataset_hash, args.region, private_ip)
    command = ssm.send_command(InstanceIds=[host], DocumentName="AWS-RunShellScript",
                               Comment="Install and verify Sentinel live operator console", TimeoutSeconds=120,
                               Parameters={"commands": commands, "executionTimeout": ["900"]})["Command"]["CommandId"]
    print(f"Installing live release {release[:12]} on {host} (SSM command {command})", flush=True)
    deadline = time.monotonic() + 1040
    while time.monotonic() < deadline:
        try:
            result = ssm.get_command_invocation(CommandId=command, InstanceId=host)
        except ssm.exceptions.InvocationDoesNotExist:
            time.sleep(4)
            continue
        status = result["Status"]
        if status == "Success":
            print(f"Verified the live service on {host} at 127.0.0.1:8765")
            return
        if status not in {"Pending", "InProgress", "Delayed"}:
            raise RuntimeError(f"SSM install {status}: {result.get('StandardErrorContent', '')[-1200:]}")
        time.sleep(5)
    raise TimeoutError(f"Time limit waiting for SSM command {command}")


if __name__ == "__main__":
    main()
