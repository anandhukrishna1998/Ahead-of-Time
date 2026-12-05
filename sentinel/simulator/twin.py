"""Digital twin: deterministic action scoring and safe state transitions."""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal

from sentinel.config import get_settings

Action = Literal[
    "continue_monitoring",
    "increase_audit",
    "restrict_scope",
    "pause_sessions",
]

ALLOWED_ACTIONS: tuple[Action, ...] = (
    "continue_monitoring",
    "increase_audit",
    "restrict_scope",
    "pause_sessions",
)


@dataclass
class TwinState:
    scenario_id: str
    security_pressure: float = 0.0
    tasks_completed: float = 100.0
    reviews_used: int = 0
    paused_sessions: set[str] = field(default_factory=set)
    restricted_workloads: set[str] = field(default_factory=set)
    audit_bonus: int = 0
    history: list[dict[str, Any]] = field(default_factory=list)

    def fingerprint(self) -> str:
        payload = {
            "security_pressure": round(self.security_pressure, 4),
            "tasks_completed": round(self.tasks_completed, 4),
            "reviews_used": self.reviews_used,
            "paused": sorted(self.paused_sessions),
            "restricted": sorted(self.restricted_workloads),
            "audit_bonus": self.audit_bonus,
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]


def _expected_impact(
    action: Action,
    alert_severity: str,
    flagged_component: int,
    criticality: int,
) -> tuple[float, float, float]:
    """Return (security_impact, disruption, review_cost) estimates."""
    base = {"elevated": 6.0, "high": 12.0, "critical": 20.0}.get(alert_severity, 4.0)
    base += 0.4 * flagged_component + 0.8 * criticality

    if action == "continue_monitoring":
        return base, 0.0, 0.5
    if action == "increase_audit":
        return base * 0.65, 1.0, 4.0
    if action == "restrict_scope":
        return base * 0.35, 5.0 + criticality, 2.0
    if action == "pause_sessions":
        return base * 0.15, 12.0 + 2 * criticality, 1.0
    return base, 0.0, 1.0


def score_actions(
    alert_severity: str,
    flagged_component: int,
    criticality: int,
    review_budget: int,
) -> list[dict[str, Any]]:
    settings = get_settings()
    ranked: list[dict[str, Any]] = []
    for action in ALLOWED_ACTIONS:
        sec, disruption, review = _expected_impact(
            action, alert_severity, flagged_component, criticality
        )
        if action == "increase_audit" and review > review_budget:
            continue
        total = sec + settings.lambda_disruption * disruption + settings.mu_review * review
        ranked.append(
            {
                "action": action,
                "security_impact": round(sec, 3),
                "disruption_cost": round(disruption, 3),
                "review_cost": round(review, 3),
                "total_cost": round(total, 3),
                "feasible": True,
            }
        )
    ranked.sort(key=lambda r: r["total_cost"])
    return ranked


def apply_action(
    state: TwinState,
    action: Action,
    scope: list[str],
    score: dict[str, Any],
) -> TwinState:
    """Mutate twin only after human approval — never live systems."""
    state.security_pressure += float(score.get("security_impact", 0))
    state.tasks_completed = max(
        0.0, state.tasks_completed - float(score.get("disruption_cost", 0))
    )
    state.reviews_used += int(round(float(score.get("review_cost", 0))))
    if action == "increase_audit":
        state.audit_bonus += 2
    elif action == "restrict_scope":
        state.restricted_workloads.update(scope)
    elif action == "pause_sessions":
        state.paused_sessions.update(scope)
    state.history.append(
        {
            "action": action,
            "scope": scope,
            "score": score,
            "at": datetime.now(timezone.utc).isoformat(),
        }
    )
    return state


def record_result(
    scenario_id: str,
    proposal_id: str,
    action: str,
    applied: bool,
    state: TwinState,
    trace_id: str,
    client=None,
) -> str:
    from sentinel.storage.client import get_client

    ch = client or get_client()
    result_id = f"res_{uuid.uuid4().hex[:10]}"
    ch.insert_dicts(
        "results",
        [
            {
                "result_id": result_id,
                "scenario_id": scenario_id,
                "proposal_id": proposal_id,
                "action": action,
                "applied": 1 if applied else 0,
                "twin_state_hash": state.fingerprint(),
                "security_impact": state.security_pressure,
                "tasks_completed": state.tasks_completed,
                "reviews_used": state.reviews_used,
                "trace_id": trace_id,
                "recorded_at": datetime.now(timezone.utc),
            }
        ],
        columns=[
            "result_id",
            "scenario_id",
            "proposal_id",
            "action",
            "applied",
            "twin_state_hash",
            "security_impact",
            "tasks_completed",
            "reviews_used",
            "trace_id",
            "recorded_at",
        ],
    )
    return result_id
