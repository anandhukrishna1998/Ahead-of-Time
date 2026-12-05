import sqlite3
import tempfile
import threading
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sentinel.live_store import LiveStore, _deliver
from sentinel.timestral_contract import MODEL


class Mirror:
    """Model the two insert/verify paths, including a lost acknowledgement."""
    def __init__(self):
        self.forecasts = {}
        self.records = {}
        self.forecast_writes = 0
        self.fail_journal = False

    def insert(self, table, rows, column_names, settings):
        assert settings["insert_deduplication_token"]
        if table == "sentinel.forecasts":
            self.forecast_writes += 1
            for row in rows:
                self.forecasts[row[3], row[4], row[6]] = row
        else:
            for row in rows:
                self.records[row[2]] = row
            if self.fail_journal:
                raise TimeoutError("Lost acknowledgement")

    def query(self, sql, parameters):
        if "series_id,target,horizon_step,q10" in sql:
            return SimpleNamespace(result_rows=[(*k, *v[8:11]) for k, v in self.forecasts.items()])
        if "uniqExact((" in sql:
            return SimpleNamespace(first_row=(len(self.forecasts), len(self.forecasts)))
        return SimpleNamespace(first_row=(len(set(parameters["ids"]) & self.records.keys()),))


class LiveStoreTests(unittest.TestCase):
    def test_persistence_bounded_decisions_and_backfill(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "live.sqlite3")
            store = LiveStore(path)
            for _ in range(2):
                store.append("r1", "decision", {"id": "p1", "status": "approved"})
            store.append("r1", "event", {"id": 1})
            self.assertEqual(len(store.decisions()), 1)
            self.assertEqual(store.status()["status"], "local")
            store.stop()
            remote = LiveStore(path, "local-test-config.json")
            self.assertEqual(remote.decisions()[0]["status"], "approved")
            self.assertEqual(remote.status()["pending"], 2)
            remote.stop()

    def test_real_model_rows_are_verified_and_delivery_retries_are_idempotent(self):
        origin = "2026-12-05T14:00:00+00:00"
        point = {"step": 1, "at": "2026-12-05T14:01:00+00:00", "low": 0.1, "estimate": 0.2, "high": 0.3}
        forecast = {"status": "ready", "model": MODEL, "origin": origin, "series": [
            {"target": "review_items", "workload_id": "finance", "points": [point]}]}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "live.sqlite3")
            store = LiveStore(path)
            store.append("r1", "forecast", dict(forecast, model="Persistence baseline"))
            store.append("r1", "forecast", forecast)
            store.stop()
            db = sqlite3.connect(path)
            db.row_factory = sqlite3.Row
            records = db.execute("SELECT * FROM live_journal ORDER BY seq").fetchall()
            db.close()
            mirror = Mirror()
            mirror.fail_journal = True
            with self.assertRaises(TimeoutError):
                _deliver(mirror, records)
            mirror.fail_journal = False
            _deliver(mirror, records)
            self.assertEqual(mirror.forecast_writes, 1)
            self.assertEqual(len(mirror.records), 2)
            row = next(iter(mirror.forecasts.values()))
            self.assertEqual((row[2], row[11]), ("live_records", 0))
            self.assertEqual(row[8:11], [0.1, 0.2, 0.3])

    def test_slow_batch_can_ack_after_stop_without_closing_under_active_worker(self):
        entered, release = threading.Event(), threading.Event()

        def delayed_delivery(_db, _records):
            entered.set()
            release.wait(5)

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "live.sqlite3")
            store = LiveStore(path, "unused-config.json")
            store.append("run", "event", {"id": 1})
            with patch("sentinel.storage.connect", return_value=nullcontext(None)), \
                    patch("sentinel.live_store._deliver", side_effect=delayed_delivery):
                store.start()
                try:
                    self.assertTrue(entered.wait(2))
                    with patch.object(store._thread, "join"):
                        store.stop()
                    self.assertFalse(store._closed)
                finally:
                    release.set()
                    store._thread.join(2)
                    store.stop()
            self.assertTrue(store._closed)
            db = sqlite3.connect(path)
            self.assertEqual(db.execute("SELECT delivered FROM live_journal").fetchone()[0], 1)
            db.close()


if __name__ == "__main__":
    unittest.main()
