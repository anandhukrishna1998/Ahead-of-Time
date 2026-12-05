"""Structured proposal schema for Mistral outputs."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

RiskLevel = Literal["low", "elevated", "high", "critical"]
Action = Literal[
    "continue_monitoring",
    "increase_audit",
    "restrict_scope",
    "pause_sessions",
    "review_required",
]


class Proposal(BaseModel):
    risk_level: RiskLevel = "elevated"
    forecast_id: str = ""
    evidence_ids: list[str] = Field(default_factory=list)
    affected_scope: list[str] = Field(default_factory=list)
    proposed_action: Action = "review_required"
    alternative_actions: list[str] = Field(default_factory=list)
    rationale: str = ""
    uncertainty: str = ""
    requires_approval: bool = True
