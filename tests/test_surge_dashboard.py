import threading
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import patch

from sentinel.surge.dashboard import DashboardSurge, ReadOnlyStream
from sentinel.surge.data import CONTEXT_H, DEFAULT_START, FORECAST_H, HOUR, SERIES, SLICE, next_alert


class ObservationDB:
    """Only the grouped, read-only AgentLogs queries are available to the dashboard."""

    def query(self, sql, parameters=None):
        if "quantile(0.95)" in sql and "split = 'train'" in sql:
            rows = [(s, 8) for s in SERIES]
        elif "SELECT series_id, ts, sessions" in sql and "ts < {b:DateTime}" in sql:
            assert parameters == {"a": DEFAULT_START - CONTEXT_H * HOUR, "b": DEFAULT_START}
            rows = [(s, DEFAULT_START - HOUR, 1) for s in SERIES]
        elif "toStartOfFifteenMinutes(created_at)" in sql:
            rows = [(DEFAULT_START, "gpt", 2), (DEFAULT_START, "other", 1),
                    (DEFAULT_START + 3 * SLICE, "claude-sonnet", 4), (DEFAULT_START + HOUR, "gpt", 9999)]
        else:
            raise AssertionError(sql)
        return SimpleNamespace(result_rows=rows)


def quantiles(history):
    return [[[2, 7, 9] for _ in range(FORECAST_H)] for _ in SERIES], 23.4


class SurgeDashboardTest(unittest.TestCase):
    def test_closed_hour_matches_session_rollup_and_excludes_future(self):
        contexts, alerts = [], []

        def capture(history):
            contexts.append(history)
            return quantiles(history)

        stream = ReadOnlyStream(alerts.append, db=ObservationDB(), predictor=capture)
        self.assertEqual(len(contexts[0]), 4)
        self.assertEqual(contexts[0][0], [None] * (CONTEXT_H - 1) + [1])
        for _ in range(3):
            stream._step()
        self.assertEqual(len(contexts), 1)
        self.assertEqual(stream.replayed, 3)
        stream._step()
        self.assertEqual(alerts, [DEFAULT_START + HOUR])
        self.assertEqual([s[-1] for s in contexts[-1]], [7, 4, 0, 2])
        self.assertEqual(stream.replayed, 7)
        forecast = stream.chart()["series"]["all"]["forecast"]
        self.assertEqual(len(forecast), 24)
        self.assertEqual(forecast[0], [(DEFAULT_START + HOUR).isoformat(), 2, 7, 9])
        outlook = stream.outlook()["series"]
        self.assertTrue(outlook["gpt"]["surge_possible"])
        self.assertFalse(outlook["gpt"]["surge_expected"])
        last = {s: stream.clock for s in SERIES}
        self.assertIsNone(next_alert(outlook, last, stream.clock + 11 * HOUR))
        self.assertEqual(next_alert(outlook, last, stream.clock + 12 * HOUR), "claude-opus")

    def test_failed_hour_retries_same_origin_without_double_count(self):
        stream = ReadOnlyStream(lambda _: None, db=ObservationDB(), predictor=quantiles)
        for _ in range(3):
            stream._step()
        old = stream.latest()
        with patch.object(stream, "predictor", return_value=([[[3, 2, 1]] * FORECAST_H] * 4, 0)):
            with self.assertRaisesRegex(ValueError, "Invalid surge forecast"):
                stream._step()
        self.assertEqual((stream.clock, stream.replayed), (DEFAULT_START + 3 * SLICE, 3))
        self.assertEqual(stream.latest(), old)
        stream._step()
        self.assertEqual((stream.clock, stream.replayed), (DEFAULT_START + HOUR, 7))

    def test_status_and_read_only_capabilities(self):
        dashboard = DashboardSurge("test-config", "test-python", "test-model")
        self.addCleanup(dashboard.close)
        self.assertEqual(dashboard.summary()["status"], "warming_up")
        self.assertEqual(dashboard.summary()["capabilities"], {"chat": False, "decisions": False})
        self.assertNotIn("outlook", dashboard.summary())
        self.assertEqual(dashboard.agent_map(), ([], []))
        with self.assertRaises(RuntimeError):
            dashboard.ask("hello")
        with self.assertRaises(RuntimeError):
            dashboard.decide("example", "approve")
        dashboard.stream = ReadOnlyStream(dashboard._hour, db=ObservationDB(), predictor=quantiles)
        for _ in range(4):
            dashboard.stream._step()
        summary = dashboard.summary()
        self.assertEqual(summary["status"], "ready")
        self.assertEqual(len(summary["events"]), 1)
        self.assertEqual(summary["events"][0]["type"], "alert")
        self.assertEqual(summary["prescriptions"], [])
        self.assertEqual(summary["outlook"]["forecast_origin"], (DEFAULT_START + HOUR).isoformat())
        self.assertIn("h24", summary["validation"]["horizons"])
        self.assertIn("h48", summary["validation"]["horizons"])
        self.assertEqual(len(summary["validation"]["horizons"]["h24"]["series"]), 4)

    def test_cannot_block_http_startup_on_clickhouse(self):
        dashboard = DashboardSurge("test-config", "test-python", "test-model")
        entered, release = threading.Event(), threading.Event()

        def slow_connect(_):
            entered.set()
            release.wait(5)
            raise OSError("test database unavailable")

        with patch("sentinel.storage.connect", slow_connect):
            try:
                dashboard.start()
                self.assertTrue(entered.wait(2))
                self.assertEqual(dashboard.summary()["status"], "warming_up")
            finally:
                dashboard.close()
                release.set()
                dashboard.thread.join(3)
        self.assertFalse(dashboard.thread.is_alive())

    def test_completed_replay_starts_fresh_after_transient_reload_failure(self):
        dashboard = DashboardSurge("test-config", "test-python", "test-model", seconds_per_hour=0.01)
        self.addCleanup(dashboard.close)
        first_hour = DEFAULT_START + HOUR
        real_run = ReadOnlyStream.run
        starts, ends, between = [], [], []

        def watch_run(stream, on_error):
            starts.append(dashboard.summary())
            if len(starts) > 2:
                self.fail("A closed replay must not start a third pass")
            real_run(stream, on_error)
            ends.append(dashboard.summary())
            if len(ends) == 2:
                dashboard.close()

        def wait_for_retry(delay):
            self.assertGreater(delay, 0)
            between.append(dashboard.summary())
            if len(between) > 1:
                dashboard.close()
            return dashboard.stop.is_set()

        connections = [nullcontext(ObservationDB()), OSError("transient ClickHouse outage"),
                       nullcontext(ObservationDB())]
        with patch("sentinel.storage.connect", side_effect=connections) as connect, \
                patch.object(dashboard.model, "predict", side_effect=quantiles), \
                patch.object(dashboard.stop, "wait", side_effect=wait_for_retry), \
                patch("sentinel.surge.data.REPLAY_END", first_hour), \
                patch.object(ReadOnlyStream, "run", watch_run), self.assertLogs(level="ERROR"):
            dashboard._run()

        self.assertEqual(connect.call_count, 3)
        self.assertEqual([s["cycle"] for s in starts], [1, 2])
        self.assertNotEqual(starts[0]["run_id"], starts[1]["run_id"])
        for start, end in zip(starts, ends):
            self.assertEqual((start["clock"], start["events"], start["replayed"]), (DEFAULT_START.isoformat(), [], 0))
            self.assertEqual((end["clock"], end["replayed"]), (first_hour.isoformat(), 7))
            self.assertEqual(end["events"][0]["type"], "alert")
        self.assertEqual(len(between), 1)
        self.assertEqual((between[0]["status"], between[0]["run_id"], between[0]["cycle"]),
                         ("unavailable", starts[0]["run_id"], 1))
