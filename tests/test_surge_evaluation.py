import json
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from langchain_core.messages import ToolMessage
from pydantic import ValidationError

from sentinel.orchestrator.tracing import CostTrackingHandler
from sentinel.surge.evaluation import SurgeEvaluationHandler, evaluate_forecast_answer, peak_summary
from sentinel.surge.judge import SCORE, Verdict, judge_trace


OUTLOOK = {
    "peak_hour": "Thu 03 14:00",
    "peak_q10_q50_q90": [5, 12.3, 18.4],
    "surge_threshold": 15,
    "surge_expected": False,
    "surge_possible": True,
}
PEAK = "Forecast: gpt | Thu 03 14:00 UTC | q50 12.3 | q90 18.4 | threshold 15 | possible"


class ForecastAnswerTest(unittest.TestCase):
    def test_validate_only_the_claims_quoted_from_evidence(self):
        self.assertEqual(peak_summary("gpt", OUTLOOK), PEAK)
        scenarios = [
            (PEAK, [PEAK], "grounded"),
            (f"- **{PEAK}**\nI would review capacity before then.", [PEAK], "grounded"),
            (PEAK.replace("gpt", "claude-opus"), [PEAK], "ungrounded"),
            (PEAK.replace("14:00", "15:00"), [PEAK], "ungrounded"),
            (PEAK.replace("12.3", "11.3"), [PEAK], "ungrounded"),
            (PEAK.replace("18.4", "19.4"), [PEAK], "ungrounded"),
            (PEAK.replace("possible", "expected"), [PEAK], "ungrounded"),
            (f"{PEAK}\n{PEAK.replace('gpt', 'claude-opus')}", [PEAK], "ungrounded"),
            (PEAK, [], "ungrounded"),
            ("GPT peaks at 18.4 sessions per hour at q90.", [PEAK], "unverified"),
            ("Hello, I can help with demand questions.", [], "not_applicable"),
        ]
        for answer, evidence, expected in scenarios:
            with self.subTest(answer=answer, evidence=evidence):
                self.assertEqual(evaluate_forecast_answer(answer, evidence)[0], expected)


class ToolEvaluationTest(unittest.TestCase):
    def setUp(self):
        self.handler = SurgeEvaluationHandler("forecast_1")
        for method in ("on_tool_start", "on_tool_end", "on_tool_error"):
            patcher = patch.object(CostTrackingHandler, method)
            self.addCleanup(patcher.stop)
            patcher.start()

    def start_tool(self, name):
        run_id = uuid4()
        self.handler.on_tool_start({"name": name}, "{}", run_id=run_id)
        observation = Mock()
        self.handler._runs[run_id] = observation
        return run_id, observation

    def test_tool_outcomes_and_current_turn_evidence(self):
        scenarios = [
            ("get_surge_outlook", {"forecast_id": "forecast_0", "series": {"all": {"peak_summary": "stale"}}},
             "success", set()),
            ("get_surge_outlook", {"forecast_id": "forecast_1", "series": {"gpt": {"peak_summary": PEAK}}},
             "success", {PEAK}),
            ("get_surge_outlook", {"error": "unknown series"}, "invalid_input", {PEAK}),
            ("ask_forecaster", {"error": "text from a model"}, "success", {PEAK}),
            ("propose_prescription", {"status": "rejected_by_validator"}, "rejected", {PEAK}),
        ]
        for name, result, outcome, expected_evidence in scenarios:
            with self.subTest(name=name, outcome=outcome, result=result):
                run_id, observation = self.start_tool(name)
                message = ToolMessage(content=json.dumps(result), tool_call_id=str(run_id))
                self.handler.on_tool_end(message, run_id=run_id)
                observation.score.assert_called_once_with(name="tool_call_outcome", value=outcome,
                                                          data_type="CATEGORICAL")
                self.assertEqual(self.handler.forecast_evidence, expected_evidence)

    def test_execution_and_schema_errors_are_scored_on_the_tool(self):
        malformed = ValidationError.from_exception_data("Tool arguments", [])
        for error, outcome in ((RuntimeError("tool failed"), "execution_error"), (malformed, "invalid_input")):
            with self.subTest(error=error):
                run_id, observation = self.start_tool("get_surge_outlook")
                self.handler.on_tool_error(error, run_id=run_id)
                observation.score.assert_called_once_with(name="tool_call_outcome", value=outcome,
                                                          data_type="CATEGORICAL")


class JudgeTraceTest(unittest.TestCase):
    def test_opt_in_judge_writes_to_the_source_trace(self):
        client = Mock()
        client.api.observations.get_many.return_value.data = [SimpleNamespace(
            name="surge-chat", input=json.dumps({"message": "What is the GPT peak?"}),
            output=json.dumps({"answer": PEAK, "forecast_evidence": [PEAK]}),
        )]
        client.start_as_current_observation.return_value = nullcontext(Mock())
        with patch("sentinel.surge.judge.propagate_attributes", return_value=nullcontext()), \
                patch("sentinel.surge.judge.CostTrackingHandler"), patch("sentinel.surge.judge.chat") as chat:
            evaluator = chat.return_value.with_structured_output.return_value
            evaluator.invoke.return_value = Verdict(rating="helpful", reason="Answered the peak question.")
            result = judge_trace(client, "trace_1")
        self.assertEqual(result.rating, "helpful")
        client.create_score.assert_called_once_with(name=SCORE, value="helpful", data_type="CATEGORICAL",
                                                    comment=result.reason, trace_id="trace_1",
                                                    score_id=f"{SCORE}-trace_1")

    def test_rejects_non_surge_trace_before_calling_model(self):
        client = Mock()
        client.api.observations.get_many.return_value.data = [SimpleNamespace(name="sentinel-run")]
        with patch("sentinel.surge.judge.chat") as chat, self.assertRaisesRegex(ValueError, "completed surge-chat"):
            judge_trace(client, "trace_1")
        chat.assert_not_called()
        client.create_score.assert_not_called()
