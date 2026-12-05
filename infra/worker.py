"""Entrypoint used inside the short-lived AWS tasks."""
import os
import subprocess
import sys

import boto3


def python(*args):
    subprocess.run([sys.executable, *args], check=True)


if __name__ == "__main__":
    job = os.environ["SENTINEL_JOB"]
    if job == "services":
        python("-m", "pip", "install", "--no-cache-dir",
               "clickhouse-connect==1.14.0", "langchain-mistralai>=1.2.0", "langchain-core>=0.3.0",
               "langfuse>=5.3.0", "pydantic>=2.7.0", "-r", "requirements-services.txt")
        python("-m", "sentinel.integrations")
    elif job == "forecast":
        python("-m", "pip", "install", "--no-cache-dir", "clickhouse-connect==1.14.0")
        python("-m", "sentinel.forecast")
    elif job == "dataset":
        python("-m", "pip", "install", "--no-cache-dir", "clickhouse-connect==1.14.0", "pyarrow==24.0.0", "chdb==4.5.1")
        python("-m", "unittest", "tests.test_data")
        python("-m", "sentinel", "prepare")
        python("-m", "tests.verify_bundle")
        key = "datasets/" + os.environ["SOURCE_VERSION"] + "/sentinel-dataset.zip"
        boto3.client("s3").upload_file("build/sentinel-dataset.zip", os.environ["DATA_BUCKET"], key)
        print("Published " + key)
    else:
        raise ValueError("Unknown job type")
