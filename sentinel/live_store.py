"""Local durable journal and retryable ClickHouse delivery for the live console."""
import json
import sqlite3
import threading
import time
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path

from .timestral_contract import MODEL


KINDS = {"event", "minute", "forecast", "prescription", "decision"}
BATCH_SIZE = 200
FLUSH_INTERVAL = 6
LOCAL_HISTORY = 5000
DECISION_HISTORY = 500
FORECAST_COLUMNS = ["forecast_id", "model_id", "source_table", "series_id", "target", "origin_ts",
                    "horizon_step", "target_ts", "q10", "q50", "q90", "is_backtest"]


def _utc(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("A published forecast needs UTC timestamps")
    return stamp.astimezone(timezone.utc)


def _key(*values):
    packed = json.dumps(values, separators=(",", ":"), ensure_ascii=False)
    return sha256(packed.encode("utf-8")).hexdigest()


def _publish_forecast(db, run_id, forecast):
    if forecast.get("model") != MODEL or forecast.get("status") != "ready":
        return
    origin = _utc(forecast["origin"])
    forecast_id = "live_ts_" + _key(run_id, origin.isoformat())
    params = {"id": forecast_id}
    expected = {}
    for series in forecast["series"]:
        for point in series["points"]:
            key = series["workload_id"], series["target"], point["step"]
            if key in expected:
                raise ValueError("Duplicate live forecast step")
            expected[key] = [forecast_id, MODEL, "live_records", *key[:2], origin, key[2], _utc(point["at"]),
                             point["low"], point["estimate"], point["high"], 0]
    if not expected:
        raise ValueError("A verified Timestral forecast requires at least one series")
    existing = db.query("SELECT series_id,target,horizon_step,q10,q50,q90 FROM sentinel.forecasts "
                        "WHERE source_table='live_records' AND forecast_id={id:String}", parameters=params).result_rows
    stored = set()
    for workload, target, step, low, middle, high in existing:
        key = workload, target, step
        if key in stored or key not in expected or expected[key][8:11] != [low, middle, high]:
            raise RuntimeError("Stored live forecast conflicts with the journal")
        stored.add(key)
    missing = sorted(expected.keys() - stored)
    if missing:
        db.insert("sentinel.forecasts", [expected[key] for key in missing], column_names=FORECAST_COLUMNS,
                  settings={"insert_deduplicate": 1, "insert_deduplication_token": _key(forecast_id, missing)})
    counts = db.query("SELECT count(),uniqExact((series_id,target,horizon_step)) FROM sentinel.forecasts "
                      "WHERE source_table='live_records' AND forecast_id={id:String}", parameters=params).first_row
    if tuple(counts) != (len(expected), len(expected)):
        raise RuntimeError("ClickHouse live forecast row verification failed")


def _deliver(db, records):
    """Keep local records pending until both their forecasts and the journal rows verify."""
    for record in records:
        if record["kind"] == "forecast":
            _publish_forecast(db, record["run_id"], json.loads(record["payload"]))
    ids = [r["record_id"] for r in records]
    rows = [[r["run_id"], r["kind"], r["record_id"],
             datetime.fromtimestamp(r["recorded_ms"] / 1000, tz=timezone.utc), r["payload"]] for r in records]
    db.insert("sentinel.live_records", rows,
              column_names=["run_id", "kind", "record_id", "recorded_at", "payload"],
              settings={"insert_deduplicate": 1, "insert_deduplication_token": _key("live_records", ids)})
    # Old buffered rows are sent too, but the table can immediately expire rows over seven days old.
    expires_before = int(time.time()) - 7 * 86400
    expected_ids = [r["record_id"] for r in records if r["recorded_ms"] // 1000 > expires_before]
    if not expected_ids:
        return
    params = {"runs": sorted({r["run_id"] for r in records}), "ids": expected_ids}
    count = db.query("SELECT uniqExact(record_id) FROM sentinel.live_records "
                     "WHERE run_id IN {runs:Array(String)} AND record_id IN {ids:Array(String)}",
                     parameters=params).first_row[0]
    if count != len(expected_ids):
        raise RuntimeError("ClickHouse live journal row verification failed")


class LiveStore:
    def __init__(self, path, clickhouse_config=None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.config = Path(clickhouse_config) if clickhouse_config is not None else None
        self._lock = threading.Lock()
        self._db = sqlite3.connect(self.path, check_same_thread=False, timeout=5)
        self._db.row_factory = sqlite3.Row
        self._db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA synchronous=FULL;
            CREATE TABLE IF NOT EXISTS live_journal(
                seq INTEGER PRIMARY KEY, run_id TEXT NOT NULL, kind TEXT NOT NULL,
                record_id TEXT NOT NULL UNIQUE, recorded_ms INTEGER NOT NULL,
                payload TEXT NOT NULL, delivered INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS live_pending ON live_journal(delivered, seq);
            CREATE INDEX IF NOT EXISTS live_kind ON live_journal(kind, seq);
        """)
        if self.config:
            with self._db:
                self._db.execute("UPDATE live_journal SET delivered=0 WHERE delivered=2")
        self._stop = threading.Event()
        self._thread = None
        self._closed = False
        self._since_prune = 0
        self._status = "connecting" if self.config else "local"
        self._detail = ("Waiting for ClickHouse delivery." if self.config else "Writing to the local SQLite journal.")
        self._last_sync = None

    def start(self):
        if self._closed or self._stop.is_set():
            raise RuntimeError("The live journal is closed")
        if self.config and (self._thread is None or not self._thread.is_alive()):
            self._stop.clear()
            self._thread = threading.Thread(target=self._mirror, daemon=True, name="live-clickhouse")
            self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3)
            if self._thread.is_alive():
                # The worker owns an in-flight batch and will close SQLite after verifying it.
                return
        self._close()

    def _close(self):
        with self._lock:
            if not self._closed:
                self._db.close()
                self._closed = True

    def append(self, run_id, kind, payload):
        if kind not in KINDS or not isinstance(payload, dict) or not run_id:
            raise ValueError("Invalid live journal record")
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        identity = _key(run_id, kind, raw)
        with self._lock, self._db:
            self._db.execute("INSERT OR IGNORE INTO live_journal "
                             "(run_id,kind,record_id,recorded_ms,payload,delivered) VALUES(?,?,?,?,?,?)",
                             (run_id, kind, identity, time.time_ns() // 1_000_000, raw, 2 if self.config is None else 0))
            self._since_prune += 1
            if self._since_prune >= 250:
                self._prune()
        return identity

    def _prune(self):
        # Keep every unsent record, plus a bounded tail of ordinary records and operator decisions.
        for condition, limit in [("kind != 'decision'", LOCAL_HISTORY), ("kind = 'decision'", DECISION_HISTORY)]:
            self._db.execute(f"DELETE FROM live_journal WHERE delivered!=0 AND {condition} AND seq < "
                             f"(SELECT seq FROM live_journal WHERE delivered!=0 AND {condition} "
                             "ORDER BY seq DESC LIMIT 1 OFFSET ?)", (limit - 1,))
        self._since_prune = 0

    def status(self):
        with self._lock:
            count = self._db.execute("SELECT count(*) FROM live_journal WHERE delivered=0").fetchone()[0]
            return {"status": self._status, "detail": self._detail, "pending": count,
                    "last_synced_at": self._last_sync}

    def decisions(self):
        with self._lock:
            rows = self._db.execute("SELECT payload FROM live_journal WHERE kind='decision' "
                                    "ORDER BY seq DESC LIMIT ?", (DECISION_HISTORY,)).fetchall()
        return [json.loads(row[0]) for row in reversed(rows)]

    def _mirror(self):
        try:
            self._sync()
        finally:
            if self._stop.is_set():
                self._close()

    def _sync(self):
        from .storage import connect

        delay = 1
        while not self._stop.is_set():
            try:
                with connect(self.config) as db:
                    while not self._stop.is_set():
                        with self._lock:
                            records = self._db.execute("SELECT * FROM live_journal WHERE delivered=0 "
                                                       "ORDER BY seq LIMIT ?", (BATCH_SIZE,)).fetchall()
                        if records:
                            _deliver(db, records)
                        with self._lock, self._db:
                            if records:
                                self._db.executemany("UPDATE live_journal SET delivered=1 WHERE record_id=?",
                                                     [(r["record_id"],) for r in records])
                                if len(records) == BATCH_SIZE:
                                    self._prune()
                                self._last_sync = datetime.now(timezone.utc).isoformat()
                            self._status = "connected"
                            self._detail = "Connected to ClickHouse. Delivered records are verified after insert."
                        delay = 1
                        if len(records) < BATCH_SIZE:
                            self._stop.wait(FLUSH_INTERVAL)
            except Exception:
                with self._lock:
                    self._status = "retrying"
                    self._detail = "ClickHouse delivery is retrying. Pending records are saved locally."
                self._stop.wait(delay)
                delay = min(30, 2 * delay)
