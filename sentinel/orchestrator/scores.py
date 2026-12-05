"""Shared Langfuse eval scores for Sentinel agent runs.

Score names are stable so Langfuse project Alerts can filter on them. Prefer these names in Surge
and the batch orchestrator; do not invent alternate spellings.
"""
from __future__ import annotations

# Names used in Langfuse UI → Alerts → Scores (numeric/boolean/categorical).
SCORE_VALIDATION_PASSED = "validation_passed"
SCORE_EVIDENCE_GROUNDED = "evidence_grounded"
SCORE_RUN_COST_USD = "run_cost_usd"
SCORE_LATENCY_S = "latency_s"
SCORE_HUMAN_APPROVAL = "human_approval"
SCORE_SURGE_ALERT_FIRED = "surge_alert_fired"
SCORE_FORECAST_LATENCY_MS = "forecast_latency_ms"
SCORE_SURGE_POSSIBLE = "surge_possible_any_series"


def peak_match_grounded(claimed_q50, claimed_q90, live_q50, live_q90, tol=0.6) -> float:
    """1.0 when prescription peaks match the live Timestral outlook within tol."""
    try:
        if abs(float(claimed_q50) - float(live_q50)) <= tol and abs(float(claimed_q90) - float(live_q90)) <= tol:
            return 1.0
    except (TypeError, ValueError):
        return 0.0
    return 0.0


def evidence_grounded_from_ids(evidence_ids, unknown_ids) -> float:
    """Share of cited evidence IDs that tools actually returned (orchestrator)."""
    if not evidence_ids:
        return 1.0
    return 1.0 - len(unknown_ids) / len(evidence_ids)


def score_trace(lf, trace_id: str, scores: dict, *, comment: str = "") -> None:
    """Write one or more scores onto a Langfuse trace. Never raises into the product path."""
    if not trace_id or not scores:
        return
    try:
        for name, payload in scores.items():
            if payload is None:
                continue
            if isinstance(payload, dict):
                value, data_type = payload["value"], payload.get("data_type")
                note = payload.get("comment", comment)
            else:
                value, data_type, note = payload, None, comment
            kwargs = {"name": name, "value": value, "trace_id": trace_id}
            if data_type:
                kwargs["data_type"] = data_type
            if note:
                kwargs["comment"] = note
            lf.create_score(**kwargs)
    except Exception:
        pass


def conversation_scores(*, validation_passed: bool | None = None, evidence_grounded: float | None = None,
                        run_cost_usd: float | None = None, latency_s: float | None = None,
                        surge_alert_fired: bool | None = None, problems: str = "") -> dict:
    """Build the score dict for a Surge/orchestrator conversation or alert trace."""
    out = {}
    if validation_passed is not None:
        out[SCORE_VALIDATION_PASSED] = {
            "value": 1.0 if validation_passed else 0.0,
            "data_type": "BOOLEAN",
            "comment": problems or ("all checks passed" if validation_passed else "validation failed"),
        }
    if evidence_grounded is not None:
        out[SCORE_EVIDENCE_GROUNDED] = {
            "value": float(evidence_grounded),
            "data_type": "NUMERIC",
            "comment": "1.0 = peaks/evidence match published forecast or tools",
        }
    if run_cost_usd is not None:
        out[SCORE_RUN_COST_USD] = {"value": round(float(run_cost_usd), 6), "data_type": "NUMERIC"}
    if latency_s is not None:
        out[SCORE_LATENCY_S] = {"value": round(float(latency_s), 3), "data_type": "NUMERIC"}
    if surge_alert_fired is not None:
        out[SCORE_SURGE_ALERT_FIRED] = {
            "value": 1.0 if surge_alert_fired else 0.0,
            "data_type": "BOOLEAN",
            "comment": "q90 crossed train p95 for at least one series",
        }
    return out
