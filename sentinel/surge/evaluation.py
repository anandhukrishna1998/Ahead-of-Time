"""Deterministic evaluations of operator answers and their tool calls."""

import json
import logging
import re

from langchain_core.messages import ToolMessage
from pydantic import ValidationError

from ..orchestrator.tracing import CostTrackingHandler

ANSWER_GROUNDING = "forecast_answer_grounding"
TOOL_OUTCOME = "tool_call_outcome"

FORECAST_ANSWER_INSTRUCTIONS = (
    "For a current 24-hour demand forecast, copy the relevant peak_summary line verbatim from the "
    "get_surge_outlook result or the forecaster's answer. Use one line per model family. "
    "Keep that line separate from prose, and avoid restating its values or surge classification elsewhere."
)

_FORECAST_CLAIM = re.compile(r"(?im)^\s*(?:[-*]\s+)?(?:\*\*)?forecast\s*:")
_FORECAST_PROSE = re.compile(r"\b(?:forecast peak|peak forecast|q50|q90|surge expected|surge possible)\b", re.I)
_DELEGATE_TOOLS = {"ask_forecaster", "ask_impact_analyst"}
_logger = logging.getLogger(__name__)


def peak_summary(series, outlook):
    """Format the published peak so the agent can quote it without retyping the numbers."""
    _, q50, q90 = outlook["peak_q10_q50_q90"]
    if outlook["surge_expected"]:
        risk = "expected"
    elif outlook["surge_possible"]:
        risk = "possible"
    else:
        risk = "below threshold"
    return (f"Forecast: {series} | {outlook['peak_hour']} UTC | q50 {q50:g} | q90 {q90:g} | "
            f"threshold {outlook['surge_threshold']:g} | {risk}")


def evaluate_forecast_answer(answer, evidence):
    """Score explicit peak claims against tool evidence from the same turn."""
    def normalized(line):
        return " ".join(line.strip().removeprefix("- ").removeprefix("* ").replace("**", "").split()).casefold()

    claims = {normalized(line) for line in answer.splitlines() if _FORECAST_CLAIM.match(line)}
    if claims:
        if claims <= {normalized(line) for line in evidence}:
            return "grounded", "Every quoted peak matches an outlook tool result from this turn"
        return "ungrounded", "At least one quoted peak differs from or lacks an outlook tool result from this turn"
    if evidence or _FORECAST_PROSE.search(answer):
        return "unverified", "The turn contains forecast context but no checkable peak line"
    return "not_applicable", "No current outlook peak was requested from the tool or quoted in the answer"


class SurgeEvaluationHandler(CostTrackingHandler):
    """Collect actual outlook tool results and score each tool observation on completion."""

    def __init__(self, forecast_id):
        super().__init__()
        self.forecast_id = forecast_id
        self.forecast_evidence = set()
        self._tool_names = {}

    def on_tool_start(self, serialized, input_str, *, run_id, **kwargs):
        self._tool_names[run_id] = self.get_langchain_run_name(serialized, **kwargs)
        return super().on_tool_start(serialized, input_str, run_id=run_id, **kwargs)

    def on_tool_end(self, output, *, run_id, **kwargs):
        name = self._tool_names.pop(run_id, None)
        message = output if isinstance(output, ToolMessage) else None
        if message is not None and message.status == "error":
            outcome = "execution_error"
        else:
            content = message.content if message is not None else output
            data = self._tool_data(name, content)
            if data.get("error"):
                outcome = "invalid_input"
            elif name == "propose_prescription" and data.get("status") == "rejected_by_validator":
                outcome = "rejected"
            else:
                outcome = "success"
            if outcome == "success" and name == "get_surge_outlook" and data.get("forecast_id") == self.forecast_id:
                self.forecast_evidence.update(row["peak_summary"] for row in data.get("series", {}).values())
        self._score_tool(run_id, outcome)
        return super().on_tool_end(output, run_id=run_id, **kwargs)

    def on_tool_error(self, error, *, run_id, **kwargs):
        self._tool_names.pop(run_id, None)
        self._score_tool(run_id, "invalid_input" if isinstance(error, ValidationError) else "execution_error")
        return super().on_tool_error(error, run_id=run_id, **kwargs)

    @staticmethod
    def _tool_data(name, content):
        if name in _DELEGATE_TOOLS:
            return {}
        if isinstance(content, str):
            try:
                content = json.loads(content)
            except json.JSONDecodeError:
                return {}
        return content if isinstance(content, dict) else {}

    def _score_tool(self, run_id, outcome):
        observation = self._runs.get(run_id)
        if observation is not None:
            try:
                observation.score(name=TOOL_OUTCOME, value=outcome, data_type="CATEGORICAL")
            except Exception:
                _logger.debug("Could not score Surge tool outcome", exc_info=True)
