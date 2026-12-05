import unittest
from datetime import datetime, timedelta, timezone

from sentinel.forecast import build_series


class ForecastWindowTests(unittest.TestCase):
    def setUp(self):
        self.cutoff = datetime(2026, 10, 13, 11, 15, tzinfo=timezone.utc)

    def row(self, minutes_ago, workload="active"):
        return {"bucket": self.cutoff - timedelta(minutes=minutes_ago), "workload_id": workload,
                "flagged_sessions": 0, "policy_alert_rate": None, "audit_coverage": 1.0}

    def test_preserves_missing_minutes_observed_zeros_and_active_scope(self):
        series = build_series([self.row(3), self.row(1), self.row(3, "ended")], self.cutoff, 60)
        self.assertEqual(series["active", "flagged_sessions"][-3:], [0.0, None, 0.0])
        self.assertEqual(series["active", "audit_coverage"][-3:], [1.0, None, 1.0])
        self.assertNotIn(("active", "policy_alert_rate"), series)
        self.assertNotIn(("ended", "flagged_sessions"), series)

    def test_rejects_future_or_duplicate_buckets(self):
        for rows in ([self.row(0)], [self.row(1), self.row(1)]):
            with self.assertRaises(ValueError):
                build_series(rows, self.cutoff, 60)
