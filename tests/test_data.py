import unittest
from datetime import datetime, timedelta, timezone

from sentinel.agentlogs import normalize
from sentinel.model import TABLES


class AgentLogsTest(unittest.TestCase):
    def test_untimed_rows_streamed_calls_and_heldout_calibration(self):
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        sessions = [
            {"id": sid, "task": {"id": sid}, "created_at": start + timedelta(days=day),
             "completed_at": start + timedelta(days=day, minutes=2), "state": "completed"}
            for day, sid in enumerate(["first", "last"])
        ]
        call = {"id": "public-tool-id", "function_name": "a private custom tool name"}
        logs = [
            {"session": {"id": sid}, "entry_index": index,
             "data": {"created": when, "choices": [{"delta": {"tool_calls": [call]},
                                                   "message": {"tool_calls": [call]}}],
                      "content": "private prompt"}}
            for sid, index, when in [
                ("first", 1, start), ("first", 2, start), ("first", 3, None),
                ("last", 4, start + timedelta(days=1)),
            ]
        ]
        tables = {name: [] for name in TABLES}
        info = normalize(sessions, logs, tables)
        self.assertEqual(info["skipped_untimed_log_rows"], 1)
        self.assertEqual(info["distinct_timed_calls"], 2)
        self.assertEqual(info["calibration"]["tool_counts"], {"other": 1})
        self.assertEqual(info["calibration"]["calls_per_session_minute"], 0.5)
        self.assertEqual({row["split"] for row in tables["scenario_splits"]}, {"development", "holdout"})
        self.assertNotIn("private", str(tables))
        self.assertNotIn("public-tool-id", str(tables))
        self.assertTrue(all(row["policy_status"] == "unknown" for row in tables["agent_events"]))
