"""Run Sentinel's three-agent orchestration, or record a human approval.

    python -m sentinel.orchestrator run --cutoff 2026-10-13T10:50:00+00:00
    python -m sentinel.orchestrator approve --run-id run_... --decision approve --reason "checked evidence"

One Langfuse trace per run: every Mistral Large 4 call (tokens, cost, latency), every tool call and every
LangGraph node. Every agent output is stored in sentinel.agent_outputs. Nothing is applied without approval.
"""
import argparse
import json
import time
import uuid
from datetime import datetime

from langfuse import propagate_attributes

from .config import MISTRAL_MODEL, clickhouse
from .graph import build_graph
from .tools import RunContext, SerialClient, ensure_agent_outputs
from .tracing import CostTrackingHandler, langfuse

# Current published replay (Faraz's bundle) and its held-out digital-twin scenario.
DATASET = "318680a6f4f91ddc51f71179e297a766464f9902bf85e168b4d613e18598b35f"
SCENARIO = "scenario_c4945cac996f2b02a7784d37c855227c"


def run(cutoff, dataset=DATASET, scenario=SCENARIO, lookback=120):
    db, lf = SerialClient(clickhouse()), langfuse()
    ensure_agent_outputs(db)
    if not lf.auth_check():
        raise SystemExit("Langfuse authentication failed: check LANGFUSE_* in .env")
    run_id = "run_" + uuid.uuid4().hex[:12]
    ctx = RunContext(db=db, dataset=dataset, scenario=scenario, cutoff=cutoff, lookback=lookback)
    trace = {"id": ""}

    def record(agent, kind, status, payload):
        db.insert("sentinel.agent_outputs",
                  [[run_id, trace["id"], agent, kind, status, json.dumps(payload, default=str)]],
                  column_names=["run_id", "trace_id", "agent", "kind", "status", "payload"])

    trigger = (f"Replay clock reached {cutoff.isoformat()} for scenario {scenario}. Forecast the next 15-30 minutes "
               f"of flagged sessions, policy-alert rate and audit coverage for every workload, investigate anything "
               f"that crosses a threshold, and prescribe the least disruptive preventive action.")
    started = time.perf_counter()
    with propagate_attributes(trace_name="sentinel-run", session_id=run_id, tags=["sentinel", "orchestrator"],
                              metadata={"run_id": run_id, "scenario": scenario, "cutoff": cutoff.isoformat(),
                                        "model": MISTRAL_MODEL}):
        with lf.start_as_current_observation(name="sentinel-run", as_type="agent",
                                             input={"trigger": trigger}) as root:
            trace["id"] = lf.get_current_trace_id()
            handler = CostTrackingHandler()
            state = build_graph(ctx, record).invoke({"trigger": trigger},
                                                    config={"callbacks": [handler], "run_name": "sentinel-graph"})
            latency_s = round(time.perf_counter() - started, 2)
            usage = {**handler.totals, "cost_usd": round(handler.totals["cost_usd"], 6), "latency_s": latency_s}
            root.update(output={"status": state["status"], "prescription": state["prescription"],
                                "validation": state["validation"]}, metadata={"usage": usage})

    p, v = state["prescription"], state["validation"]
    grounded = (1.0 if not p["evidence_ids"] else
                1 - len(v["unknown_ids"]) / len(p["evidence_ids"]))
    lf.create_score(name="validation_passed", value=1.0 if v["passed"] else 0.0, trace_id=trace["id"],
                    data_type="BOOLEAN", comment="; ".join(v["problems"]) or "all checks passed")
    lf.create_score(name="evidence_grounded", value=grounded, trace_id=trace["id"], data_type="NUMERIC",
                    comment="share of cited event IDs that a tool actually returned")
    lf.create_score(name="run_cost_usd", value=usage["cost_usd"], trace_id=trace["id"], data_type="NUMERIC")
    lf.flush()
    return {"run_id": run_id, "status": state["status"], "prescription": p, "validation": v,
            "forecast": {k: ctx.forecast.get(k) for k in ("forecast_id", "model", "inference_ms", "cached")},
            "usage": usage, "trace_id": trace["id"], "trace_url": lf.get_trace_url(trace_id=trace["id"])}


def approve(run_id, decision, reason):
    if decision not in ("approve", "reject"):
        raise ValueError("decision must be approve or reject")
    status_value = {"approve": "approved", "reject": "rejected"}[decision]
    db, lf = clickhouse(), langfuse()
    ensure_agent_outputs(db)
    rows = db.query("SELECT trace_id, status, payload FROM sentinel.agent_outputs WHERE run_id = {id:String} "
                    "AND kind = 'prescription' ORDER BY created_at DESC LIMIT 1", parameters={"id": run_id}).result_rows
    if not rows:
        raise SystemExit(f"No prescription found for {run_id}")
    trace_id, status, payload = rows[0]
    if status != "awaiting_approval":
        raise SystemExit(f"{run_id} is '{status}', not awaiting approval")
    result = {"decision": decision, "reason": reason, "applied_to": "digital twin only",
              "prescription": json.loads(payload)}
    db.insert("sentinel.agent_outputs", [[run_id, trace_id, "human", "approval", status_value, json.dumps(result)]],
              column_names=["run_id", "trace_id", "agent", "kind", "status", "payload"])
    lf.create_score(name="human_approval", value=status_value, trace_id=trace_id, data_type="CATEGORICAL",
                    comment=reason)
    lf.flush()
    return {"run_id": run_id, "status": status_value, "trace_id": trace_id}


def main():
    parser = argparse.ArgumentParser(prog="python -m sentinel.orchestrator")
    sub = parser.add_subparsers(dest="command", required=True)
    r = sub.add_parser("run")
    r.add_argument("--cutoff", type=datetime.fromisoformat, required=True)
    r.add_argument("--dataset", default=DATASET)
    r.add_argument("--scenario", default=SCENARIO)
    r.add_argument("--lookback", type=int, default=120)
    a = sub.add_parser("approve")
    a.add_argument("--run-id", required=True)
    a.add_argument("--decision", choices=["approve", "reject"], required=True)
    a.add_argument("--reason", default="")
    args = parser.parse_args()
    if args.command == "run":
        out = run(args.cutoff, args.dataset, args.scenario, args.lookback)
    else:
        out = approve(args.run_id, args.decision, args.reason)
    print(json.dumps(out, indent=2, default=str))


if __name__ == "__main__":
    main()
