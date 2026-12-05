"""Publish the Sentinel visitor dashboard using API Gateway and a private VPC Lambda."""
import argparse
import io
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import boto3
from botocore.exceptions import ClientError, WaiterError

from .deploy_live import upload


HERE = Path(__file__).resolve().parent
OWNER = {"Key": "Application", "Value": "SentinelPublicDashboard"}


def proxy_package():
    source = HERE / "public_proxy.py"
    if source.resolve() != source or not source.is_file():
        raise ValueError("Missing or redirected proxy source")
    entry = ZipInfo(source.name, date_time=(2026, 1, 1, 0, 0, 0))
    entry.external_attr = 0o644 << 16
    payload = io.BytesIO()
    with ZipFile(payload, "w") as archive:
        archive.writestr(entry, source.read_bytes().replace(b"\r\n", b"\n"), compress_type=ZIP_DEFLATED)
    return payload.getvalue()


def deploy(cf, stack_name, parameters):
    try:
        current = cf.describe_stacks(StackName=stack_name)["Stacks"][0]
    except ClientError as error:
        details = error.response["Error"]
        if details["Code"] != "ValidationError" or "does not exist" not in details["Message"]:
            raise
        current = None
    request = {
        "StackName": stack_name,
        "TemplateBody": (HERE / "public_dashboard.yml").read_text(encoding="utf-8"),
        "Parameters": [{"ParameterKey": key, "ParameterValue": value} for key, value in parameters.items()],
        "Capabilities": ["CAPABILITY_IAM"],
        "Tags": [OWNER],
    }
    if current:
        if OWNER not in current.get("Tags", []):
            raise ValueError("The destination stack belongs to another application")
        try:
            stack_id = cf.update_stack(**request)["StackId"]
        except ClientError as error:
            details = error.response["Error"]
            if details["Code"] == "ValidationError" and "No updates are to be performed" in details["Message"]:
                return current
            raise
        waiter = cf.get_waiter("stack_update_complete")
    else:
        stack_id = cf.create_stack(**request, OnFailure="DELETE")["StackId"]
        waiter = cf.get_waiter("stack_create_complete")
    print(f"Waiting for {stack_name} to publish the visitor endpoint.", flush=True)
    try:
        waiter.wait(StackName=stack_id, WaiterConfig={"Delay": 5, "MaxAttempts": 360})
    except WaiterError:
        events = cf.describe_stack_events(StackName=stack_id)["StackEvents"]
        for event in events:
            if event["ResourceStatus"].endswith("_FAILED"):
                print(event["LogicalResourceId"], event.get("ResourceStatusReason", ""))
        raise
    return cf.describe_stacks(StackName=stack_id)["Stacks"][0]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--region", default="eu-west-3")
    parser.add_argument("--profile")
    parser.add_argument("--model-stack", default="sentinel-timestral")
    parser.add_argument("--stack", default="sentinel-public-dashboard")
    args = parser.parse_args()
    if len(args.stack) > 64 or args.stack == args.model_stack:
        parser.error("Choose a distinct public stack name of up to 64 characters")
    code = proxy_package()
    session = boto3.Session(profile_name=args.profile, region_name=args.region)
    cf = session.client("cloudformation")
    source = cf.describe_stacks(StackName=args.model_stack)["Stacks"][0]
    parameters = {param["ParameterKey"]: param["ParameterValue"] for param in source["Parameters"]}
    outputs = {item["OutputKey"]: item["OutputValue"] for item in source["Outputs"]}
    network = cf.describe_stack_resource(StackName=args.model_stack, LogicalResourceId="ModelNetwork")
    bucket = parameters["ArtifactBucket"]
    key, _ = upload(session.client("s3"), bucket, "public-proxy.zip", code)
    result = deploy(cf, args.stack, {
        "VpcId": parameters["VpcId"], "SubnetId": parameters["SubnetId"],
        "HostSecurityGroup": network["StackResourceDetail"]["PhysicalResourceId"],
        "DashboardHost": outputs["PrivateIp"], "ArtifactBucket": bucket, "ProxyKey": key,
    })
    url = next(item["OutputValue"] for item in result["Outputs"] if item["OutputKey"] == "DashboardUrl")
    print(f"{url}/")


if __name__ == "__main__":
    main()
