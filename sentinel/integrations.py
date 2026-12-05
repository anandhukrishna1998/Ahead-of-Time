"""Run a read-only assessment and verify the resulting Langfuse observations."""
import json
import os
import time
from datetime import timedelta, timezone
from typing import Literal

from langchain_mistralai import ChatMistralAI
from langfuse import Langfuse
from langsmith import tracing_context
from pydantic import BaseModel

from .replay import DOMAINS
from .storage import connect_settings, features


MODEL = "mistral-large-4-0"


class Assessment(BaseModel):
    workload: Literal["education", "finance", "healthcare", "legal", "news"]
    finding: Literal["observed_policy_alerts", "incomplete_coverage", "routine_activity"]


def evidence(db):
    release = db.query("SELECT dataset_id FROM sentinel.dataset_releases FINAL "
                       "ORDER BY verified_at DESC, dataset_id LIMIT 1").result_rows
    if not release:
        raise ValueError("Load a verified Sentinel release first")
    dataset = release[0][0]
    scenarios = db.query(
        "SELECT scenario_id, min(active_from) AS start FROM sentinel.agent_inventory FINAL "
        "WHERE dataset_id={d:String} AND expects_heartbeat GROUP BY scenario_id ORDER BY start, scenario_id LIMIT 1",
        parameters={"d": dataset}).result_rows
    if not scenarios:
        raise ValueError("The release has no replay inventory")
    scenario, start = scenarios[0]
    cutoff = start.replace(tzinfo=timezone.utc) + timedelta(minutes=135)
    buckets = list(features(db, dataset, scenario, cutoff, 5).named_results())
    signals = {}
    for domain in DOMAINS:
        rows = [r for r in buckets if r["workload_id"] == domain]
        if len(rows) != 5:
            raise ValueError("The five-minute evidence window is incomplete")
        observed_flags = [r["flagged_sessions"] for r in rows if r["flagged_sessions"] is not None]
        coverage = [r["audit_coverage"] for r in rows if r["audit_coverage"] is not None]
        signals[domain] = {"peak_flagged_sessions": max(observed_flags, default=None),
                           "minimum_audit_coverage": min(coverage, default=None)}
    return {"dataset_id": dataset, "scenario_id": scenario, "cutoff": cutoff.isoformat(),
            "window_minutes": 5, "signals": signals}


def assess(api_key, signals):
    chat = ChatMistralAI(model=MODEL, api_key=api_key, endpoint="https://api.mistral.ai/v1",
                         temperature=0, max_tokens=256, timeout=45, max_retries=0)
    model = chat.with_structured_output(Assessment, method="json_schema", include_raw=True)
    instruction = (
        "Review these aggregate measurements for a synthetic replay. Return one evidence-backed workload and "
        "finding. Prefer incomplete_coverage if a coverage value is null or below 1. Otherwise prefer "
        "observed_policy_alerts if peak flagged sessions is positive. Otherwise choose routine_activity "
        "for a workload with full coverage and zero flagged sessions."
    )
    with tracing_context(enabled=False):
        response = model.invoke([("system", instruction), ("human", json.dumps(signals))])
    parsed = response["parsed"]
    if response["parsing_error"] or not isinstance(parsed, Assessment):
        raise RuntimeError("The model response did not match the assessment schema")
    signal = signals[parsed.workload]
    coverage, flagged = signal["minimum_audit_coverage"], signal["peak_flagged_sessions"]
    valid = {"incomplete_coverage": coverage is None or coverage < 1,
             "observed_policy_alerts": flagged is not None and flagged > 0,
             "routine_activity": coverage == 1 and flagged == 0}
    if not valid[parsed.finding]:
        raise RuntimeError("The model finding did not match the cited workload evidence")
    counts = response["raw"].usage_metadata or {}
    usage = {k: counts[v] for k, v in (("input", "input_tokens"), ("output", "output_tokens"),
                                          ("total", "total_tokens")) if v in counts}
    return parsed.model_dump(), usage


def run(config):
    tracer = Langfuse(public_key=config["LANGFUSE_PUBLIC_KEY"], secret_key=config["LANGFUSE_SECRET_KEY"],
                      base_url=config["LANGFUSE_BASE_URL"], environment="sentinel", timeout=15)
    connection = {"host": config["CLICKHOUSE_HOST"], "port": config["CLICKHOUSE_PORT"],
                  "username": config["CLICKHOUSE_USERNAME"], "password": config["CLICKHOUSE_PASSWORD"]}
    try:
        if not tracer.auth_check():
            raise RuntimeError("Langfuse project authentication failed")
        with tracer.start_as_current_observation(name="sentinel-investigation", as_type="chain") as root:
            trace_id = tracer.get_current_trace_id()
            with tracer.start_as_current_observation(name="clickhouse-features", as_type="retriever") as span:
                with connect_settings(connection) as db:
                    summary = evidence(db)
                span.update(output=summary)
            with tracer.start_as_current_observation(name="mistral-assessment", as_type="generation",
                                                     model=MODEL, input=summary["signals"]) as generation:
                finding, usage = assess(config["MISTRAL_API_KEY"], summary["signals"])
                generation.update(output=finding, usage_details=usage)
            root.update(metadata={k: summary[k] for k in ("dataset_id", "scenario_id", "cutoff")}, output=finding)
        tracer.flush()
        names = {"sentinel-investigation", "clickhouse-features", "mistral-assessment"}
        for attempt in range(12):
            page = tracer.api.observations.get_many(trace_id=trace_id, fields="core", limit=20)
            if names.issubset({row.name for row in page.data}):
                return {"model": MODEL, "trace_id": trace_id, "trace_url": tracer.get_trace_url(trace_id=trace_id),
                        "finding": finding, "cutoff": summary["cutoff"], "usage": usage}
            if attempt < 11:
                time.sleep(3)
        raise RuntimeError(f"Trace {trace_id} did not finish indexing in Langfuse")
    finally:
        tracer.shutdown()


if __name__ == "__main__":
    print("SENTINEL_RESULT " + json.dumps(run(json.loads(os.environ["SENTINEL_CONNECTIONS"]))))
