"""As-of Timestral forecasts of the ten-minute workload denial count."""
from collections import defaultdict
from datetime import timedelta
from math import ceil, isfinite
from time import perf_counter, time_ns

from .forecast import predict
from .timestral_contract import MAX_BATCH, MIN_CONTEXT


MINUTE = timedelta(minutes=1)
WINDOW = 10
TARGET = "workload_denied_calls_10m"


def _history(sessions, origin):
    """60 values ending at origin, each a trailing count over ten closed minutes.

    The value at boundary t counts event minutes [t-10, t). The prediction
    ten steps after origin thus covers exactly [origin, origin+10). Rebuild
    past counts at this origin to honor delayed arrivals and telemetry gaps.
    """
    first = origin - MIN_CONTEXT - WINDOW + 1
    counts = [None] * max(0, -first)
    for minute in range(max(0, first), origin):
        total = 0
        for session in sessions:
            count = session.denied_count_at(minute, origin)
            if count is None:
                total = None
                break
            total += count
        counts.append(total)
    history = []
    for start in range(MIN_CONTEXT):
        window = counts[start:start + WINDOW]
        history.append(None if None in window else sum(window))
    return tuple(history)


class RiskTimestral:
    """Build both replay cohorts once using the already-running private model."""

    def __init__(self, endpoint, *, predictor=predict):
        self.endpoint = endpoint
        self.predictor = predictor
        self.statistics = {}

    def __call__(self, sessions_by_scenario):
        start = perf_counter()
        started_ns = time_ns()
        self.statistics = {}
        output = {}
        workload_windows = unique_histories = request_batches = 0
        inference_ms = 0.0
        for scenario, sessions in sessions_by_scenario.items():
            groups = defaultdict(list)
            for session in sessions:
                groups[session.workload].append(session)
            # The pinned univariate model receives only the numeric history.
            # Reuse its exact result for identical contexts within this cohort.
            by_history = {}
            histories = {}
            origins = []
            for workload, roster in groups.items():
                for origin in range(WINDOW, roster[0].minutes - WINDOW + 1):
                    workload_windows += 1
                    history = _history(roster, origin)
                    if all(value is None for value in history):
                        continue
                    key = by_history.get(history)
                    if key is None:
                        key = (len(histories), TARGET)
                        by_history[history] = key
                        histories[key] = history
                    instant = (roster[0].start + origin * MINUTE).isoformat()
                    origins.append(((scenario, workload, origin), instant, key))
            if histories:
                values, latency_ms = self.predictor(self.endpoint, histories, horizons={TARGET: WINDOW})
                if not isfinite(latency_ms) or latency_ms < 0:
                    raise ValueError("Invalid risk forecast inference duration")
                unique_histories += len(histories)
                request_batches += ceil(len(histories) / MAX_BATCH)
                inference_ms += latency_ms
                for index, instant, key in origins:
                    q10, q50, q90 = values[key][WINDOW - 1]
                    output[index] = {"origin": instant, "target_start": instant,
                                     "q10": q10, "q50": q50, "q90": q90}
        self.statistics = {"workload_windows": workload_windows, "predicted_windows": len(output),
                           "unique_histories": unique_histories, "request_batches": request_batches,
                           "inference_ms": inference_ms, "elapsed_ms": round((perf_counter() - start) * 1000, 3),
                           "started_ns": started_ns, "ended_ns": time_ns()}
        return output
