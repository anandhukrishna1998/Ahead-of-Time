"""Streaming layer: replay real AgentLogs sessions into ClickHouse and re-forecast every closed hour.

    agentlogs.sessions (real, Sept 2026 holdout)
      -> Replayer inserts 15-minute slices into agentlogs.live_sessions   (accelerated clock)
      -> materialized view keeps agentlogs.live_hourly current            (per model family + 'all')
      -> on every closed hour, Timestral-28M forecasts the next 24 h      (q10/q50/q90)
      -> agentlogs.live_forecasts keeps every forecast, so revisions can be compared.

Surge threshold per series = 95th percentile of hourly sessions on the training split (before Sept 2026),
fixed before the replay starts.
"""
import json
import logging
import math
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

from ..timestral_contract import CHECKPOINT, MODEL, QUANTILES

ROOT = Path(__file__).resolve().parents[2]
EXPERIMENTS_DIR = ROOT / "data" / "experiments"

SERIES = ["all", "claude-sonnet", "claude-opus", "gpt"]
FAMILIES = SERIES[1:]
CONTEXT_H = 24 * 21
HORIZON_H = 24    # surge alerts, the outlook and prescriptions cover the next 24 hours
FORECAST_H = 48   # Timestral forecasts 48 hours; hours 25-48 are shown on the chart only
SLICE = timedelta(minutes=15)
HOUR = timedelta(hours=1)
DEFAULT_START = datetime(2026, 9, 2, 6, tzinfo=timezone.utc)   # ~20 h before the 3 Sept GPT surge
REPLAY_END = datetime(2026, 9, 29, 19, tzinfo=timezone.utc)

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS agentlogs.live_sessions (
        run_id LowCardinality(String), session_id String, created_at DateTime64(3, 'UTC'),
        model_family LowCardinality(String), is_failed UInt8, is_timed_out UInt8,
        error_category LowCardinality(String), premium_requests Float64,
        replayed_at DateTime64(3, 'UTC') DEFAULT now64(3)
    ) ENGINE = MergeTree ORDER BY (run_id, created_at) TTL toDateTime(replayed_at) + INTERVAL 7 DAY""",
    """CREATE TABLE IF NOT EXISTS agentlogs.live_hourly (
        run_id LowCardinality(String), series_id LowCardinality(String), ts DateTime('UTC'),
        sessions UInt64, failed UInt64, timed_out UInt64, rate_limited UInt64, premium_requests Float64
    ) ENGINE = SummingMergeTree ORDER BY (run_id, series_id, ts)""",
    """CREATE MATERIALIZED VIEW IF NOT EXISTS agentlogs.live_hourly_mv TO agentlogs.live_hourly AS
        SELECT run_id, series_id, toStartOfHour(created_at) AS ts, count() AS sessions,
               sum(is_failed) AS failed, sum(is_timed_out) AS timed_out,
               countIf(error_category = 'rate_limit') AS rate_limited, sum(premium_requests) AS premium_requests
        FROM agentlogs.live_sessions
        ARRAY JOIN [if(model_family IN ('claude-sonnet', 'claude-opus', 'gpt'), model_family, 'other'), 'all'] AS series_id
        GROUP BY run_id, series_id, ts""",
    """CREATE TABLE IF NOT EXISTS agentlogs.live_forecasts (
        run_id LowCardinality(String), origin_ts DateTime('UTC'), series_id LowCardinality(String),
        step UInt8, target_ts DateTime('UTC'), q10 Float32, q50 Float32, q90 Float32, threshold Float32,
        model_id LowCardinality(String), inference_ms Float32, created_at DateTime64(3, 'UTC') DEFAULT now64(3)
    ) ENGINE = MergeTree ORDER BY (run_id, series_id, origin_ts, step) TTL toDateTime(created_at) + INTERVAL 7 DAY""",
]


def ensure_schema(db):
    for statement in SCHEMA:
        db.command(statement)


def thresholds(db):
    rows = db.query("SELECT series_id, quantile(0.95)(sessions) FROM agentlogs.forecast_input "
                    "WHERE split = 'train' GROUP BY series_id").result_rows
    return {s: float(v) for s, v in rows if s in SERIES}


class Stream:
    """Accelerated replay + hourly forecasts. Thread-safe read access through snapshot()/latest()."""

    def __init__(self, on_hour, start=DEFAULT_START, seconds_per_hour=10.0, *, db=None, predictor=None):
        if db is None:
            from ..orchestrator.config import clickhouse
            db = clickhouse()
            ensure_schema(db)
        self.db = db
        self.predictor = predictor or local_quantiles
        self.run_id = "surge_" + uuid.uuid4().hex[:10]
        self.start, self.clock = start, start
        self.seconds_per_hour = seconds_per_hour
        self.on_hour = on_hour
        self.threshold = thresholds(self.db)
        self.lock = threading.Lock()
        self.paused = threading.Event()
        self.stopped = threading.Event()
        self.replayed = 0
        self.forecasts = {}            # origin_ts -> {series: [[q10,q50,q90] x 24]}
        self.actuals = {s: {} for s in SERIES}
        self.inference_ms = 0.0
        self._load_history()
        self._load_sessions()
        self.forecast(self.clock)          # first forecast before anyone reads the state

    def _load_sessions(self):
        self.sessions = self.db.query(
            "SELECT session_id, created_at, model_family, is_failed, is_timed_out, error_category, premium_requests "
            "FROM agentlogs.sessions WHERE created_at >= {a:DateTime64(3)} AND created_at < {b:DateTime64(3)} "
            "ORDER BY created_at", parameters={"a": self.start, "b": REPLAY_END}).result_rows
        # clickhouse-connect treats naive datetimes as local time on insert: make every timestamp UTC-aware.
        self.sessions = [(r[0], r[1].replace(tzinfo=timezone.utc), *r[2:]) for r in self.sessions]
        self.cursor = 0

    def _load_history(self):
        rows = self.db.query(
            "SELECT series_id, ts, sessions FROM agentlogs.forecast_input WHERE ts >= {a:DateTime} AND ts < {b:DateTime}",
            parameters={"a": self.start - timedelta(hours=CONTEXT_H), "b": self.start}).result_rows
        for s, ts, v in rows:
            if s in self.actuals:
                self.actuals[s][ts.replace(tzinfo=timezone.utc)] = float(v)

    # ------------------------------------------------------------------ replay loop
    def run(self, on_error=None):
        while not self.stopped.is_set() and self.clock < REPLAY_END:
            if self.paused.is_set():
                self.stopped.wait(0.2)
                continue
            if self.stopped.wait(self.seconds_per_hour * SLICE / HOUR):
                break
            try:
                self._step()
            except Exception:  # a ClickHouse or model hiccup must not end the replay silently
                logging.exception("Surge replay step failed; retrying")
                if on_error:
                    on_error()
                self.stopped.wait(5)

    def _step(self):
        end = self.clock + SLICE
        cursor, batch = self.cursor, []
        while cursor < len(self.sessions) and self.sessions[cursor][1] < end:
            batch.append([self.run_id, *self.sessions[cursor]])
            cursor += 1
        if batch:
            self.db.insert("agentlogs.live_sessions", batch,
                           column_names=["run_id", "session_id", "created_at", "model_family", "is_failed",
                                         "is_timed_out", "error_category", "premium_requests"])
        with self.lock:
            self.cursor = cursor
            self.replayed += len(batch)
        if end.minute == 0:
            self._read_closed_hour(end - HOUR)
            self.forecast(end)
        with self.lock:
            self.clock = end
        if end.minute == 0:
            self.on_hour(end)

    def _read_closed_hour(self, hour):
        rows = self.db.query("SELECT series_id, sum(sessions) FROM agentlogs.live_hourly WHERE run_id = {r:String} "
                             "AND ts = {h:DateTime} GROUP BY series_id",
                             parameters={"r": self.run_id, "h": hour}).result_rows
        got = dict(rows)
        with self.lock:
            for s in SERIES:
                self.actuals[s][hour] = float(got.get(s, 0))

    # ------------------------------------------------------------------ forecasting
    def forecast(self, origin):
        hours = [origin - HOUR * (CONTEXT_H - i) for i in range(CONTEXT_H)]
        with self.lock:
            context = [[self.actuals[s].get(h) for h in hours] for s in SERIES]
        if any(all(v is None for v in values) for values in context):
            raise ValueError("Missing session history for a surge series")
        q, ms = self.predictor(context)
        if (len(q) != len(SERIES) or any(len(series) != FORECAST_H for series in q)
                or any(len(step) != 3 or not all(math.isfinite(x) for x in step)
                       or not step[0] <= step[1] <= step[2] for series in q for step in series)
                or not math.isfinite(ms) or ms < 0):
            raise ValueError("Invalid surge forecast from Timestral")
        self._store_forecast(origin, q, ms)
        with self.lock:
            self.forecasts[origin] = {s: [[round(x, 2) for x in step] for step in q[i]] for i, s in enumerate(SERIES)}
            self.inference_ms = round(ms, 1)

    def _store_forecast(self, origin, q, ms):
        rows = [[self.run_id, origin, s, step + 1, origin + HOUR * step, *q[i][step], self.threshold[s], MODEL, ms]
                for i, s in enumerate(SERIES) for step in range(FORECAST_H)]
        self.db.insert("agentlogs.live_forecasts", rows,
                       column_names=["run_id", "origin_ts", "series_id", "step", "target_ts", "q10", "q50", "q90",
                                     "threshold", "model_id", "inference_ms"])

    # ------------------------------------------------------------------ read API (used by tools and UI)
    def latest(self):
        with self.lock:
            origin = max(self.forecasts)
            return origin, self.forecasts[origin]

    def outlook(self, series=None, *, forecast=None):
        origin, fc = forecast or self.latest()
        out = {}
        for s in ([series] if series else SERIES):
            q = fc[s]
            thr = self.threshold[s]
            peak = max(range(HORIZON_H), key=lambda i: q[i][2])
            above_q90 = [(origin + HOUR * i).strftime("%a %d %H:00") for i in range(HORIZON_H) if q[i][2] > thr]
            above_q50 = [(origin + HOUR * i).strftime("%a %d %H:00") for i in range(HORIZON_H) if q[i][1] > thr]
            with self.lock:
                last = self.actuals[s].get(origin - HOUR)
            out[s] = {"surge_threshold": round(thr, 1), "last_hour_actual": last,
                      "peak_hour": (origin + HOUR * peak).strftime("%a %d %H:00"),
                      "peak_q10_q50_q90": [round(float(x), 1) for x in q[peak]],
                      "hours_above_threshold_at_q90": above_q90, "hours_above_threshold_at_q50": above_q50,
                      "surge_expected": bool(above_q50), "surge_possible": bool(above_q90)}
        return {"forecast_origin": origin.isoformat(), "forecast_id": f"{self.run_id}@{origin:%Y%m%dT%H}",
                "horizon_hours": HORIZON_H, "forecast_hours": FORECAST_H, "model": "mistralai/Timestral-28M",
                "series": out}

    def revisions(self, series, target):
        """How the forecast for one target hour changed across origins."""
        out = []
        with self.lock:
            for origin in sorted(self.forecasts):
                step = int((target - origin) / HOUR)
                if 0 <= step < FORECAST_H:
                    q10, q50, q90 = self.forecasts[origin][series][step]
                    out.append({"made_at": origin.strftime("%a %d %H:00"), "hours_ahead": step + 1,
                                "q10": q10, "q50": q50, "q90": q90})
        return out

    def recent(self, series, hours=24):
        with self.lock:
            last = self.clock.replace(minute=0)
            return [{"hour": (last - HOUR * (hours - i)).strftime("%a %d %H:00"),
                     "sessions": self.actuals[series].get(last - HOUR * (hours - i))} for i in range(hours)]

    def chart(self, hours_back=24, *, forecast=None, horizon=HORIZON_H):
        origin, fc = forecast or self.latest()
        with self.lock:
            series = {}
            for s in SERIES:
                past = [[(origin - HOUR * (hours_back - i)).isoformat(),
                         self.actuals[s].get(origin - HOUR * (hours_back - i))] for i in range(hours_back)]
                future = [[(origin + HOUR * i).isoformat(), *fc[s][i]] for i in range(min(horizon, FORECAST_H))]
                series[s] = {"threshold": self.threshold[s], "past": past, "forecast": future}
            return {"clock": self.clock.isoformat(), "paused": self.paused.is_set(), "series": series}


def local_quantiles(context, model_root=None):
    import numpy as np
    import torch
    from ..local_timestral import model

    values = np.asarray(context, dtype=np.float32)
    began = time.perf_counter()
    with torch.inference_mode():
        out = model(model_root).forecast(values, prediction_length=FORECAST_H)
        q = torch.stack([out.quantile(x)[:, 0, :] for x in QUANTILES], -1).cpu().numpy()
    return q.tolist(), (time.perf_counter() - began) * 1000


def next_alert(series_outlook, alerted, origin):
    for series in ("claude-opus", "claude-sonnet", "gpt"):
        last = alerted.get(series)
        if series_outlook[series]["surge_possible"] and (last is None or origin - last >= 12 * HOUR):
            return series
    return None


@lru_cache(maxsize=1)
def surge_validation(experiments_dir=EXPERIMENTS_DIR):
    """Load the saved Timestral-28M Surge backtest metrics for 24 h and 48 h horizons."""
    files = {"h24": "covariates_series.json", "h48": "covariates_series48.json"}
    loaded = {}
    for key, filename in files.items():
        path = Path(experiments_dir) / filename
        if not path.is_file():
            return None
        loaded[key] = json.loads(path.read_text(encoding="utf-8"))
    return {
        "source": "AgentLogs Sept 2026 holdout (sessions per hour)",
        "model": MODEL,
        "checkpoint": CHECKPOINT,
        "method": ("Univariate Timestral-28M using 504 hours (21 days) of history at rolling 6-hour origins. "
                   "Surge threshold = 95th percentile of each series on the training split (< Sept 2026)."),
        "limitation": ("Only GPT exceeded its training p95 threshold during the Sept 2026 holdout "
                       "(522 surge hours in 24 h / 1,020 in 48 h); spike precision and recall are 0 where "
                       "no holdout surge occurred."),
        "horizons": {
            key: {"meta": payload["meta"], "series": payload["results"]}
            for key, payload in loaded.items()
        },
    }
