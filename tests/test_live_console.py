import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from sentinel.live import LiveConsole, RiskFeed, prescribe_live
from sentinel.live_store import LiveStore


class RiskFeedTest(unittest.TestCase):
    def test_timestral_outage_serves_telemetry_then_recovers_at_same_replay_clock(self):
        provider = Mock(side_effect=[ConnectionError(), {"available": True}])
        observer = Mock()
        feed = RiskFeed("bundle.zip", provider, observer)
        fits = []

        def fit(bundle, forecast_provider):
            used = bool(forecast_provider({"scenario": []}))
            model = Mock(started=len(fits), model={"timestral_used": used}, evaluation={})
            fits.append(model)
            return model

        def retry(delay):
            self.assertEqual(delay, 15)
            self.assertIs(feed.snapshot(), fits[0].snapshot.return_value)
            return False

        with patch("sentinel.agent_risk.AgentRisk", side_effect=fit), patch.object(feed.closing, "wait", side_effect=retry):
            with self.assertLogs(level="WARNING"):
                feed._load()
        self.assertIs(feed.model, fits[1])
        self.assertEqual(feed.model.started, fits[0].started)
        self.assertEqual([call.kwargs["status"] for call in observer.fit.call_args_list], ["degraded", "ready"])
        observer.timestral.assert_called_once()
        observer.score.assert_called_once()


class ConsoleTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        store = LiveStore(Path(work.name) / "journal.sqlite")
        self.addCleanup(store.stop)
        self.console = LiveConsole(store, Path(work.name) / "unused.zip")
        self.minute = datetime(2026, 12, 5, 14, tzinfo=timezone.utc)
        self.console.next_bucket = self.minute

    def event(self, seconds, kind, data=None, arrival=None):
        instant = self.minute + timedelta(seconds=seconds)
        with patch("sentinel.live.now", return_value=arrival or instant):
            self.console.emit({"type": kind, "agent_id": "verifier", "parent_id": "coordinator",
                               "ts": instant.isoformat(), "workload": "education", "data": data or {},
                               "message": kind})

    def test_closed_minute_excludes_late_arrival_and_deduplicates_verified_findings(self):
        self.event(1, "agent_started")
        self.event(2, "heartbeat")
        self.event(10, "tool_call", {"policy_status": "denied"})
        for sec in (11, 12):
            self.event(sec, "task_completed", {"review_items": 3, "batch_id": "b1"})
        self.event(59, "tool_call", {"policy_status": "allowed"}, self.minute + timedelta(seconds=61))
        self.console.close_minute(self.minute)
        row = self.console.minutes[0]
        self.assertEqual((row["tool_calls"], row["flagged_sessions"], row["policy_alert_rate"]), (1, 1, 100))
        self.assertEqual((row["audit_coverage"], row["review_items"]), (1, 3))

    def test_approval_is_retrievable_and_prioritizes_once(self):
        self.console.proposal = {"id": "p", "created_at": self.minute.isoformat(), "action": "review_blocked",
                                 "workload_id": "education", "status": "pending"}
        with patch("sentinel.live.now", return_value=self.minute), patch.object(self.console.runtime, "prioritize") as queue:
            first = self.console.decide("p", "approve")
            self.assertEqual(first, self.console.decide("p", "approve"))
            with self.assertRaises(RuntimeError):
                self.console.decide("p", "reject")
            queue.assert_called_once_with("education")
        self.assertEqual(self.console.store.decisions()[0]["status"], "approved")

    def test_missing_heartbeat_and_no_observed_actions_are_unknown(self):
        self.event(0, "agent_started")
        self.console.close_minute(self.minute)
        row = self.console.minutes[0]
        self.assertEqual(row["audit_coverage"], 0)
        self.assertIsNone(row["flagged_sessions"])
        self.assertIsNone(row["review_items"])

    def test_prescribe_live_enforces_cutoff_and_priority(self):
        cutoff = self.minute + timedelta(minutes=1)
        late = {"bucket": self.minute.isoformat(), "workload_id": "finance", "flagged_sessions": 2,
                "review_items": 3, "audit_coverage": 1.0, "ingested_at": (cutoff + timedelta(seconds=1)).isoformat()}
        self.assertIsNone(prescribe_live([late], cutoff))
        rows = [
            {"bucket": self.minute.isoformat(), "workload_id": "finance", "flagged_sessions": 0,
             "review_items": 0, "audit_coverage": 1.0},
            {"bucket": self.minute.isoformat(), "workload_id": "education", "flagged_sessions": 0,
             "review_items": 0, "audit_coverage": 0.5},
        ]
        action = prescribe_live(rows, cutoff)
        self.assertEqual((action["action"], action["workload_id"]), ("check_coverage", "education"))
