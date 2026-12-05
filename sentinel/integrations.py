"""Verify the database login, model inference and observability from the AWS worker."""
import json
import os
import time
from typing import Literal

from langchain_mistralai import ChatMistralAI
from langfuse import Langfuse
from langsmith import tracing_context
from pydantic import BaseModel

from .storage import connect_settings


MODEL = "mistral-large-4-0"


class ModelStatus(BaseModel):
    status: Literal["ready"]


def check_model(api_key):
    chat = ChatMistralAI(model=MODEL, api_key=api_key, endpoint="https://api.mistral.ai/v1",
                         temperature=0, max_tokens=128, timeout=45, max_retries=0)
    model = chat.with_structured_output(ModelStatus, method="json_schema", include_raw=True)
    with tracing_context(enabled=False):
        response = model.invoke("This is a connection test. Return the status ready.")
    if response["parsing_error"] or not isinstance(response["parsed"], ModelStatus):
        raise RuntimeError("The model response did not match the connection-test schema")
    counts = response["raw"].usage_metadata or {}
    usage = {k: counts[v] for k, v in (("input", "input_tokens"), ("output", "output_tokens"),
                                        ("total", "total_tokens")) if v in counts}
    return response["parsed"].status, usage


def run(config):
    connection = {"host": config["CLICKHOUSE_HOST"], "port": config["CLICKHOUSE_PORT"],
                  "username": config["CLICKHOUSE_USERNAME"], "password": config["CLICKHOUSE_PASSWORD"]}
    with connect_settings(connection) as db:
        if db.query("SELECT 1").first_row[0] != 1:
            raise RuntimeError("ClickHouse connection check failed")

    tracer = Langfuse(public_key=config["LANGFUSE_PUBLIC_KEY"], secret_key=config["LANGFUSE_SECRET_KEY"],
                      base_url=config["LANGFUSE_BASE_URL"], environment="sentinel", timeout=15)
    try:
        if not tracer.auth_check():
            raise RuntimeError("Langfuse project authentication failed")
        with tracer.start_as_current_observation(name="sentinel-model-connection", as_type="chain") as root:
            trace_id = tracer.get_current_trace_id()
            with tracer.start_as_current_observation(name="mistral-connection-test", as_type="generation",
                                                     model=MODEL) as generation:
                status, usage = check_model(config["MISTRAL_API_KEY"])
                generation.update(output={"status": status}, usage_details=usage)
            root.update(output={"status": status})
        tracer.flush()
        names = {"sentinel-model-connection", "mistral-connection-test"}
        for attempt in range(12):
            page = tracer.api.observations.get_many(trace_id=trace_id, fields="basic", limit=20)
            if names.issubset({row.name for row in page.data}):
                return {"clickhouse": "connected", "model": MODEL, "mistral": status,
                        "langfuse": "trace_verified", "trace_id": trace_id,
                        "trace_url": tracer.get_trace_url(trace_id=trace_id), "usage": usage}
            if attempt < 11:
                time.sleep(3)
        raise RuntimeError(f"Trace {trace_id} did not finish indexing in Langfuse")
    finally:
        tracer.shutdown()


if __name__ == "__main__":
    print("SENTINEL_RESULT " + json.dumps(run(json.loads(os.environ["SENTINEL_CONNECTIONS"]))))
