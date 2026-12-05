import json
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from sentinel.orchestrator.__main__ import approve
from sentinel.orchestrator.tools import ensure_agent_outputs
from sentinel.surge.agents import Bus, SurgeAgents
from sentinel.surge.dashboard import ReadOnlyStream
from sentinel.surge.data import DEFAULT_START, FORECAST_H, HOUR, SERIES
from sentinel.surge.service import SurgeService
from tests.test_surge_dashboard import ObservationDB, quantiles


class FakeDB:
    def __init__(self, *, fail_insert=False):
        self.commands = []
        self.inserts = []
        self.fail_insert = fail_insert
        self.rows = [("trace_1", "awaiting_approval", json.dumps({"action": "restrict_scope"}))]

    def command(self, sql):
        self.commands.append(sql)

    def query(self, sql, parameters=None):
        if "quantile(0.95)" in sql and "group by" in sql.lower():
            return SimpleNamespace(result_rows=[("all", False, 10, 5.0, 1.0, 0.5, 1.0)])
        return SimpleNamespace(result_rows=self.rows)

    def insert(self, table, rows, column_names):
        if self.fail_insert:
            raise RuntimeError("ClickHouse unavailable")
        self.inserts.append((table, rows, column_names))


class OrchestratorAndSurgeTests(unittest.TestCase):
    def test_ensure_agent_outputs_creates_table(self):
        db = FakeDB()
        ensure_agent_outputs(db)
        self.assertEqual(len(db.commands), 1)
        self.assertIn("CREATE TABLE IF NOT EXISTS sentinel.agent_outputs", db.commands[0])

    def test_orchestrator_approve_and_reject_statuses(self):
        fake_lf = SimpleNamespace(create_score=lambda **_: None, flush=lambda: None)
        for decision, expected in (("approve", "approved"), ("reject", "rejected")):
            db = FakeDB()
            with patch("sentinel.orchestrator.__main__.clickhouse", return_value=db), \
                    patch("sentinel.orchestrator.__main__.langfuse", return_value=fake_lf):
                result = approve("run_abc", decision, "checked")
            self.assertEqual(result["status"], expected)
            self.assertIn("CREATE TABLE IF NOT EXISTS sentinel.agent_outputs", db.commands[0])
            self.assertEqual(db.inserts[0][0], "sentinel.agent_outputs")
            self.assertEqual(db.inserts[0][1][0][4], expected)

    def test_revisions_hours_ahead_is_one_based(self):
        stream = ReadOnlyStream(lambda _: None, db=ObservationDB(), predictor=quantiles)
        revs = stream.revisions("all", DEFAULT_START)
        self.assertEqual(len(revs), 1)
        self.assertEqual(revs[0]["hours_ahead"], 1)
        revs_next = stream.revisions("all", DEFAULT_START + HOUR)
        self.assertEqual(revs_next[0]["hours_ahead"], 2)

    def test_surge_propose_does_not_publish_prescription_if_db_insert_fails(self):
        stream = ReadOnlyStream(lambda _: None, db=ObservationDB(), predictor=quantiles)
        bus = Bus(stream.run_id)
        db = FakeDB(fail_insert=True)
        with patch("sentinel.surge.agents.clickhouse", return_value=db), \
                patch("sentinel.surge.agents.langfuse", return_value=SimpleNamespace()), \
                patch("sentinel.surge.agents.create_agent", return_value=SimpleNamespace()), \
                patch("sentinel.surge.agents.chat", return_value=SimpleNamespace()):
            agents = SurgeAgents(stream, bus)
        peak_hour = stream.outlook()["series"]["gpt"]["peak_hour"]
        with self.assertRaisesRegex(RuntimeError, "ClickHouse unavailable"):
            agents._propose("gpt", "reroute_overflow", peak_hour, 7.0, 9.0, "peak above threshold", "monitor")
        self.assertEqual(bus.prescriptions, [])

    def test_surge_ask_rejects_empty_mention(self):
        service = SurgeService.__new__(SurgeService)
        service.agents = SimpleNamespace(queue=[], ask=lambda _: None)
        with self.assertRaises(ValueError):
            service.ask("@forecaster   ")

    def test_surge_on_hour_does_not_inject_chat_alerts_or_questions(self):
        stream = ReadOnlyStream(lambda _: None, db=ObservationDB(), predictor=quantiles)
        bus = Bus(stream.run_id)
        with patch("sentinel.surge.agents.clickhouse", return_value=FakeDB()), \
                patch("sentinel.surge.agents.langfuse", return_value=SimpleNamespace()), \
                patch("sentinel.surge.agents.create_agent", return_value=SimpleNamespace()), \
                patch("sentinel.surge.agents.chat", return_value=SimpleNamespace()):
            agents = SurgeAgents(stream, bus)
        agents.on_hour(DEFAULT_START)
        self.assertEqual(len(agents.queue), 0)
        self.assertEqual(list(bus.events), [])


if __name__ == "__main__":
    unittest.main()
