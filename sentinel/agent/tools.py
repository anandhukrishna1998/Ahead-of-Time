"""Allowlisted read-only investigation tools (no free-form SQL)."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from sentinel.simulator.graph import graph_summary
from sentinel.simulator.twin import score_actions
from sentinel.storage.queries import (
    get_evidence,
    get_policy_context,
    latest_forecast_meta,
    load_forecast,
)


class InvestigationContext:
    def __init__(
        self,
        scenario_id: str,
        workload_id: str,
        cutoff: datetime,
        forecast_id: str | None = None,
        alert_severity: str = "elevated",
    ) -> None:
        self.scenario_id = scenario_id
        self.workload_id = workload_id
        self.cutoff = cutoff
        self.forecast_id = forecast_id
        self.alert_severity = alert_severity
        self.tool_calls = 0
        self.max_tool_calls = 5


_CTX: InvestigationContext | None = None


def set_context(ctx: InvestigationContext) -> None:
    global _CTX
    _CTX = ctx


def get_context() -> InvestigationContext:
    if _CTX is None:
        raise RuntimeError("Investigation context not set")
    return _CTX


def _bump() -> InvestigationContext:
    ctx = get_context()
    ctx.tool_calls += 1
    if ctx.tool_calls > ctx.max_tool_calls:
        raise RuntimeError("tool call budget exceeded")
    return ctx


def get_risk_forecast(workload_id: str = "") -> str:
    """Load fresh Timestral quantiles for the active forecast."""
    ctx = _bump()
    wl = workload_id or ctx.workload_id
    meta = None
    if ctx.forecast_id:
        meta = {
            "forecast_id": ctx.forecast_id,
            "workload_id": wl,
            "origin": ctx.cutoff,
            "model_id": "",
        }
    else:
        meta = latest_forecast_meta(ctx.scenario_id, wl, ctx.cutoff)
    if not meta:
        return json.dumps({"error": "no forecast available"})
    df = load_forecast(ctx.scenario_id, meta["forecast_id"])
    summary: dict[str, Any] = {
        "forecast_id": meta["forecast_id"],
        "origin": str(meta["origin"]),
        "workload_id": wl,
        "quantiles": {},
    }
    if not df.empty:
        for target, g in df.groupby("target"):
            summary["quantiles"][target] = {
                str(q): [float(x) for x in g[g["quantile"] == q].sort_values("step")["prediction"]]
                for q in sorted(g["quantile"].unique())
            }
    return json.dumps(summary, default=str)


def get_evidence_tool(window_minutes: int = 30) -> str:
    """Return bounded aggregates and redacted event IDs at or before cutoff."""
    ctx = _bump()
    rows = get_evidence(
        ctx.scenario_id,
        ctx.workload_id,
        ctx.cutoff,
        window_minutes=window_minutes,
        limit=25,
    )
    # Redact raw resource paths beyond id
    for r in rows:
        r.pop("resource_id", None)
    return json.dumps({"count": len(rows), "events": rows}, default=str)


def get_graph_summary_tool() -> str:
    """Report observed flagged clusters and workload scope."""
    ctx = _bump()
    return json.dumps(graph_summary(ctx.scenario_id, ctx.workload_id, ctx.cutoff), default=str)


def get_policy_context_tool() -> str:
    """Return authorized scope, criticality and review budget."""
    ctx = _bump()
    return json.dumps(get_policy_context(ctx.scenario_id, ctx.workload_id), default=str)


def simulate_options_tool() -> str:
    """Evaluate allowlisted defensive options in the digital twin (no live writes)."""
    ctx = _bump()
    policy = get_policy_context(ctx.scenario_id, ctx.workload_id)
    g = graph_summary(ctx.scenario_id, ctx.workload_id, ctx.cutoff)
    ranked = score_actions(
        alert_severity=ctx.alert_severity,
        flagged_component=int(g["flagged_component_size"]),
        criticality=int(policy.get("max_criticality", 1)),
        review_budget=int(policy.get("review_budget", 10)),
    )
    return json.dumps({"ranked_options": ranked}, default=str)


TOOL_FUNCS = {
    "get_risk_forecast": get_risk_forecast,
    "get_evidence": get_evidence_tool,
    "get_graph_summary": get_graph_summary_tool,
    "get_policy_context": get_policy_context_tool,
    "simulate_options": simulate_options_tool,
}
