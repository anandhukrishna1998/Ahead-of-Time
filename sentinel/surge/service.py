"""Sentinel Surge inside the dashboard server (python -m sentinel.live --surge).

Runs the replay stream and the agents in background threads and exposes compact views for the
dashboard: the Surge Forecast page (summary) and the Agent Map (agents + events).
"""
import threading

from .agents import Bus, SurgeAgents
from .data import DEFAULT_START, FORECAST_H, REPLAY_END, Stream, surge_validation

MAX_QUEUE = 3
MAX_QUESTION = 1000


class SurgeService:
    def __init__(self, start=DEFAULT_START, seconds_per_hour=10.0):
        self.agents = None
        self.stream = Stream(on_hour=lambda origin: self.agents and self.agents.on_hour(origin),
                             start=start, seconds_per_hour=seconds_per_hour)
        self.bus = Bus(self.stream.run_id)
        self.agents = SurgeAgents(self.stream, self.bus)

    def start(self):
        threading.Thread(target=self.stream.run, name="surge-stream", daemon=True).start()
        threading.Thread(target=self.agents.worker, args=(self._pause,), name="surge-agents", daemon=True).start()

    def _pause(self, on):
        # The replay holds still while the agents deliberate, so answers refer to the forecast on screen.
        (self.stream.paused.set if on else self.stream.paused.clear)()

    def ask(self, text):
        text = str(text or "").strip()
        for mention in ("@forecaster", "@analyst", "@impact_analyst"):
            if text.lower().startswith(mention) and not text[len(mention):].strip():
                raise ValueError("Include a question after the agent mention.")
        if not text or len(text) > MAX_QUESTION:
            raise ValueError(f"Ask a question of 1 to {MAX_QUESTION} characters.")
        if len(self.agents.queue) >= MAX_QUEUE:
            raise RuntimeError("The agents are busy. Try again in a moment.")
        self.agents.ask(text)

    def decide(self, prescription_id, decision):
        if not isinstance(prescription_id, str):
            raise ValueError("Choose a prescription.")
        try:
            return self.agents.decide(prescription_id, decision)
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc

    def summary(self):
        """The Surge Forecast page: 24 h outlook per series, the conversation, and prescriptions."""
        snap = self.bus.snapshot()
        latest = self.stream.latest()
        chart = self.stream.chart(hours_back=24, forecast=latest)
        events = [{"ts": e["ts"], "type": e["type"], "agent_id": e["agent_id"], "to": e["data"].get("to"),
                   "final": bool(e["data"].get("final")), "prescription": e["data"].get("prescription"),
                   "text": e["text"][:2000 if e["data"].get("final") else 600]}
                  for e in snap["events"]
                  if e["type"] in ("user_message", "alert", "agent_message", "task_assigned")][:80][::-1]
        return {"run_id": snap["run_id"], "busy": snap["busy"], "clock": chart["clock"], "paused": chart["paused"],
                "status": "finished" if self.stream.clock >= REPLAY_END else "ready",
                "source": "AgentLogs historical session replay", "seconds_per_hour": self.stream.seconds_per_hour,
                "capabilities": {"chat": True, "decisions": True},
                "outlook": self.stream.outlook(forecast=latest), "series": chart["series"], "events": events,
                # the expanded chart: the last 7 days observed and the full 48 h forecast
                "detail": self.stream.chart(hours_back=168, forecast=latest, horizon=FORECAST_H)["series"],
                "prescriptions": [{k: p[k] for k in ("id", "series", "action", "peak_hour", "peak_q50", "peak_q90",
                                                     "status")} for p in snap["prescriptions"][:12]],
                "validation": surge_validation()}

    def agent_map(self):
        """The Agent Map: only the Surge agents and their hand-offs, in the dashboard's event shape."""
        snap = self.bus.snapshot()
        agents = [{**a, "workload": ""} for a in snap["agents"]]
        events = [{"id": e["id"], "type": e["type"], "ts": e["ts"], "agent_id": e["agent_id"],
                   "parent_id": None, "workload": "", "message": e["text"][:240], "data": {"to": e["data"].get("to")}}
                  for e in snap["events"] if e["type"] != "usage"][:80]
        return agents, events
