import json
from threading import Event
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from sentinel.risk_observability import LangfuseTransport, RiskObserver
from sentinel.timestral_contract import CHECKPOINT, MODEL


CONFIG = {"LANGFUSE_BASE_URL": "https://example.invalid", "LANGFUSE_PUBLIC_KEY": "test-key",
          "LANGFUSE_SECRET_KEY": "test-secret"}
AS_OF = "2026-10-12T10:30:00+00:00"


def snapshot(cutoff=AS_OF):
    return {"as_of": cutoff, "status": "ready", "agents": [
        {"status": "elevated", "score_mode": "telemetry_timestral", "probability": 0.89271, "agent_id": "private-agent",
         "evidence": "private-record", "session_id": "private-session"},
        {"status": "insufficient_data"}, {"status": "baseline", "score_mode": "telemetry_only"}],
        "prompt": "private-prompt"}


def attributes(span):
    return {entry["key"]: entry["value"]["stringValue"] for entry in span["attributes"]}


class ObservationTests(TestCase):
    def test_fit_forecast_and_score_export_only_aggregate_data(self):
        transport = Mock()
        observer = RiskObserver(transport)
        fit = observer.fit(status="ready", elapsed_ms=2000, timestral_used=True,
                           evaluation={"brier": 0.125, "total_windows": 42, "unit": "private-label",
                                       "baseline_brier": float("nan"), "true_positives": "private-label",
                                       "timestral_scored_windows": 12,
                                       "forecast_matched": {"telemetry_timestral": {"scored_windows": 12},
                                                            "telemetry_only": {"brier": .20},
                                                            "recurrence_v1": {"brier": .21},
                                                            "private-extra-model": {"brier": .99}}},
                           forecast_stats={"started_ns": 200000, "ended_ns": 700000,
                                           "unique_histories": 3, "request_batches": 1, "predicted_windows": 4,
                                           "inference_ms": .4, "histories": ["private-history"]})
        score = observer.score(snapshot(), elapsed_ms=1200)
        self.assertIsNone(observer.score(snapshot("2026-10-12T12:30:00+02:00"), elapsed_ms=300))
        observer.close()
        self.assertEqual(transport.send.call_count, 2)
        root, forecast = transport.send.call_args_list[0].args[0]
        scoring, = transport.send.call_args_list[1].args[0]
        self.assertEqual(forecast["parentSpanId"], root["spanId"])
        self.assertEqual(forecast["traceId"], fit)
        self.assertEqual(root["traceId"], fit)
        self.assertEqual(scoring["traceId"], score)
        self.assertEqual(forecast["startTimeUnixNano"], "200000")
        self.assertEqual(forecast["endTimeUnixNano"], "700000")
        prefix = "langfuse.observation.metadata."
        self.assertEqual(attributes(forecast)[prefix + "checkpoint"], CHECKPOINT)
        self.assertEqual(attributes(forecast)[prefix + "model"], MODEL)
        self.assertEqual(attributes(root)[prefix + "brier"], "0.125")
        self.assertEqual(attributes(root)[prefix + "timestral_scored_windows"], "12")
        self.assertEqual(attributes(root)[prefix + "matched_telemetry_timestral_scored_windows"], "12")
        self.assertEqual(attributes(root)[prefix + "matched_telemetry_only_brier"], "0.2")
        self.assertEqual(attributes(root)[prefix + "matched_recurrence_v1_brier"], "0.21")
        self.assertNotIn(prefix + "baseline_brier", attributes(root))
        self.assertNotIn(prefix + "true_positives", attributes(root))
        self.assertEqual(attributes(scoring)[prefix + "agents"], "3")
        self.assertEqual(attributes(scoring)[prefix + "elevated"], "1")
        self.assertEqual(attributes(scoring)[prefix + "telemetry_timestral"], "1")
        self.assertEqual(attributes(scoring)[prefix + "telemetry_only"], "1")
        self.assertEqual(attributes(scoring)["langfuse.session.id"], attributes(root)["langfuse.session.id"])
        payload = json.dumps([root, forecast, scoring])
        for value in ("private-", "0.89271", "test-secret", "test-key", AS_OF):
            self.assertNotIn(value, payload)
        status = observer.status()
        self.assertEqual((status["acknowledged"], status["fit_trace_id"], status["score_trace_id"]),
                         (2, fit, score))

    def test_failed_or_unavailable_inference_never_creates_successful_child(self):
        transport = Mock()
        observer = RiskObserver(transport)
        observer.fit(status="degraded", elapsed_ms=20, evaluation={}, timestral_used=False,
                     forecast_stats={"started_ns": 1000, "ended_ns": 2000, "request_batches": 3})
        observer.timestral(status="sensitive exception", elapsed_ms=1, forecast_count=0)
        self.assertIsNone(observer.score({"status": "unavailable"}, elapsed_ms=1))
        observer.close()
        degraded, = transport.send.call_args_list[0].args[0]
        self.assertEqual(attributes(degraded)["langfuse.observation.level"], "WARNING")
        failed, = transport.send.call_args_list[1].args[0]
        self.assertEqual(failed["status"]["code"], 2)
        self.assertNotIn("sensitive exception", json.dumps(failed))

    def test_blocked_transport_never_blocks_submit_and_queue_is_bounded(self):
        entered, release = Event(), Event()
        transport = Mock()

        def block(_):
            entered.set()
            release.wait(timeout=2)

        transport.send.side_effect = block
        observer = RiskObserver(transport, capacity=1)
        try:
            observer.score(snapshot(), elapsed_ms=1)
            self.assertTrue(entered.wait(timeout=2))
            self.assertIsNotNone(observer.score(snapshot("2026-10-12T10:31:00Z"), elapsed_ms=1))
            self.assertIsNone(observer.score(snapshot("2026-10-12T10:32:00Z"), elapsed_ms=1))
            self.assertEqual(observer.status()["acknowledged"], 0)
            self.assertIsNone(observer.status()["last_trace_id"])
            self.assertEqual(observer.status()["dropped"], 1)
        finally:
            release.set()
            observer.close()
        self.assertEqual(observer.status()["acknowledged"], 2)

    def test_retry_uses_the_same_span_and_failure_never_counts_as_ack(self):
        transport = Mock()
        transport.send.side_effect = [OSError("private-error"), RuntimeError("private-error")]
        observer = RiskObserver(transport)
        observer.score(snapshot(), elapsed_ms=0)
        observer.close()
        self.assertEqual(transport.send.call_args_list[0], transport.send.call_args_list[1])
        status = observer.status()
        self.assertEqual((status["failed"], status["acknowledged"], status["last_trace_id"]), (1, 0, None))
        self.assertNotIn("private-error", json.dumps(status))


class TransportTests(TestCase):
    def test_rejects_non_https_origins_userinfo_and_unrelated_secrets(self):
        with self.assertRaises(ValueError):
            LangfuseTransport(dict(CONFIG, unrelated="ignored"))
        for origin in ("http://example.invalid", "https://user@example.invalid", "https://example.invalid/api"):
            with self.subTest(origin=origin), self.assertRaises(ValueError):
                LangfuseTransport(dict(CONFIG, LANGFUSE_BASE_URL=origin))

    @patch("sentinel.risk_observability.HTTPSConnection")
    def test_v4_json_ack_rejection_and_no_redirects(self, https):
        collector = LangfuseTransport(CONFIG)
        conn = https.return_value
        response = conn.getresponse.return_value
        response.status = 200
        response.read.return_value = b'{"partialSuccess":{"rejectedSpans":"0"}}'
        collector.send([{"name": "example"}])
        args, kwargs = conn.request.call_args
        self.assertEqual(args, ("POST", "/api/public/otel/v1/traces"))
        self.assertEqual(kwargs["headers"]["x-langfuse-ingestion-version"], "4")
        self.assertEqual(kwargs["headers"]["Content-Type"], "application/json")
        self.assertTrue(kwargs["headers"]["Authorization"].startswith("Basic "))
        self.assertEqual(json.loads(kwargs["body"])["resourceSpans"][0]["scopeSpans"][0]["spans"],
                         [{"name": "example"}])
        response.read.return_value = b'{"partialSuccess":{"rejectedSpans":"1","errorMessage":"private"}}'
        with self.assertRaisesRegex(RuntimeError, "^Langfuse rejected spans$"):
            collector.send([])
        response.status = 302
        with self.assertRaisesRegex(RuntimeError, "302"):
            collector.send([])
        self.assertEqual(conn.request.call_count, 3)
        self.assertEqual(conn.close.call_count, 3)

    def test_readback_requires_exact_trace_parent_and_expected_work(self):
        transport = LangfuseTransport(CONFIG)
        trace = "ab" * 16
        root = {"traceId": trace, "id": "0a" * 8, "parentObservationId": None,
                "name": "sentinel-agent-risk.fit", "projectId": "my-project"}
        child = {"traceId": trace, "id": "bb" * 8, "parentObservationId": root["id"],
                 "name": "sentinel-agent-risk.timestral"}
        with patch.object(transport, "_request") as get:
            for rows in ([dict(root, traceId="aa" * 16), child], [root], [root, dict(child, parentObservationId="x")]):
                get.return_value = {"data": rows}
                self.assertIsNone(transport.verify(trace, require_timestral=True))
            get.return_value = {"data": [child, root]}
            result = transport.verify(trace, require_timestral=True)
            self.assertEqual(result["trace_url"], "https://example.invalid/project/my-project/traces/" + trace)
            self.assertEqual(result["timestral_child"], True)
            method, path = get.call_args.args
            self.assertEqual(method, "GET")
            self.assertEqual(urlsplit(path).path, "/api/public/v2/observations")
            self.assertEqual(parse_qs(urlsplit(path).query)["traceId"], [trace])
            with self.assertRaises(ValueError):
                transport.verify(trace + "&test=1")
