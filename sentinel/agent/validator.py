"""Backend policy validation independent of the LLM."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from sentinel.agent.schemas import Proposal
from sentinel.simulator.twin import ALLOWED_ACTIONS
from sentinel.storage.client import ClickHouseClient, get_client


def validate_proposal(
    proposal: Proposal,
    *,
    scenario_id: str,
    cutoff: datetime,
    workload_id: str,
    known_forecast_id: str | None,
    known_evidence_ids: set[str],
    score: dict[str, Any] | None,
) -> tuple[bool, list[str], dict[str, Any]]:
    """Check IDs, action allowlist, scope, approval requirement."""
    errors: list[str] = []
    if proposal.proposed_action not in ALLOWED_ACTIONS and proposal.proposed_action != "review_required":
        errors.append(f"action not allowlisted: {proposal.proposed_action}")
    if known_forecast_id and proposal.forecast_id and proposal.forecast_id != known_forecast_id:
        errors.append("forecast_id mismatch")
    if not proposal.requires_approval and proposal.proposed_action != "continue_monitoring":
        errors.append("containment actions require approval")
        proposal.requires_approval = True
    unknown = [e for e in proposal.evidence_ids if e not in known_evidence_ids]
    if unknown and known_evidence_ids:
        # Soft fail: drop unknown ids rather than invent
        proposal.evidence_ids = [e for e in proposal.evidence_ids if e in known_evidence_ids]
        errors.append(f"dropped unknown evidence_ids: {unknown}")
    if not proposal.affected_scope:
        proposal.affected_scope = [workload_id]

    ok = proposal.proposed_action == "review_required" or (
        proposal.proposed_action in ALLOWED_ACTIONS and proposal.requires_approval
    )
    if proposal.proposed_action in ALLOWED_ACTIONS and not errors:
        ok = True

    payload = {
        "proposal_id": f"prop_{uuid.uuid4().hex[:10]}",
        "scenario_id": scenario_id,
        "cutoff": cutoff,
        "workload_id": workload_id,
        "forecast_id": proposal.forecast_id or (known_forecast_id or ""),
        "risk_level": proposal.risk_level,
        "proposed_action": proposal.proposed_action,
        "alternative_actions": proposal.alternative_actions,
        "affected_scope": proposal.affected_scope,
        "evidence_ids": proposal.evidence_ids,
        "rationale": proposal.rationale,
        "uncertainty": proposal.uncertainty,
        "requires_approval": 1 if proposal.requires_approval else 0,
        "simulated_cost": float((score or {}).get("total_cost", 0)),
        "security_impact": float((score or {}).get("security_impact", 0)),
        "disruption_cost": float((score or {}).get("disruption_cost", 0)),
        "review_cost": float((score or {}).get("review_cost", 0)),
        "trace_id": "",
        "created_at": datetime.now(timezone.utc),
        "validation_errors": errors,
        "valid": ok and proposal.proposed_action != "review_required" or bool(errors) is False,
    }
    # Prefer explicit: valid if action allowlisted and approval flag set
    payload["valid"] = (
        proposal.proposed_action in (*ALLOWED_ACTIONS, "review_required")
        and (proposal.requires_approval or proposal.proposed_action == "continue_monitoring")
    )
    return bool(payload["valid"]), errors, payload


def persist_proposal(payload: dict[str, Any], client: ClickHouseClient | None = None) -> str:
    ch = client or get_client()
    row = {k: v for k, v in payload.items() if k not in {"validation_errors", "valid"}}
    ch.insert_dicts(
        "proposals",
        [row],
        columns=[
            "proposal_id",
            "scenario_id",
            "cutoff",
            "workload_id",
            "forecast_id",
            "risk_level",
            "proposed_action",
            "alternative_actions",
            "affected_scope",
            "evidence_ids",
            "rationale",
            "uncertainty",
            "requires_approval",
            "simulated_cost",
            "security_impact",
            "disruption_cost",
            "review_cost",
            "trace_id",
            "created_at",
        ],
    )
    return row["proposal_id"]


def persist_approval(
    proposal_id: str,
    scenario_id: str,
    decision: str,
    reason: str = "",
    actor: str = "operator",
    client: ClickHouseClient | None = None,
) -> str:
    ch = client or get_client()
    approval_id = f"apr_{uuid.uuid4().hex[:10]}"
    ch.insert_dicts(
        "approvals",
        [
            {
                "approval_id": approval_id,
                "proposal_id": proposal_id,
                "scenario_id": scenario_id,
                "decision": decision,
                "reason": reason,
                "decided_at": datetime.now(timezone.utc),
                "actor": actor,
            }
        ],
        columns=[
            "approval_id",
            "proposal_id",
            "scenario_id",
            "decision",
            "reason",
            "decided_at",
            "actor",
        ],
    )
    return approval_id
