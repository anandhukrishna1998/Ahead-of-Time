"""Read-only, cutoff-safe tools for the agents. Every call shows up in Langfuse as a tool observation.

Rules: tools read only data ingested at or before the cutoff, never read sentinel_eval (labels), and
never invent forecast numbers: forecasts come from Timestral-28M via sentinel.forecast.run.
"""
import json
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from langchain_core.tools import tool

from .. import local_timestral
from ..forecast import run as run_forecast
from ..storage import SQL_DIR, features
from ..timestral_contract import HORIZONS, MODEL

# Escalation policy (heuristics, not calibrated probabilities). Fixed before evaluation.
THRESHOLDS = {
    "flagged_sessions": {"q90_at_least": 2.0, "why": "2+ sessions with policy denials in one minute"},
    "policy_alert_rate": {"q90_at_least": 5.0, "why": "5+ denied calls per 100 tool calls"},
    "audit_coverage": {"q10_below": 0.95, "why": "fewer than 95% of expected sessions verified"},
}
REVIEW_BUDGET = 10  # human review slots per cycle
ACTIONS = {
    "continue_monitoring": {"disruption": 0.0, "review_cost": 0, "exposure_cut": 0.0},
    "increase_audit": {"disruption": 0.0, "review_cost": 6, "exposure_cut": 0.4},
    "restrict_scope": {"disruption": 0.3, "review_cost": 2, "exposure_cut": 0.7},
    "pause_sessions": {"disruption": 1.0, "review_cost": 1, "exposure_cut": 0.95},
}


class SerialClient:
    """LangGraph runs parallel tool calls in threads; one ClickHouse session allows one query at a time."""

    def __init__(self, client):
        self._client, self._lock = client, threading.Lock()

    def query(self, *args, **kwargs):
        with self._lock:
            return self._client.query(*args, **kwargs)

    def insert(self, *args, **kwargs):
        with self._lock:
            return self._client.insert(*args, **kwargs)

    def command(self, *args, **kwargs):
        with self._lock:
            return self._client.command(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._client, name)


def ensure_agent_outputs(db):
    """Ensure the agent_outputs table exists before reading or writing agent runs."""
    db.command((SQL_DIR / "agent_outputs.sql").read_text().strip().rstrip(";"))


@dataclass
class RunContext:
    db: object
    dataset: str
    scenario: str
    cutoff: datetime
    lookback: int = 120
    forecast: dict = field(default_factory=dict)      # filled by run_timestral_forecast
    evidence_ids: set = field(default_factory=set)    # every event ID a tool returned


def _dump(value) -> str:
    return json.dumps(value, default=str, separators=(",", ":"))


def make_tools(ctx: RunContext):
    params = {"dataset": ctx.dataset, "scenario": ctx.scenario, "cutoff": ctx.cutoff}

    @tool
    def run_timestral_forecast() -> str:
        """Forecast every active workload with Timestral-28M (q10/q50/q90) from closed minutes before the cutoff.
        Stores the forecast in ClickHouse (sentinel.forecasts) and returns, per workload and target, the peak
        q10/q50/q90 over the horizon and whether the escalation threshold is crossed."""
        result = run_forecast(ctx.db, None, ctx.dataset, ctx.scenario, ctx.cutoff, ctx.lookback,
                              predictor=local_timestral.predict)
        rows = ctx.db.query(
            "SELECT series_id, target, max(q10), max(q50), max(q90), min(q10), argMax(horizon_step, q90) "
            "FROM sentinel.forecasts WHERE forecast_id = {id:String} GROUP BY series_id, target "
            "ORDER BY series_id, target", parameters={"id": result["forecast_id"]}).result_rows
        workloads = {}
        for workload, target, q10_max, q50_max, q90_max, q10_min, peak_step in rows:
            rule = THRESHOLDS[target]
            crossed = (q10_min < rule["q10_below"]) if "q10_below" in rule else (q90_max >= rule["q90_at_least"])
            workloads.setdefault(workload, {})[target] = {
                "q10": round(q10_min if target == "audit_coverage" else q10_max, 3),
                "q50": round(q50_max, 3), "q90": round(q90_max, 3),
                "peak_minute_ahead": peak_step, "horizon_min": HORIZONS[target], "threshold_crossed": crossed}
        ctx.forecast = {"forecast_id": result["forecast_id"], "model": MODEL, "cutoff": ctx.cutoff.isoformat(),
                        "inference_ms": result["inference_ms"], "cached": result["cached"], "workloads": workloads}
        return _dump({**ctx.forecast, "thresholds": THRESHOLDS})

    @tool
    def get_recent_features(workload: str, minutes: int = 30) -> str:
        """Observed one-minute features for one workload over the last `minutes` closed minutes before the
        cutoff: expected/verified sessions, audit coverage, tool calls, flagged sessions, policy-alert rate
        and errors. Null means unknown (no observation), not zero."""
        minutes = max(1, min(int(minutes), 180))
        rows = [r for r in features(ctx.db, ctx.dataset, ctx.scenario, ctx.cutoff, minutes).named_results()
                if r["workload_id"] == workload]
        keep = ("bucket", "verified_sessions", "expected_sessions", "audit_coverage", "tool_calls",
                "flagged_sessions", "policy_alert_rate", "observed_errors")
        nonzero = [{k: r[k] for k in keep} for r in rows if r["flagged_sessions"] or r["audit_coverage"] != 1]
        return _dump({"workload": workload, "minutes": minutes, "rows": len(rows),
                      "total_flagged_session_minutes": sum(r["flagged_sessions"] or 0 for r in rows),
                      "minutes_with_coverage_gap": sum(1 for r in rows if (r["audit_coverage"] or 0) < 1),
                      "unusual_minutes": nonzero[-15:]})

    @tool
    def get_policy_evidence(workload: str, minutes: int = 60) -> str:
        """Denied (policy-flagged) tool calls for one workload in the last `minutes` before the cutoff:
        event IDs, sessions, the peer agent each denial involved, and the resource touched. Use these event
        IDs as evidence; do not cite IDs that were not returned here."""
        minutes = max(1, min(int(minutes), 180))
        rows = ctx.db.query(
            "SELECT event_id, event_ts, session_id, peer_agent_id, resource_id, tool_category "
            "FROM sentinel.agent_events FINAL WHERE dataset_id = {dataset:String} AND scenario_id = {scenario:String} "
            "AND workload_id = {workload:String} AND policy_status = 'denied' "
            "AND event_ts >= {start:DateTime64(3)} AND event_ts < {cutoff:DateTime64(3)} "
            "AND ingested_at <= {cutoff:DateTime64(3)} ORDER BY event_ts",
            parameters=dict(params, workload=workload, start=ctx.cutoff - timedelta(minutes=minutes))).result_rows
        ctx.evidence_ids.update(r[0] for r in rows)
        sessions = sorted({r[2] for r in rows})
        linked = sum(1 for r in rows if r[3])
        return _dump({"workload": workload, "minutes": minutes, "denied_calls": len(rows),
                      "distinct_sessions": len(sessions), "denials_with_peer_agent": linked,
                      "resources": sorted({r[4] for r in rows if r[4]}),
                      "events": [{"event_id": r[0], "ts": r[1], "session": r[2][-8:], "peer": (r[3] or "")[-8:],
                                  "resource": r[4], "tool": r[5]} for r in rows[-12:]]})

    @tool
    def get_policy_context(workload: str) -> str:
        """Authorized scope for a workload: role, permitted resources, number of active sessions, review
        budget and the allowed preventive actions with their disruption and review cost."""
        sessions, role = ctx.db.query(
            "SELECT count(), any(role) FROM sentinel.agent_inventory FINAL WHERE dataset_id = {dataset:String} "
            "AND scenario_id = {scenario:String} AND workload_id = {workload:String} AND active_from < {cutoff:DateTime64(3)}",
            parameters=dict(params, workload=workload)).first_row
        permitted = ctx.db.query(
            "SELECT resource_id, action FROM sentinel.permissions FINAL WHERE dataset_id = {dataset:String} "
            "AND scenario_id = {scenario:String} AND role = {role:String}", parameters=dict(params, role=role)).result_rows
        return _dump({"workload": workload, "role": role, "active_sessions": sessions,
                      "permitted": [f"{a} on {r}" for r, a in permitted], "review_budget": REVIEW_BUDGET,
                      "actions": ACTIONS})

    @tool
    def score_actions(workload: str) -> str:
        """Deterministic cost of each allowed action for one workload, using the stored Timestral forecast:
        J = expected flagged-session exposure after the action + 2 x disruption x sessions/10 + 0.1 x review cost.
        Lower is better. Reports the score at the q50 and at the q90 forecast. Call run_timestral_forecast first."""
        target = ctx.forecast.get("workloads", {}).get(workload, {}).get("flagged_sessions")
        if not target:
            return _dump({"error": "no forecast for this workload; call run_timestral_forecast first"})
        sessions = ctx.db.query(
            "SELECT count() FROM sentinel.agent_inventory FINAL WHERE dataset_id = {dataset:String} "
            "AND scenario_id = {scenario:String} AND workload_id = {workload:String}",
            parameters=dict(params, workload=workload)).first_row[0]
        scores = {}
        for name, a in ACTIONS.items():
            other = 2 * a["disruption"] * sessions / 10 + 0.1 * a["review_cost"]
            scores[name] = {f"J_at_{q}": round(target[q] * (1 - a["exposure_cut"]) + other, 3) for q in ("q50", "q90")}
        best = {q: min(scores, key=lambda n: scores[n][f"J_at_{q}"]) for q in ("q50", "q90")}
        return _dump({"workload": workload, "forecast_flagged_sessions": target, "sessions": sessions,
                      "scores": scores, "best_at_q50": best["q50"], "best_at_q90": best["q90"]})

    forecaster_tools = [run_timestral_forecast, get_recent_features]
    investigator_tools = [get_policy_evidence, get_recent_features, get_policy_context, score_actions]
    return forecaster_tools, investigator_tools
