"""Private Langfuse spans for the risk replay. Only aggregate measurements cross the boundary."""
import argparse
import base64
from collections import OrderedDict, deque
from datetime import datetime, timedelta, timezone
from http.client import HTTPException, HTTPSConnection
import json
import math
from pathlib import Path
import re
from secrets import token_hex
from threading import Condition, Thread
import time
from urllib.parse import urlencode, urlsplit

from .timestral_contract import CHECKPOINT, MODEL


_KEYS = {"LANGFUSE_BASE_URL", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"}
_FIT = "sentinel-agent-risk.fit"
_SCORE = "sentinel-agent-risk.score"
_TIMESTRAL = "sentinel-agent-risk.timestral"
_MODEL_VERSION = "Multivariable denial risk v2"
_EVALUATION = (
    "total_windows", "scored_windows", "positive_windows", "true_positives", "false_positives",
    "first_positive_windows", "first_elevated_windows", "repeat_positive_windows",
    "repeat_elevated_windows", "missing_history_windows", "unobserved_target_windows",
    "brier", "baseline_brier", "timestral_scored_windows",
)
_FORECAST = (
    "unique_histories", "request_batches", "workload_windows", "predicted_windows",
    "inference_ms", "elapsed_ms",
)


class LangfuseTransport:
    def __init__(self, config):
        if (not isinstance(config, dict) or set(config) != _KEYS or
                not all(isinstance(v, str) and v.strip() for v in config.values())):
            raise ValueError("A dedicated Langfuse credentials file is required")
        origin = urlsplit(config["LANGFUSE_BASE_URL"])
        if (origin.scheme != "https" or not origin.hostname or origin.username is not None
                or origin.password is not None or origin.query or origin.fragment or origin.path.strip("/")):
            raise ValueError("An HTTPS Langfuse origin is required")
        self.origin = origin
        token = (config["LANGFUSE_PUBLIC_KEY"] + ":" + config["LANGFUSE_SECRET_KEY"]).encode()
        self._authorization = "Basic " + base64.b64encode(token).decode("ascii")

    @classmethod
    def from_file(cls, path):
        return cls(json.loads(Path(path).read_text(encoding="utf-8-sig")))

    def _request(self, method, path, body=None):
        headers = {"Authorization": self._authorization, "Accept": "application/json"}
        if body is not None:
            headers.update({"Content-Type": "application/json", "x-langfuse-ingestion-version": "4"})
        conn = HTTPSConnection(self.origin.hostname, self.origin.port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers)
            response = conn.getresponse()
            if response.status != 200:
                raise _HTTPFailure(response.status)
            data = response.read(65537)
            if len(data) > 65536:
                raise ValueError("Langfuse response exceeded limit")
            return json.loads(data) if data else {}
        finally:
            conn.close()

    def send(self, spans):
        scope = {"scope": {"name": "sentinel.agent_risk"}, "spans": spans}
        resource = {"attributes": [_attribute("service.name", "sentinel-agent-risk")]}
        payload = {"resourceSpans": [{"resource": resource, "scopeSpans": [scope]}]}
        reply = self._request("POST", "/api/public/otel/v1/traces", json.dumps(payload).encode())
        if (not isinstance(reply, dict) or reply.get("error")
                or int(reply.get("partialSuccess", {}).get("rejectedSpans", 0))):
            raise RuntimeError("Langfuse rejected spans")

    def verify(self, trace_id, *, require_timestral=False):
        """Return a project-private trace link only for an indexed risk trace."""
        if not re.fullmatch(r"[a-f0-9]{32}", trace_id):
            raise ValueError("Invalid trace ID")
        end = datetime.now(timezone.utc) + timedelta(minutes=1)
        query = urlencode({"traceId": trace_id, "fields": "core,basic", "limit": 10,
                           "fromStartTime": (end - timedelta(days=7)).isoformat(),
                           "toStartTime": end.isoformat()})
        page = self._request("GET", "/api/public/v2/observations?" + query)
        rows = [r for r in page["data"] if r.get("traceId") == trace_id]
        roots = [r for r in rows if r.get("name") in {_FIT, _SCORE, _TIMESTRAL}
                 and not r.get("parentObservationId")]
        if len(roots) != 1:
            return None
        root = roots[0]
        child = any(r.get("name") == _TIMESTRAL and r.get("parentObservationId") == root.get("id")
                    for r in rows if root.get("id"))
        if require_timestral and (root["name"] != _FIT or not child):
            return None
        verified = {"trace_id": trace_id, "observation": root["name"], "timestral_child": child}
        project = root.get("projectId")
        if isinstance(project, str) and re.fullmatch(r"[A-Za-z0-9_-]+", project):
            verified["trace_url"] = f"https://{self.origin.netloc}/project/{project}/traces/{trace_id}"
        return verified


class _HTTPFailure(RuntimeError):
    def __init__(self, status):
        super().__init__(f"Langfuse returned HTTP {status}")
        self.status = status


def _attribute(key, value):
    return {"key": key, "value": {"stringValue": str(value)}}


def _numbers(source, names):
    return {k: source[k] for k in names if type(source.get(k)) in (int, float)
            and math.isfinite(source[k]) and source[k] >= 0}


class RiskObserver:
    def __init__(self, transport, *, capacity=32):
        self.transport = transport
        self._capacity = capacity
        self._session = token_hex(16)
        self._pending = deque()
        self._seen = OrderedDict()
        self._condition = Condition()
        self._closing = False
        self._status = {"acknowledged": 0, "failed": 0, "dropped": 0, "last_trace_id": None,
                        "fit_trace_id": None, "score_trace_id": None}
        self._thread = Thread(target=self._deliver, name="risk-langfuse", daemon=True)
        self._thread.start()

    @classmethod
    def from_file(cls, path):
        return cls(LangfuseTransport.from_file(path))

    def _span(self, name, status, metrics, elapsed_ms, *, parent=None, bounds=None):
        trace_name = parent["name"] if parent else name
        trace_id = parent["traceId"] if parent else token_hex(16)
        if bounds is None:
            end = time.time_ns()
            bounds = end - int(elapsed_ms * 1_000_000), end
        level = {"ready": "DEFAULT", "degraded": "WARNING", "error": "ERROR"}[status]
        attributes = [_attribute("langfuse.trace.name", trace_name),
                      _attribute("langfuse.session.id", self._session),
                      _attribute("langfuse.environment", "sentinel"),
                      _attribute("langfuse.version", _MODEL_VERSION),
                      _attribute("langfuse.observation.type", "span"),
                      _attribute("langfuse.observation.level", level),
                      _attribute("langfuse.observation.metadata.status", status)]
        attributes.extend(_attribute("langfuse.observation.metadata." + k, v) for k, v in metrics.items())
        span = {"traceId": trace_id, "spanId": token_hex(8), "name": name, "kind": 1,
                "startTimeUnixNano": str(bounds[0]), "endTimeUnixNano": str(bounds[1]),
                "status": {"code": 2 if status == "error" else 1}, "attributes": attributes}
        if parent:
            span["parentSpanId"] = parent["spanId"]
        return span

    def timestral(self, *, status, elapsed_ms, forecast_count):
        """Instrument a separately timed model invocation (e.g. a failed attempt)."""
        status = status if status in ("ready", "degraded") else "error"
        counts = _numbers({"forecast_count": forecast_count}, ["forecast_count"])
        counts.update(model=MODEL, checkpoint=CHECKPOINT)
        return self._submit([self._span(_TIMESTRAL, status, counts, elapsed_ms)])

    def fit(self, *, status, elapsed_ms, evaluation, timestral_used, forecast_stats=None):
        status = status if status in ("ready", "degraded") else "error"
        stats = forecast_stats or {}
        metrics = _numbers(evaluation, _EVALUATION)
        matched = evaluation.get("forecast_matched", {})
        for model in ("telemetry_timestral", "timestral_ungated", "telemetry_only", "recurrence_v1"):
            comparison = _numbers(matched.get(model, {}), ("scored_windows", "brier", "true_positives",
                                                          "false_positives"))
            metrics.update({f"matched_{model}_{key}": value for key, value in comparison.items()})
        metrics.update(_numbers(stats, _FORECAST))
        metrics["timestral_used"] = timestral_used is True
        root = self._span(_FIT, status, metrics, elapsed_ms)
        spans = [root]
        start, end = stats.get("started_ns"), stats.get("ended_ns")
        if (metrics.get("request_batches", 0) > 0 and metrics.get("predicted_windows", 0) > 0 and
                type(start) is int and type(end) is int and 0 < start <= end):
            forecast = _numbers(stats, _FORECAST)
            forecast.update(model=MODEL, checkpoint=CHECKPOINT)
            spans.append(self._span(_TIMESTRAL, "ready", forecast, 0, parent=root, bounds=(start, end)))
        return self._submit(spans)

    def score(self, snapshot, *, elapsed_ms):
        if snapshot.get("status") != "ready":
            return None
        cutoff = datetime.fromisoformat(snapshot["as_of"])
        if cutoff.utcoffset() is None or cutoff.second or cutoff.microsecond:
            return None
        counts = dict.fromkeys(("baseline", "elevated", "insufficient_data"), 0)
        paths = {"telemetry_timestral": 0, "telemetry_only": 0}
        for agent in snapshot["agents"]:
            status = agent.get("status")
            if status in counts:
                counts[status] += 1
            mode = agent.get("score_mode")
            if mode in paths:
                paths[mode] += 1
        counts.update(paths)
        counts["agents"] = len(snapshot["agents"])
        return self._submit([self._span(_SCORE, "ready", counts, elapsed_ms)], cutoff=cutoff)

    def _submit(self, spans, *, cutoff=None):
        with self._condition:
            if cutoff is not None and cutoff in self._seen:
                return None
            if self._closing or len(self._pending) >= self._capacity:
                self._status["dropped"] += 1
                return None
            if cutoff is not None:
                self._seen[cutoff] = True
                if len(self._seen) > 512:  # More than the full published risk replay.
                    self._seen.popitem(last=False)
            self._pending.append(spans)
            self._condition.notify()
        return spans[0]["traceId"]

    def _deliver(self):
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._pending or self._closing)
                if not self._pending:
                    return
                spans = self._pending.popleft()
            try:
                try:
                    self.transport.send(spans)
                except (OSError, HTTPException, _HTTPFailure) as exc:
                    if isinstance(exc, _HTTPFailure) and exc.status not in (429, 502, 503, 504):
                        raise
                    # Preserve span IDs on a transient connection/collector error.
                    self.transport.send(spans)
            except Exception:
                # Remote responses can contain sensitive text. Keep only the counter.
                with self._condition:
                    self._status["failed"] += 1
            else:
                with self._condition:
                    self._status["acknowledged"] += 1
                    trace = spans[0]
                    self._status["last_trace_id"] = trace["traceId"]
                    if trace["name"] == _FIT:
                        self._status["fit_trace_id"] = trace["traceId"]
                    if trace["name"] == _SCORE:
                        self._status["score_trace_id"] = trace["traceId"]

    def status(self):
        with self._condition:
            return {**self._status, "queued": len(self._pending)}

    def close(self, timeout=6):
        with self._condition:
            self._closing = True
            self._condition.notify()
        self._thread.join(timeout=timeout)


def main():
    parser = argparse.ArgumentParser(description="Verify an indexed risk replay trace from the private host")
    parser.add_argument("--config", required=True)
    parser.add_argument("--verify-trace", required=True)
    parser.add_argument("--require-timestral", action="store_true")
    args = parser.parse_args()
    try:
        transport = LangfuseTransport.from_file(args.config)
        for attempt in range(10):
            result = transport.verify(args.verify_trace, require_timestral=args.require_timestral)
            if result:
                print(json.dumps(result))
                return
            if attempt < 9:
                time.sleep(2)
    except (OSError, HTTPException, RuntimeError, ValueError, KeyError, TypeError):
        parser.exit(1, "Langfuse verification failed. Check the private configuration and project access.\n")
    parser.exit(1, "The expected risk observations did not appear in Langfuse.\n")


if __name__ == "__main__":
    main()
