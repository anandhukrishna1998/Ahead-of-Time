"""Publish committed source to the private bucket and run one Fargate task."""
import argparse
import json
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--region", required=True)
    parser.add_argument("--profile")
    parser.add_argument("--stack", default="sentinel-ingestion")
    parser.add_argument("--job", choices=("dataset", "services", "forecast"), default="dataset")
    parser.add_argument("--dataset")
    parser.add_argument("--scenario")
    parser.add_argument("--cutoff", type=datetime.fromisoformat)
    parser.add_argument("--lookback", type=int, default=120)
    args = parser.parse_args()
    if args.job == "forecast":
        if not (args.dataset and args.scenario and args.cutoff and args.cutoff.tzinfo):
            parser.error("forecast requires --dataset, --scenario and a timezone-aware --cutoff")
        if args.cutoff.second or args.cutoff.microsecond or not 60 <= args.lookback <= 180:
            parser.error("forecast requires a whole-minute cutoff and 60–180 context minutes")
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
    environment = [{"name": "SOURCE_VERSION", "value": revision}]
    if args.job == "forecast":
        request = {"dataset": args.dataset, "scenario": args.scenario,
                   "cutoff": args.cutoff.isoformat(), "lookback": args.lookback}
        environment.append({"name": "SENTINEL_FORECAST_REQUEST", "value": json.dumps(request)})
    overrides = {"containerOverrides": [{"name": args.job, "environment": environment}]}
    cluster = outputs["TaskCluster"]
    definition = {"dataset": "TaskDefinition", "services": "ServicesTaskDefinition",
                  "forecast": "ForecastTaskDefinition"}[args.job]
    if definition not in outputs:
        raise RuntimeError(f"The deployed stack has no {args.job} task configured")
    run = aws("ecs", "run-task", "--cluster", cluster, "--task-definition", outputs[definition],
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
    if args.job in {"services", "forecast"}:
        stream = "task/" + args.job + "/" + task.rsplit("/", 1)[-1]
        for _ in range(6):
            logs = aws("logs", "filter-log-events", "--log-group-name", "/ecs/" + args.stack,
                       "--log-stream-names", stream, "--filter-pattern", '"SENTINEL_RESULT"')
            for entry in logs["events"]:
                if entry["message"].startswith("SENTINEL_RESULT "):
                    print(entry["message"])
                    return
            time.sleep(2)
        raise RuntimeError("The task completed but its result was unavailable in the task log")
    key = f"datasets/{revision}/sentinel-dataset.zip"
    result = aws("s3api", "head-object", "--bucket", bucket, "--key", key)
    print(f"s3://{bucket}/{key} ({result['ContentLength']} bytes)")


if __name__ == "__main__":
    main()
