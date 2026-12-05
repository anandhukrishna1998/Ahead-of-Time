"""Sentinel Surge console: live replay, hourly Timestral forecasts, and a chat with the agents.

    python -m sentinel.surge                       # http://127.0.0.1:8765
    python -m sentinel.surge --seconds-per-hour 6 --start 2026-09-10T00:00:00+00:00

The replay pauses while the agents are deliberating, so their answers refer to the forecast on screen.
"""
import argparse
import json
import re
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .agents import Bus, SurgeAgents
from .data import DEFAULT_START, Stream

# Faraz's dashboard (python -m sentinel.live) embeds a Surge view that calls this API from another loopback port.
LOOPBACK_ORIGIN = re.compile(r"^http://(localhost|127\.0\.0\.1)(:\d+)?$")
DASHBOARD = Path(__file__).resolve().parents[2] / "dashboard"
STATIC = {"/": ("surge.html", "text/html; charset=utf-8"), "/surge.html": ("surge.html", "text/html; charset=utf-8"),
          "/surge.js": ("surge.js", "text/javascript"), "/surge.css": ("surge.css", "text/css"),
          "/agent-graph.js": ("agent-graph.js", "text/javascript")}


class Console:
    def __init__(self, start, seconds_per_hour, dashboard_url):
        self.dashboard_url = dashboard_url
        self.agents = None
        self.stream = Stream(on_hour=lambda origin: self.agents and self.agents.on_hour(origin),
                             start=start, seconds_per_hour=seconds_per_hour)
        self.bus = Bus(self.stream.run_id)
        self.agents = SurgeAgents(self.stream, self.bus)
        self.user_paused = False
        self.bus.emit("agent_message", "stream_replayer",
                      f"Replaying real AgentLogs sessions from {start:%a %d %b %H:%M} UTC into agentlogs.live_sessions "
                      f"at 1 simulated hour every {seconds_per_hour:g}s; Timestral re-forecasts every hour.",
                      to="forecaster")

    def pause_for_agents(self, on):
        if on or not self.user_paused:
            (self.stream.paused.set if on else self.stream.paused.clear)()

    def start(self):
        threading.Thread(target=self.stream.run, name="surge-stream", daemon=True).start()
        threading.Thread(target=self.agents.worker, args=(self.pause_for_agents,), name="surge-agents",
                         daemon=True).start()

    def state(self):
        snap = self.bus.snapshot()
        snap["stream"] = self.stream.chart()
        snap["stream"]["user_paused"] = self.user_paused
        snap["links"] = {"dashboard": self.dashboard_url}
        return snap

    def summary(self):
        """Compact state for the dashboard's Surge view: outlook, prescriptions and the latest agent traffic."""
        snap = self.bus.snapshot()
        outlook = self.stream.outlook()
        chart = self.stream.chart(hours_back=24)
        return {"run_id": snap["run_id"], "now": snap["now"], "busy": snap["busy"], "usage": snap["usage"],
                "clock": chart["clock"], "paused": chart["paused"], "user_paused": self.user_paused,
                "replayed": chart["replayed"], "inference_ms": chart["inference_ms"],
                "outlook": outlook, "series": chart["series"], "prescriptions": snap["prescriptions"][:6],
                "events": [e for e in snap["chat"] if e["type"] != "tool_call"][-24:]}


def handler(console):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def cors(self):
            origin = self.headers.get("Origin", "")
            if LOOPBACK_ORIGIN.match(origin):
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type")

        def do_OPTIONS(self):
            self.send_response(204)
            self.cors()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def send(self, status, body, content_type="application/json"):
            payload = body if isinstance(body, bytes) else json.dumps(body, default=str).encode()
            self.send_response(status)
            self.cors()
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/api/state":
                return self.send(200, console.state())
            if path == "/api/summary":
                return self.send(200, console.summary())
            if path in STATIC:
                name, kind = STATIC[path]
                return self.send(200, (DASHBOARD / name).read_bytes(), kind)
            self.send(404, {"error": "not found"})

        def do_POST(self):
            try:
                length = min(int(self.headers.get("Content-Length", 0)), 20_000)
                body = json.loads(self.rfile.read(length) or b"{}")
                if self.path == "/api/chat":
                    text = str(body.get("text", "")).strip()[:2000]
                    if not text:
                        raise ValueError("Type a question first.")
                    console.agents.ask(text)
                    return self.send(202, {"queued": True})
                if self.path == "/api/decisions":
                    return self.send(200, console.agents.decide(body.get("id"), body.get("decision"),
                                                                str(body.get("reason", ""))[:500]))
                if self.path == "/api/stream":
                    console.user_paused = body.get("action") == "pause"
                    console.pause_for_agents(console.user_paused)
                    return self.send(200, {"paused": console.user_paused})
                self.send(404, {"error": "not found"})
            except ValueError as exc:
                self.send(400, {"error": str(exc)})

    return Handler


def main():
    parser = argparse.ArgumentParser(prog="python -m sentinel.surge")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--start", type=datetime.fromisoformat, default=DEFAULT_START)
    parser.add_argument("--seconds-per-hour", type=float, default=10.0)
    parser.add_argument("--dashboard-url", default="http://localhost:8001/#surge",
                        help="Faraz's Sentinel dashboard (python -m sentinel.live) for the back link")
    args = parser.parse_args()
    console = Console(args.start, args.seconds_per_hour, args.dashboard_url)
    console.start()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), handler(console))
    print(f"Sentinel Surge on http://127.0.0.1:{args.port}  (run {console.stream.run_id})", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
