"""Read-only AgentLogs surge replay for the private EC2 dashboard."""
import json
import logging
import subprocess
import sys
import threading
from collections import deque
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

from .data import DEFAULT_START, FAMILIES, FORECAST_H, HOUR, REPLAY_END, SERIES, SLICE, Stream, local_quantiles, next_alert, surge_validation


class ReadOnlyStream(Stream):
    """Keep the original forecast clock and series, using aggregated session counts instead of a second event store."""

    def _load_sessions(self):
        if set(self.threshold) != set(SERIES):
            raise ValueError("Missing training thresholds for surge forecasts")
        rows = self.db.query(
            """SELECT toStartOfFifteenMinutes(created_at) AS bucket,
                      if(model_family IN ('claude-sonnet', 'claude-opus', 'gpt'), model_family, 'other') AS family,
                      count()
               FROM agentlogs.sessions WHERE created_at >= {a:DateTime64(3)} AND created_at < {b:DateTime64(3)}
               GROUP BY bucket, family""", parameters={"a": self.start, "b": REPLAY_END}).result_rows
        if not rows:
            raise ValueError("No AgentLogs sessions were found in the replay period")
        self.buckets = {}
        for ts, family, count in rows:
            bucket = self.buckets.setdefault(ts.replace(tzinfo=timezone.utc), {})
            bucket["all"] = bucket.get("all", 0) + count
            if family in FAMILIES:
                bucket[family] = count

    def _step(self):
        start = self.clock
        end = start + SLICE
        if end.minute == 0:
            # Only the four closed buckets enter this origin, including zero-volume hours.
            counts = [self.buckets.get(end - SLICE * i, {}) for i in range(1, 5)]
            with self.lock:
                for s in SERIES:
                    self.actuals[s][end - HOUR] = float(sum(bucket.get(s, 0) for bucket in counts))
            self.forecast(end)
        with self.lock:
            self.clock = end
            self.replayed += self.buckets.get(start, {}).get("all", 0)
        if end.minute == 0:
            self.on_hour(end)

    def _store_forecast(self, origin, q, ms):
        pass  # Stream.forecast publishes the verified result in memory.


class ModelWorker:
    """Reuse the on-host CPU environment and pinned weights without importing torch in the web service."""

    def __init__(self, executable, model_root):
        self.executable, self.model_root = executable, model_root
        self.lock = threading.Lock()
        self.process = None
        self.closed = False

    def predict(self, history):
        # A single replay thread calls predict. close() may interrupt it during shutdown.
        with self.lock:
            if self.closed:
                raise RuntimeError("Surge model worker has stopped")
            if self.process is None or self.process.poll() is not None:
                self._discard()
                self.process = subprocess.Popen(
                    [str(self.executable), "-u", "-m", "sentinel.surge.dashboard", str(self.model_root)],
                    cwd=Path(__file__).resolve().parents[2], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    text=True, encoding="utf-8")
            proc = self.process
        timer = threading.Timer(90, proc.kill)
        timer.daemon = True
        timer.start()
        try:
            proc.stdin.write(json.dumps(history, allow_nan=False) + "\n")
            proc.stdin.flush()
            return json.loads(proc.stdout.readline(65536))
        except (ValueError, OSError):
            with self.lock:
                self._discard()
            raise RuntimeError("The on-host Timestral worker could not return a forecast") from None
        finally:
            timer.cancel()

    def _discard(self):
        proc, self.process = self.process, None
        if proc is not None:
            proc.kill()
            proc.wait()
            proc.stdin.close()
            proc.stdout.close()

    def close(self):
        with self.lock:
            self.closed = True
            self._discard()


class DashboardSurge:
    def __init__(self, config_path, model_python, model_root, seconds_per_hour=10.0):
        if seconds_per_hour <= 0:
            raise ValueError("Surge replay pace must be positive")
        self.config_path, self.seconds_per_hour = config_path, seconds_per_hour
        self.model = ModelWorker(model_python, model_root)
        self.lock, self.stop = threading.Lock(), threading.Event()
        self.stream, self.thread = None, None
        self.cycle = 0
        self.status = "warming_up"
        self.events = deque(maxlen=30)
        self.alerted = {}

    def start(self):
        with self.lock:
            if self.thread is None:
                self.thread = threading.Thread(target=self._run, name="surge-dashboard", daemon=True)
                self.thread.start()

    def _set_status(self, status):
        with self.lock:
            self.status = status

    def _run(self):
        from ..storage import connect
        while not self.stop.is_set():
            try:
                with connect(self.config_path) as db:
                    stream = ReadOnlyStream(self._hour, DEFAULT_START, self.seconds_per_hour,
                                            db=db, predictor=self.model.predict)
                with self.lock:
                    if self.stop.is_set():
                        return
                    self.stream = stream
                    self.cycle += 1
                    self.events.clear()
                    self.alerted.clear()
                    self.status = "ready"
                stream.run(on_error=lambda: self._set_status("unavailable"))
                if self.stop.is_set():
                    return
                # The final forecast remains associated with the completed pass
                # until the next pass has loaded its first Timestral forecast.
                self._set_status("warming_up")
            except Exception:
                if self.stop.is_set():
                    return
                logging.exception("Could not initialize the AgentLogs surge replay")
                self._set_status("unavailable")
                self.stop.wait(30)

    def _hour(self, origin):
        outlook = self.stream.outlook()["series"]
        series = next_alert(outlook, self.alerted, origin)
        with self.lock:
            self.status = "ready"
            if series:
                self.alerted[series] = origin
                o = outlook[series]
                self.events.append({"ts": datetime.now(timezone.utc).isoformat(), "type": "alert",
                                    "agent_id": "stream_replayer", "to": None, "final": False,
                                    "text": f"{series} q90 exceeds {o['surge_threshold']} sessions/h at "
                                            f"{o['hours_above_threshold_at_q90'][0]} UTC."})

    def summary(self):
        with self.lock:
            stream, status, events, cycle = self.stream, self.status, list(self.events), self.cycle
        result = {"status": status, "cycle": cycle, "capabilities": {"chat": False, "decisions": False},
                  "source": "AgentLogs historical session replay", "seconds_per_hour": self.seconds_per_hour,
                  "validation": surge_validation()}
        if stream:
            latest = stream.latest()
            result.update(stream.chart(forecast=latest), run_id=stream.run_id, outlook=stream.outlook(forecast=latest),
                          replayed=stream.replayed, inference_ms=stream.inference_ms, busy="", events=events,
                          prescriptions=[],
                          detail=stream.chart(hours_back=168, forecast=latest, horizon=FORECAST_H)["series"])
        return result

    def agent_map(self):
        return [], []

    def ask(self, text):
        raise RuntimeError("This dashboard runs the forecast-only Surge replay.")

    def decide(self, prescription_id, decision):
        raise RuntimeError("The forecast-only Surge replay has no prescriptions to approve.")

    def close(self):
        self.stop.set()
        with self.lock:
            if self.stream:
                self.stream.stopped.set()
        self.model.close()


if __name__ == "__main__":
    import torch
    torch.set_num_threads(1)
    for line in sys.stdin:
        with redirect_stdout(sys.stderr):
            values = local_quantiles(json.loads(line), Path(sys.argv[1]))
        print(json.dumps(values, allow_nan=False), flush=True)
