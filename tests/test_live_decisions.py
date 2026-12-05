import unittest
from datetime import datetime, timedelta, timezone

from sentinel.live_decisions import BASELINE, LIVE_HORIZONS, decide_live
from sentinel.timestral_contract import MIN_CONTEXT, MODEL


class LiveDecisionsTests(unittest.TestCase):
    cutoff = datetime(2026, 12, 5, 14, 25, tzinfo=timezone.utc)

    def row(self, ago=1, **overrides):
        return {"bucket": (self.cutoff - timedelta(minutes=ago)).isoformat(), "workload_id": "finance",
                "flagged_sessions": 0, "policy_alert_rate": 0.0, "audit_coverage": 1.0,
                "review_items": 0, "tool_calls": 2, **overrides}

    def test_partial_future_and_late_data_never_produce_a_forecast_or_action(self):
        late = self.row(ingested_at=(self.cutoff + timedelta(seconds=1)).isoformat())
        forecast, action = decide_live([self.row(0), self.row(-1), late], self.cutoff)
        self.assertEqual(forecast["status"], "warming_up")
        self.assertEqual(forecast["series"], [])
        self.assertIsNone(action)

    def test_baseline_is_labelled_and_projects_latest_closed_minute(self):
        rows = [self.row(2, review_items=4), self.row(review_items=1), self.row(0, review_items=9)]
        forecast, action = decide_live(rows, self.cutoff)
        self.assertEqual(forecast["model"], BASELINE)
        series = next(s for s in forecast["series"] if s["target"] == "review_items")
        self.assertEqual(series["observed_minutes"], 2)
        self.assertEqual(len(series["points"]), 15)
        self.assertTrue(all(p["estimate"] == 1 and p["low"] is None for p in series["points"]))
        self.assertEqual(series["points"][0]["at"], (self.cutoff + timedelta(minutes=1)).isoformat())
        self.assertEqual(action["action"], "review_findings")
        self.assertEqual(action["id"], decide_live(reversed(rows), self.cutoff)[1]["id"])

    def test_freshness_and_unknown_measurements(self):
        rows = [self.row(2, workload_id="ended"), self.row(2), self.row(review_items=None)]
        forecast, action = decide_live(rows, self.cutoff)
        self.assertFalse(any(s["workload_id"] == "ended" or s["target"] == "review_items"
                             for s in forecast["series"]))
        self.assertIsNone(action)
        with self.assertRaises(ValueError):
            decide_live([self.row(), self.row()], self.cutoff)
        with self.assertRaises(ValueError):
            decide_live([], self.cutoff.replace(tzinfo=None))
        with self.assertRaises(ValueError):
            decide_live([], self.cutoff.replace(second=1))

    def test_model_receives_sparse_grid_and_proposal_uses_real_model_result(self):
        def predict(histories):
            self.assertEqual(histories["finance", "review_items"],
                             [None] * (MIN_CONTEXT - 3) + [2.0, None, 0.0])
            return {k: [[0, 3, 5]] * LIVE_HORIZONS[k[1]] for k in histories}, 35.5

        forecast, action = decide_live([self.row(3, review_items=2), self.row()], self.cutoff, predict=predict)
        self.assertEqual(forecast["model"], MODEL)
        self.assertEqual(forecast["inference_ms"], 35.5)
        self.assertEqual(action["action"], "prepare_review")
        series = next(s for s in forecast["series"] if s["target"] == "review_items")
        self.assertEqual(series["points"][0]["high"], 5)
        self.assertEqual(series["observed_minutes"], 2)

    def test_failed_or_invalid_model_does_not_substitute_forecasts(self):
        def failed(_):
            raise RuntimeError("internal detail")

        def malformed(histories):
            return {k: [[0, 3, 1]] * LIVE_HORIZONS[k[1]] for k in histories}, 1

        for predict in (failed, malformed):
            forecast, action = decide_live([self.row(flagged_sessions=1)], self.cutoff, predict=predict)
            self.assertEqual(forecast["status"], "unavailable")
            self.assertEqual(forecast["series"], [])
            self.assertNotIn("internal detail", forecast["detail"])
            self.assertEqual(action["action"], "review_blocked")

    def test_missing_coverage_has_priority_over_routine_monitoring(self):
        rows = [self.row(), self.row(workload_id="education", audit_coverage=0.5)]
        _, action = decide_live(rows, self.cutoff)
        self.assertEqual((action["action"], action["workload_id"]), ("check_coverage", "education"))


if __name__ == "__main__":
    unittest.main()
