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


def fixture_forecasts(cohorts):
    results = {}
    for scenario, sessions in cohorts.items():
        for origin in range(10, sessions[0].minutes - 9):
            # Fixed test inputs with an unrounded band, independent of held-out outcomes.
            m = 2.123456789 if 13 <= origin <= 21 else 0.123456789
            instant = (sessions[0].start + timedelta(minutes=origin)).isoformat()
            results[scenario, "finance", origin] = {
                "origin": instant, "target_start": instant,
                "q10": m - 0.5, "q50": m, "q90": m + 0.75}
    return results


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
        failed = event(row, 9, second=59, lag=2, kind="tool_call", policy="allowed")
        session.observe({**failed, "outcome": "error"})
        self.assertEqual(session.history(10).denials, 1)
        self.assertEqual(session.history(10).peer_denials, 0)
        self.assertEqual((session.history(10).calls, session.history(10).errors, session.history(10).denials_2m),
                         (1, 0, 1))
        self.assertEqual((session.history(11).calls, session.history(11).errors, session.history(11).denials_2m),
                         (4, 1, 3))
        self.assertEqual(session.history(13).denials_2m, 0)
        self.assertEqual(session.denied_count_at(9, 10), 1)
        self.assertEqual(session.denied_count_at(9, 11), 2)
        self.assertIsNone(session.denied_count_at(10, 10))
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
        self.assertIsNone(session.denied_count_at(9, 10))
        self.assertEqual(session.denied_count_at(9, 11), 0)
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
            self.assertEqual(elevated["features"]["other_agents_denied_10m"], 0)
            self.assertEqual(baseline["features"]["other_agents_denied_10m"], 1)
            self.assertEqual(elevated["score_mode"], "telemetry_only")
            self.assertIsNone(elevated["timestral"])
            self.assertGreater(elevated["probability"], risk.baseline)
            self.assertEqual(baseline["status"], "baseline")
            self.assertLess(baseline["probability"], risk.baseline)
            self.assertEqual(risk.snapshot()["as_of"], (START + timedelta(days=1, minutes=14)).isoformat())
            tick[0] = 44  # Origin 32, after the missing heartbeat at minute 31.
            missing = risk.snapshot()["agents"][-1]
            self.assertEqual((missing["status"], missing["coverage"]), ("insufficient_data", 0.9))
            self.assertIsNone(missing["probability"])
            self.assertEqual(missing["score_mode"], "insufficient_data")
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

    def test_exact_forecast_changes_probability_and_missing_rows_select_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bundle.zip"
            make_bundle(path)
            seen = []

            def provider(cohorts):
                seen.append(set(cohorts))
                rows = fixture_forecasts(cohorts)
                del rows["train", "finance", 10]
                del rows["holdout", "finance", 11]
                return rows

            risk = AgentRisk(path, clock=lambda: 0, forecast_provider=provider)
            self.assertEqual(seen, [{"train", "holdout"}])
            self.assertTrue(risk.model["timestral_used"])
            self.assertNotEqual(risk.model["timestral_coefficients"]["asinh_workload_denials_q50"], 0)
            self.assertEqual(risk.model["training_window_counts"], {"all": 52, "with_timestral": 50})
            first = risk.snapshot()["agents"][0]
            self.assertEqual(first["score_mode"], "telemetry_timestral")
            self.assertEqual(first["timestral"]["q50"], 0.123456789)
            self.assertLess(first["timestral"]["q10"], 0)
            cutoff = START + timedelta(days=1, minutes=11)
            second = risk.snapshot_at(cutoff)["agents"]
            telemetry = AgentRisk(path).snapshot_at(cutoff)["agents"]
            self.assertEqual(second, telemetry)
            self.assertEqual(second[0]["score_mode"], "telemetry_only")
            paired = risk.evaluation["forecast_matched"]
            self.assertEqual(risk.evaluation["scored_windows"] - risk.evaluation["timestral_scored_windows"], 2)
            self.assertEqual({m["scored_windows"] for m in paired.values()}, {risk.evaluation["timestral_scored_windows"]})
            self.assertEqual({m["positive_windows"] for m in paired.values()}, {paired["telemetry_only"]["positive_windows"]})
            self.assertIsNotNone(paired["telemetry_only"]["brier"])

            def other_forecast(cohorts):
                rows = provider(cohorts)
                old = rows["holdout", "finance", 10]
                rows["holdout", "finance", 10] = {**old, "q50": 5.5, "q90": 6.0}
                return rows

            changed = AgentRisk(path, clock=lambda: 0, forecast_provider=other_forecast)
            new = changed.snapshot()["agents"][0]
            self.assertEqual(changed.model, risk.model)
            self.assertEqual(new["features"], first["features"])
            self.assertNotEqual(new["probability"], first["probability"])

    def test_invalid_forecast_never_reaches_a_score(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bundle.zip"
            make_bundle(path)
            for change in ({"origin": START.isoformat()}, {"target_start": None},
                           {"q10": 10}, {"q50": float("nan")}, {"q90": True}):
                with self.subTest(change=change):
                    def malformed(cohorts):
                        rows = fixture_forecasts(cohorts)
                        rows["holdout", "finance", 10].update(change)
                        return rows
                    with self.assertRaisesRegex(ValueError, "Timestral"):
                        AgentRisk(path, forecast_provider=malformed)

    def test_alerts_require_agent_telemetry_corroboration_without_replacing_forecast_probability(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bundle.zip"
            make_bundle(path)
            risk = AgentRisk(path, forecast_provider=fixture_forecasts)
            at = lambda minute: risk.snapshot_at(START + timedelta(days=1, minutes=minute))
            for agent in at(13)["agents"]:
                inputs = agent["alert_inputs"]
                self.assertGreater(agent["probability"], agent["alert_threshold"])
                self.assertTrue(inputs["score_above_threshold"])
                self.assertEqual(inputs["telemetry_probability"], inputs["telemetry_threshold"])
                self.assertFalse(inputs["telemetry_above_threshold"])
                self.assertEqual(agent["status"], "baseline")
            self.assertIsNone(at(13)["replay"]["recent_warning_as_of"])
            self.assertEqual(at(15)["agents"][0]["status"], "elevated")
            self.assertIsNone(at(32)["agents"][-1]["alert_inputs"])
            paired = risk.evaluation["forecast_matched"]
            gated, raw = paired["telemetry_timestral"], paired["timestral_ungated"]
            self.assertEqual(gated["brier"], raw["brier"])
            self.assertEqual(gated["scored_windows"], raw["scored_windows"])
            self.assertLess(gated["false_positives"], raw["false_positives"])
            self.assertLess(gated["true_positives"], raw["true_positives"])
            self.assertEqual(gated["false_positives"], risk.evaluation["false_positives"])


if __name__ == "__main__":
    unittest.main()
