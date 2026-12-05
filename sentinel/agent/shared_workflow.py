"""Investigate shared AgentLogs forecasts and write agent_outputs."""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from typing import Any

from sentinel.agent.schemas import Proposal
from sentinel.agent.workflow import SYSTEM_PROMPT, _call_mistral
from sentinel.config import get_settings
from sentinel.observability.langfuse_client import traced
from sentinel.simulator.twin import score_actions
from sentinel.storage.shared import (
    get_risky_tool_evidence,
    get_twin_event_evidence,
    load_shared_forecast,
    series_snapshot,
    store_agent_output,
)


def _heuristic(series_id: str, forecast_id: str, evidence: list[dict], ranked: list[dict]) -> Proposal:
    best = ranked[0]["action"] if ranked else "increase_audit"
    return Proposal(
        risk_level="elevated",
        forecast_id=forecast_id,
        evidence_ids=[e.get("event_id", "") for e in evidence[:5] if e.get("event_id")],
        affected_scope=[series_id],
        proposed_action=best,  # type: ignore[arg-type]
        alternative_actions=[r["action"] for r in ranked[1:3]],
        rationale=(
            f"Timestral screen on sessions_hourly series={series_id}; "
            f"{len(evidence)} risky AgentLogs tool calls in window; recommend {best}."
        ),
        uncertainty=(
            "q90 threshold crossing is an escalation heuristic, not a calibrated breach probability. "
            "Shared AgentLogs workload; synthetic flags only where is_synthetic=1."
        ),
        requires_approval=True,
    )


def investigate_shared(
    *,
    series_id: str,
    forecast_id: str,
    origin: datetime,
    alert_severity: str = "elevated",
    alert_reason: str = "",
) -> dict[str, Any]:
    """Read shared forecast + AgentLogs evidence → prescribe → agent_outputs."""
    run_id = f"run_{uuid.uuid4().hex[:12]}"
    with traced(
        "sentinel-shared-investigation",
        metadata={
            "series_id": series_id,
            "forecast_id": forecast_id,
            "origin": origin.isoformat(),
            "run_id": run_id,
        },
    ) as span:
        fc = load_shared_forecast(forecast_id)
        snap = series_snapshot(series_id, origin)
        evidence = get_risky_tool_evidence(origin, window_hours=24, limit=30)
        twin_ev = get_twin_event_evidence(origin, window_hours=6, limit=15)
        ranked = score_actions(
            alert_severity=alert_severity,
            flagged_component=min(12, max(1, len(evidence) // 3)),
            criticality=3 if series_id in {"all", "claude-sonnet"} else 2,
            review_budget=get_settings().review_budget_per_cycle,
        )

        # Compact forecast summary for the LLM
        summary: dict[str, Any] = {"forecast_id": forecast_id, "series_id": series_id, "targets": {}}
        if not fc.empty:
            for target, g in fc.groupby("target"):
                summary["targets"][str(target)] = {
                    "q50": [float(x) for x in g.sort_values("horizon_step")["q50"].tolist()[:12]],
                    "q90": [float(x) for x in g.sort_values("horizon_step")["q90"].tolist()[:12]],
                }

        tool_payloads = {
            "forecast": summary,
            "snapshot": snap,
            "agentlogs_risky_tools": evidence,
            "twin_denied_events": twin_ev,
            "simulate_options": {"ranked_options": ranked},
            "alert_reason": alert_reason,
            "policy": {
                "available_actions": [
                    "continue_monitoring",
                    "increase_audit",
                    "restrict_scope",
                    "pause_sessions",
                ],
                "note": "Digital-twin / review actions only — no live remediation",
            },
        }

        proposal = _call_mistral(tool_payloads) or _heuristic(
            series_id, forecast_id, evidence, ranked
        )
        # Force approval + known forecast id
        proposal.requires_approval = True
        if not proposal.forecast_id:
            proposal.forecast_id = forecast_id
        if not proposal.affected_scope:
            proposal.affected_scope = [series_id]

        score = next(
            (r for r in ranked if r["action"] == proposal.proposed_action),
            ranked[0] if ranked else {},
        )
        payload = {
            "run_id": run_id,
            "series_id": series_id,
            "forecast_id": forecast_id,
            "origin": origin.isoformat(),
            "proposal": proposal.model_dump(),
            "ranked_options": ranked,
            "score": score,
            "evidence_count": len(evidence),
            "twin_evidence_count": len(twin_ev),
            "alert_reason": alert_reason,
            "system_prompt_version": "shared-v1",
        }
        store_agent_output(
            agent="sentinel-investigator",
            kind="prescription",
            status="awaiting_approval",
            payload=payload,
            trace_id=span.get("trace_id", ""),
            run_id=run_id,
        )
        # Also store a forecast-summary note
        store_agent_output(
            agent="sentinel-forecaster",
            kind="forecast_screen",
            status="ok",
            payload={
                "forecast_id": forecast_id,
                "series_id": series_id,
                "alert_reason": alert_reason,
                "snapshot": snap,
                "quantile_summary": summary.get("targets"),
            },
            trace_id=span.get("trace_id", ""),
            run_id=f"{run_id}_fc",
        )
        span["output"] = {
            "run_id": run_id,
            "action": proposal.proposed_action,
            "forecast_id": forecast_id,
        }
        return {
            "run_id": run_id,
            "proposal": proposal.model_dump(),
            "ranked_options": ranked,
            "tool_payloads": {
                "forecast": summary,
                "snapshot": snap,
                "evidence_count": len(evidence),
            },
            "trace_id": span.get("trace_id", ""),
            "payload": payload,
        }
