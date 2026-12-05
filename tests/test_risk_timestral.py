import unittest
from datetime import datetime, timedelta, timezone

from sentinel.risk_timestral import MIN_CONTEXT, TARGET, WINDOW, RiskTimestral, _history


START = datetime(2026, 10, 12, 9, tzinfo=timezone.utc)


class MinuteSource:
    """Verified per-minute counts visible after an optional arrival delay."""
    minutes = 75
    start = START

    def __init__(self, workload, denied=None, missing=()):
        self.workload = workload
        self.denied = denied or {}
        self.missing = missing

    def denied_count_at(self, minute, origin):
        assert 0 <= minute < origin
        if minute in self.missing:
            return None
        return sum(arrival <= origin for arrival in self.denied.get(minute, ()))


class RiskTimestralTest(unittest.TestCase):
    def test_histories_align_to_closed_minutes_and_mask_incomplete_roster(self):
        first = MinuteSource("work", {0: [1, 11], 9: [10], 10: [10.5]})
        self.assertEqual(_history([first], 10), (None,) * 59 + (2,))
        self.assertEqual(_history([first], 11), (None,) * 58 + (3, 2))
        second = MinuteSource("work", {9: [10]}, missing=(1,))
        # A full trailing ten-minute window requires visibility for every agent.
        self.assertEqual(_history([first, second], 11), (None,) * MIN_CONTEXT)
        self.assertEqual(_history([first, second], 12)[-2:], (None, 3))

    def test_unique_histories_use_exact_target_step_and_score_origin(self):
        calls = []

        def verify_predict(endpoint, histories, horizons):
            self.assertEqual(endpoint, {"test": True})
            self.assertEqual(horizons, {TARGET: WINDOW})
            self.assertTrue(all(len(s) == MIN_CONTEXT for s in histories.values()))
            calls.append(len(histories))
            return {key: [[step - 2.25, step + 0.123456, step + 3.75] for step in range(1, WINDOW + 1)]
                    for key in histories}, 12.5

        provider = RiskTimestral({"test": True}, predictor=verify_predict)
        result = provider({"early": [MinuteSource("news"), MinuteSource("finance")],
                           "late": [MinuteSource("news")]})
        record = result["early", "finance", 10]
        self.assertEqual(record, {"origin": (START + timedelta(minutes=10)).isoformat(),
                                  "target_start": "2026-10-12T09:10:00+00:00",
                                  "q10": 7.75, "q50": 10.123456, "q90": 13.75})
        self.assertEqual(result["early", "news", 10], record)
        self.assertEqual(len(result), 3 * (75 - 2 * WINDOW + 1))
        self.assertEqual(len(calls), 2)
        self.assertLess(sum(calls), len(result))
        self.assertEqual(provider.statistics["inference_ms"], 25)
        self.assertEqual(provider.statistics["predicted_windows"], len(result))

    def test_no_model_call_or_imputed_zeros_for_fully_unobserved_history(self):
        def unexpected(*args, **kwargs):
            self.fail("An all-missing series must not reach Timestral")
        provider = RiskTimestral({}, predictor=unexpected)
        self.assertEqual(provider({"only": [MinuteSource("work", missing=range(75))]}), {})
        self.assertEqual(provider.statistics["workload_windows"], 56)
        self.assertEqual(provider.statistics["request_batches"], 0)
