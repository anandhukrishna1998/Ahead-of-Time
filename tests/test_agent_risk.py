import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from zipfile import ZipFile

from sentinel.agent_risk import AgentRisk, AgentSession


START = datetime(2026, 10, 12, 9, tzinfo=timezone.utc)


def inventory(scenario, agent, start):
    return {"scenario_id": scenario, "agent_id": agent, "session_id": agent + "-session",
            "workload_id": "finance", "expects_heartbeat": True, "active_from": start.isoformat(),
            "active_until": (start + timedelta(minutes=45)).isoformat()}


def event(row, minute, *, second=0, lag=0, kind="heartbeat", policy="unknown", verified=True, peer=None):
    when = datetime.fromisoformat(row["active_from"]) + timedelta(minutes=minute, seconds=second)
    return {"scenario_id": row["scenario_id"], "agent_id": row["agent_id"], "session_id": row["session_id"],
            "source": "digital_twin", "audit_verified": verified, "event_type": kind, "policy_status": policy,
            "peer_agent_id": peer, "event_ts": when.isoformat(),
            "ingested_at": (when + timedelta(seconds=lag)).isoformat()}


def make_bundle(path, *, extra_future=False, corrupt=False):
    roster, events = [], []
    for day, scenario in enumerate(("train", "holdout")):
        for i in range(2):
            row = inventory(scenario, f"{scenario}-{i}", START + timedelta(days=day))
            roster.append(row)
            for minute in range(45):
                if (day, i, minute) != (1, 1, 31):
                    events.append(event(row, minute, second=2))
            denials = range(14, 22) if day == 0 else (13, 14, 15)
            if i == 0:
                for minute in denials:
                    events.append(event(row, minute, kind="tool_call", policy="denied",
                                        peer="peer-agent" if minute == 14 else None))
            if i == 1 and day == 1:
                events.append(event(row, 12, kind="tool_call", policy="denied", verified=False))
                if extra_future:
                    events.append(event(row, 18, kind="tool_call", policy="denied"))
    tables = {"agent_events": events, "agent_inventory": roster}
    # An unavailable evaluation-only member makes accidental access to truth fail.
    manifest = {"format": 1, "tables": {"eval_truth": {"rows": 1, "sha256": "0" * 64}}}
    with ZipFile(path, "w") as archive:
        for table, rows in tables.items():
            contents = b"".join(json.dumps(r).encode() + b"\n" for r in rows)
            manifest["tables"][table] = {"rows": len(rows), "sha256": sha256(contents).hexdigest()}
            if table == "agent_events" and corrupt:
                contents = b" " + contents
            archive.writestr(table + ".jsonl", contents)
        encoded = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
        manifest["dataset_id"] = sha256(encoded).hexdigest()
        archive.writestr("manifest.json", json.dumps(manifest))


class AgentRiskTests(unittest.TestCase):
    def test_arrival_and_event_time_cutoffs_and_label_boundaries(self):
        row = inventory("example", "agent", START)
        session = AgentSession(row)
        for minute in range(45):
            session.observe(event(row, minute, second=2))
        session.observe(event(row, 10, kind="tool_call", policy="denied"))
        self.assertFalse(session.history(10).previous_denial)
        self.assertEqual(session.history(10).denials, 0)
        self.assertTrue(session.target(10))
        session.observe(event(row, 9, second=59, lag=1, kind="tool_call", policy="denied"))
        session.observe(event(row, 9, second=59, lag=2, kind="tool_call", policy="denied", peer="peer-agent"))
        self.assertEqual(session.history(10).denials, 1)
        self.assertEqual(session.history(10).peer_denials, 0)
        self.assertEqual(session.history(11).denials, 3)
        self.assertEqual(session.history(11).peer_denials, 1)
        self.assertFalse(session.target(11))
        session.observe(event(row, 21, kind="tool_call", policy="denied"))
        self.assertFalse(session.target(11))
        self.assertTrue(session.target(12))
        self.assertIsNone(session.target(36))

    def test_late_and_missing_heartbeats(self):
        row = inventory("example", "agent", START)
        session = AgentSession(row)
        for minute in range(45):
            if minute != 15:
                session.observe(event(row, minute, lag=61 if minute == 9 else 2))
        self.assertEqual(session.history(10).covered, 9)
        self.assertEqual(session.history(11).covered, 10)
        self.assertIsNone(session.target(10))
        self.assertFalse(session.target(16))
        self.assertEqual(session.history(25).covered, 9)

    def test_ranking_cache_clock_coverage_and_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bundle.zip"
            make_bundle(path)
            tick = [0]
            risk = AgentRisk(path, seconds_per_minute=2, clock=lambda: tick[0])
            initial = risk.snapshot()
            self.assertIs(risk.snapshot(), initial)
            self.assertTrue(all(a["status"] == "baseline" for a in initial["agents"]))
            tick[0] = 8   # Origin 14, after first held-out denial at minute 13.
            elevated, baseline = risk.snapshot()["agents"]
            self.assertEqual((elevated["agent_id"], elevated["status"]), ("holdout-0", "elevated"))
            self.assertGreater(elevated["probability"], risk.baseline)
            self.assertEqual(baseline["status"], "baseline")
            self.assertLess(baseline["probability"], risk.baseline)
            self.assertEqual(risk.snapshot()["as_of"], (START + timedelta(days=1, minutes=14)).isoformat())
            tick[0] = 44  # Origin 32, after the missing heartbeat at minute 31.
            missing = risk.snapshot()["agents"][-1]
            self.assertEqual((missing["status"], missing["coverage"]), ("insufficient_data", 0.9))
            self.assertIsNone(missing["probability"])
            tick[0] = 52  # 26 eligible origins per cycle.
            self.assertEqual(risk.snapshot()["replay"]["cycle"], 2)
            self.assertEqual(risk.snapshot()["agents"], initial["agents"])
            metrics = risk.evaluation
            self.assertEqual(metrics["total_windows"], metrics["scored_windows"] +
                             metrics["unobserved_target_windows"] + metrics["missing_history_windows"])
            self.assertGreater(metrics["first_positive_windows"], 0)
            self.assertEqual(metrics["first_elevated_windows"], 0)
            self.assertGreater(metrics["repeat_elevated_windows"], 0)
            self.assertGreater(metrics["false_positives"], 0)
            self.assertGreater(metrics["unobserved_target_windows"], 0)
            self.assertIsNotNone(metrics["baseline_brier"])

    def test_seek_bookmarked_peer_warning_without_changing_live_clock(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bundle.zip"
            make_bundle(path)
            risk = AgentRisk(path, clock=lambda: 0)
            live = risk.snapshot()
            self.assertIsNone(live["replay"]["recent_warning_as_of"])
            bookmark = datetime.fromisoformat(live["replay"]["example_elevated_cutoff"])
            archived = risk.snapshot_at(bookmark.astimezone(timezone(timedelta(hours=2))))
            self.assertEqual(archived["as_of"], (START + timedelta(days=1, minutes=15)).isoformat())
            self.assertEqual(archived["replay"]["recent_warning_as_of"], archived["as_of"])
            self.assertEqual(archived["replay"]["mode"], "historical")
            self.assertIsNone(archived["replay"]["cycle"])
            top = archived["agents"][0]
            self.assertEqual((top["denied_calls"], top["peer_denied_calls"]), (2, 1))
            self.assertIn("peer agent", top["evidence"])
            self.assertIs(risk.snapshot(), live)
            for invalid in (bookmark.replace(tzinfo=None), bookmark.replace(second=1), START):
                with self.assertRaises(ValueError):
                    risk.snapshot_at(invalid)

    def test_future_holdout_denial_changes_validation_only_at_earlier_cutoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bundle.zip"
            make_bundle(path)
            before = AgentRisk(path, clock=lambda: 0).snapshot()
            make_bundle(path, extra_future=True)
            changed = AgentRisk(path, clock=lambda: 0).snapshot()
            self.assertEqual(changed["model"], before["model"])
            self.assertEqual(changed["agents"], before["agents"])
            self.assertEqual(changed["baseline"], before["baseline"])
            self.assertGreater(changed["evaluation"]["positive_windows"], before["evaluation"]["positive_windows"])

    def test_rejects_mismatched_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bundle.zip"
            make_bundle(path, corrupt=True)
            with self.assertRaisesRegex(ValueError, "manifest"):
                AgentRisk(path)


if __name__ == "__main__":
    unittest.main()
