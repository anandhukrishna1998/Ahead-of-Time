import http.client
import json
import threading
import unittest
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer

from sentinel.live import Handler


class FakeConsole:
    def snapshot(self):
        return {"agents": [{"id": "worker"}], "events": [{"id": "e"}], "minutes": [], "forecast": {}}


class FakeSurge:
    def __init__(self):
        self.asked = []

    def summary(self):
        return {"run_id": "r"}

    def agent_map(self):
        return [{"id": "orchestrator"}], []

    def ask(self, text):
        if not text:
            raise ValueError("Ask a question.")
        self.asked.append(text)


class FakeRisk:
    def snapshot(self, as_of=None):
        return {"as_of": as_of.isoformat() if as_of else None, "agents": []}


class SurgeRoutesTest(unittest.TestCase):
    def serve(self, surge, surge_status=None):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.console, server.surge = FakeConsole(), surge
        server.surge_status = surge_status
        server.risk = FakeRisk()
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_address[1]

    def call(self, port, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        payload = json.dumps(body).encode() if body is not None else None
        conn.request(method, path, payload, {"Host": f"127.0.0.1:{port}", **(headers or {})})
        response = conn.getresponse()
        return response.status, json.loads(response.read() or b"{}")

    def test_surge_routes_are_off_by_default(self):
        port = self.serve(None)
        self.assertEqual(self.call(port, "GET", "/api/surge")[0], 404)
        status, state = self.call(port, "GET", "/api/state")
        self.assertEqual((status, state["agents"]), (200, [{"id": "worker"}]))

    def test_agent_map_shows_only_surge_agents(self):
        port = self.serve(FakeSurge())
        self.assertEqual(self.call(port, "GET", "/api/state")[1]["agents"], [{"id": "orchestrator"}])
        self.assertEqual(self.call(port, "GET", "/api/surge"), (200, {"run_id": "r"}))

    def test_surge_startup_does_not_hide_risk_or_route_chat_to_missing_agents(self):
        port = self.serve(None, "warming_up")
        status, surge = self.call(port, "GET", "/api/surge")
        self.assertEqual((status, surge["status"], surge["capabilities"]["chat"]), (200, "warming_up", False))
        self.assertEqual(self.call(port, "GET", "/api/agent-risk")[0], 200)
        self.assertEqual(self.call(port, "POST", "/api/surge/chat", {"text": "hello"},
                                   {"Content-Type": "application/json"})[0], 503)

    def test_agent_risk_supports_current_and_explicit_replay_time(self):
        port = self.serve(FakeSurge())
        self.assertEqual(self.call(port, "GET", "/api/agent-risk"), (200, {"as_of": None, "agents": []}))
        cutoff = datetime(2026, 10, 13, 10, 25, tzinfo=timezone.utc)
        path = "/api/agent-risk?as_of=2026-10-13T10%3A25%3A00Z"
        self.assertEqual(self.call(port, "GET", path), (200, {"as_of": cutoff.isoformat(), "agents": []}))
        for invalid in ("as_of=", "as_of=2026-10-13", "as_of=bad", "as_of=x&as_of=y", "origin=now"):
            self.assertEqual(self.call(port, "GET", "/api/agent-risk?" + invalid)[0], 400)

    def test_chat_needs_same_origin_json(self):
        surge = FakeSurge()
        port = self.serve(surge)
        json_type = {"Content-Type": "application/json"}
        status, _ = self.call(port, "POST", "/api/surge/chat", {"text": "hi"},
                              {**json_type, "Origin": "http://evil.example"})
        self.assertEqual(status, 403)
        self.assertEqual(self.call(port, "POST", "/api/surge/chat", {"text": "hi"}, {"Content-Type": "text/plain"})[0],
                         415)
        self.assertEqual(self.call(port, "POST", "/api/surge/chat", {"text": ""}, json_type)[0], 400)
        self.assertEqual(self.call(port, "POST", "/api/surge/chat", {"text": "hi"}, json_type)[0], 202)
        self.assertEqual(surge.asked, ["hi"])


if __name__ == "__main__":
    unittest.main()
