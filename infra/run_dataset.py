"""Publish committed source to the private bucket and run one Fargate task."""
import argparse
import json
import subprocess
import tempfile
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--region", required=True)
    parser.add_argument("--profile")
    parser.add_argument("--stack", default="sentinel-ingestion")
    args = parser.parse_args()
    options = ["--region", args.region, "--no-cli-pager", "--output", "json"]
    if args.profile:
        options.extend(["--profile", args.profile])

    def aws(*command):
        data = subprocess.check_output(["aws", *command, *options], cwd=ROOT, text=True)
        return json.loads(data) if data.strip() else None

    stack = aws("cloudformation", "describe-stacks", "--stack-name", args.stack)["Stacks"][0]
    outputs = {o["OutputKey"]: o["OutputValue"] for o in stack["Outputs"]}
    bucket = outputs["DatasetBucket"]
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    with tempfile.TemporaryDirectory() as work:
        archive = Path(work) / "source.zip"
        subprocess.run(["git", "archive", "--format=zip", f"--output={archive}", revision], cwd=ROOT, check=True)
        aws("s3", "cp", str(archive), f"s3://{bucket}/source/{revision}.zip", "--only-show-errors")
    network = {"awsvpcConfiguration": {"subnets": [outputs["Subnet"]],
               "securityGroups": [outputs["SecurityGroup"]], "assignPublicIp": "ENABLED"}}
    overrides = {"containerOverrides": [{"name": "dataset",
                  "environment": [{"name": "SOURCE_VERSION", "value": revision}]}]}
    cluster = outputs["TaskCluster"]
    run = aws("ecs", "run-task", "--cluster", cluster, "--task-definition", outputs["TaskDefinition"],
              "--launch-type", "FARGATE", "--network-configuration", json.dumps(network),
              "--overrides", json.dumps(overrides))
    if run["failures"] or not run["tasks"]:
        raise RuntimeError(f"Fargate could not start the dataset task: {run['failures']}")
    task = run["tasks"][0]["taskArn"]
    print(task, flush=True)
    previous = None
    while True:
        current = aws("ecs", "describe-tasks", "--cluster", cluster, "--tasks", task)["tasks"][0]
        status = current["lastStatus"]
        if status != previous:
            print(status, flush=True)
            previous = status
        if status == "STOPPED":
            break
        time.sleep(8)
    container = current["containers"][0]
    if container.get("exitCode") != 0:
        raise RuntimeError(f"{current.get('stoppedReason')}. {container.get('reason') or 'See the ECS task log.'}")
    key = f"datasets/{revision}/sentinel-dataset.zip"
    result = aws("s3api", "head-object", "--bucket", bucket, "--key", key)
    print(f"s3://{bucket}/{key} ({result['ContentLength']} bytes)")


if __name__ == "__main__":
    main()
