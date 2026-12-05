import http.client
import json
import threading
import unittest
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import Mock

from sentinel.live import PublicHandler


class PublicViewTest(unittest.TestCase):
    def setUp(self):
        self.console, self.surge = Mock(), Mock()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), PublicHandler)
        self.server.application = SimpleNamespace(console=self.console, surge=self.surge)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path):
        conn = http.client.HTTPConnection(*self.server.server_address)
        try:
            conn.request(method, path)
            res = conn.getresponse()
            self.assertEqual(res.getheader("X-Sentinel-View"), "public")
            return res.status, json.loads(res.read())
        finally:
            conn.close()

    def test_read_only_worker_activity(self):
        self.console.snapshot.return_value = {
            "agents": [{"status": "active", "id": "analyst"}],
            "events": [{"type": "runtime_error", "message": "internal", "data": {"details": "internal"}}],
            "prescription": {"title": "Review", "status": "approved", "decided_at": "operator timestamp"},
        }
        status, state = self.request("GET", "/api/state")
        self.assertEqual((status, state["access"]), (200, "public"))
        self.console.snapshot.assert_called_once_with(public=True)
        self.surge.agent_map.assert_not_called()
        self.assertEqual(state["events"][0]["data"], {})
        self.assertEqual(state["prescription"], {"title": "Review", "status": "advisory"})
        for path in ("/api/decisions", "/api/surge/decisions", "/api/surge/chat"):
            self.assertEqual(self.request("POST", path)[0], 405)
        self.assertEqual(self.request("GET", "/api/risk-observability")[0], 404)
        self.console.decide.assert_not_called()

    def test_private_chat_and_approvals_do_not_enter_surge_view(self):
        alert = {"agent_id": "stream_replayer", "type": "alert", "text": "Demand above threshold"}
        chart = {"threshold": 38, "past": [[i, 1] for i in range(168)],
                 "forecast": [[i, 2, 3, 4] for i in range(48)]}
        self.surge.summary.return_value = {
            "status": "ready", "cycle": 2, "outlook": {"horizon_hours": 24},
            "validation": {"source": "AgentLogs Sept 2026 holdout", "horizons": {"h24": {"series": []}}},
            "detail": {"gpt": dict(chart, conversation="private")},
            "events": [dict(alert, prescription="private"), {"agent_id": "operator", "type": "user_message", "text": "private question"}],
            "prescriptions": [{"rationale": "private"}], "busy": "operator question",
        }
        status, view = self.request("GET", "/api/surge")
        self.assertEqual((status, view["access"], view["events"], view["cycle"]), (200, "public", [alert], 2))
        self.assertIn("h24", view["validation"]["horizons"])
        self.assertEqual((view["prescriptions"], view["busy"]), ([], ""))
        self.assertEqual(view["detail"], {"gpt": chart})
        self.surge.summary.return_value = {"status": "unavailable", "detail": "private integration error"}
        self.assertNotIn("detail", self.request("GET", "/api/surge")[1])
        self.server.application.surge = None
        self.assertEqual(self.request("GET", "/api/surge")[1]["access"], "public")
