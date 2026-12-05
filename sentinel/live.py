"""Run the live Sentinel operator console on loopback."""
import argparse
import gzip
import json
import logging
import signal
import threading
import time
import uuid
from collections import defaultdict, deque
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .live_agents import LiveAgents
from .live_store import LiveStore


ROOT = Path(__file__).resolve().parents[1]
MINUTE = timedelta(minutes=1)


def now():
    return datetime.now(timezone.utc)


def floor_minute(instant):
    return instant.replace(second=0, microsecond=0)


def _utc(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("Live timestamps must include a timezone")
    return value.astimezone(timezone.utc)


def prescribe_live(rows, cutoff):
    """Propose evidence-backed human review from the latest closed minute."""
    cutoff = _utc(cutoff)
    if cutoff.second or cutoff.microsecond:
        raise ValueError("Live cutoffs must be whole minutes")
    target_bucket = cutoff - MINUTE
    latest = {}
    for row in rows:
        minute = _utc(row["bucket"])
        if minute.second or minute.microsecond:
            raise ValueError("A live feature bucket must begin on a whole minute")
        if row.get("ingested_at") is not None and _utc(row["ingested_at"]) > cutoff:
            continue
        if minute != target_bucket:
            continue
        workload = row["workload_id"]
        if workload in latest:
            raise ValueError("Duplicate live feature bucket")
        latest[workload] = row
    candidates = []
    for workload, row in sorted(latest.items()):
        evidence = []
        flags, items, coverage = (row.get(k) for k in ("flagged_sessions", "review_items", "audit_coverage"))
        if flags is not None:
            evidence.append(f"{flags:g} live worker sessions had a blocked operation in the last completed minute.")
        if items is not None:
            evidence.append(f"Workers identified {items:g} source review items in that minute.")
        if coverage is not None:
            evidence.append(f"{coverage:.0%} of expected live agents checked in.")

        if flags is not None and flags > 0:
            priority, magnitude = 4, flags
            action, title = "review_blocked", "Review blocked worker operations"
            reason = "The live worker policy gate blocked an operation. Inspect the affected batch before closing it."
        elif items is not None and items > 0:
            priority, magnitude = 3, items
            action, title = "review_findings", "Review the flagged source records"
            reason = "The workers found records that require a human check."
        elif coverage is not None and coverage < 1:
            priority, magnitude = 2, 1 - coverage
            action, title = "check_coverage", "Check missing agent reports"
            reason = "Some expected agents did not report during the last completed minute."
        elif flags is not None and items is not None and coverage == 1:
            priority, magnitude = 0, 0
            action, title = "monitor", "Continue monitoring"
            reason = "All expected agents checked in and workers recorded zero review items or blocked sessions."
        else:
            continue
        candidates.append(((priority, magnitude), workload, action, title, reason, evidence))
    if not candidates:
        return None
    _, workload, action, title, reason, evidence = max(candidates, key=lambda candidate: candidate[0])
    key = f"{cutoff.isoformat()}|{workload}|{action}"
    return {"id": "review_" + sha256(key.encode()).hexdigest()[:20], "created_at": cutoff.isoformat(),
            "status": "pending", "workload_id": workload, "action": action, "method": "rules",
            "title": title, "reason": reason, "evidence": evidence}


class RiskFeed:
    """Fit the replay model once, without blocking HTTP or the live workers."""
    def __init__(self, bundle, forecast_provider=None, observer=None):
        self.bundle = bundle
        self.forecast_provider = forecast_provider
        self.observer = observer
        self.closing = threading.Event()
        self.model = None
        self.status = "warming_up"
        self.lock = threading.Lock()

    def start(self):
        threading.Thread(target=self._load, name="agent-risk", daemon=True).start()

    def _load(self):
        from .agent_risk import AgentRisk
        retry_seconds = 15
        while not self.closing.is_set():
            started = time.monotonic()
            forecast_failed = False

            def forecast(scenarios):
                nonlocal forecast_failed
                before = time.monotonic()
                try:
                    return self.forecast_provider(scenarios)
                except Exception as error:
                    forecast_failed = True
                    logging.warning("Risk Timestral unavailable (%s)", type(error).__name__)
                    if self.observer:
                        self.observer.timestral(status="error", elapsed_ms=(time.monotonic() - before) * 1000,
                                                forecast_count=0)
                    return {}

            try:
                model = AgentRisk(self.bundle, forecast_provider=forecast if self.forecast_provider else None)
            except Exception:
                logging.exception("Could not initialize the agent risk replay")
                with self.lock:
                    self.status = "unavailable"
                if self.observer:
                    self.observer.fit(status="error", elapsed_ms=(time.monotonic() - started) * 1000,
                                      timestral_used=False, evaluation={})
                return
            with self.lock:
                if self.model is not None:
                    model.started = self.model.started
                self.model = model
            if self.observer:
                used = model.model["timestral_used"]
                self.observer.fit(status="ready" if used else "degraded", timestral_used=used,
                                  elapsed_ms=(time.monotonic() - started) * 1000, evaluation=model.evaluation,
                                  forecast_stats=getattr(self.forecast_provider, "statistics", {}))
            if not forecast_failed or self.closing.wait(retry_seconds):
                return
            retry_seconds = min(300, retry_seconds * 2)

    def snapshot(self, as_of=None):
        with self.lock:
            model = self.model
            if model is None:
                return {"status": self.status, "agents": [], "horizon_minutes": 10}
        started = time.monotonic()
        snapshot = model.snapshot_at(as_of) if as_of is not None else model.snapshot()
        if self.observer:
            self.observer.score(snapshot, elapsed_ms=(time.monotonic() - started) * 1000)
        return snapshot


def start_full_surge(server, closing):
    """Keep the other dashboards available while the optional integrations connect."""
    while not closing.is_set():
        try:
            from .surge.service import SurgeService
            service = SurgeService()
            if closing.is_set():
                return
            service.start()
            server.surge = service
            return
        except Exception:
            logging.exception("Could not start the full Surge service")
            server.surge_status = "unavailable"
            closing.wait(30)


class LiveConsole:
    def __init__(self, store, bundle):
        self.store = store
        self.run_id = uuid.uuid4().hex
        self.started = now()
        self.next_bucket = floor_minute(self.started) + MINUTE
        self.lock = threading.RLock()
        self.agents = {}
        self.events = deque(maxlen=150)
        self.buckets = defaultdict(list)
        self.minutes = deque(maxlen=2000)
        self.proposal = None
        self.exit = threading.Event()
        self.runtime = LiveAgents(self.emit, bundle)
        self.clock = threading.Thread(target=self.tick, name="live-minutes", daemon=True)

    def start(self):
        self.store.start()
        self.runtime.start()
        self.clock.start()

    def stop(self):
        self.exit.set()
        self.runtime.stop()
        self.clock.join(timeout=70)
        self.store.stop()

    def emit(self, event):
        with self.lock:
            received = now()
            item = dict(event, id=uuid.uuid4().hex, ingested_at=received.isoformat())
            self.store.append(self.run_id, "event", item)
            self.events.appendleft(item)
            agent_id = item["agent_id"]
            stamp = datetime.fromisoformat(item["ts"])
            bucket = floor_minute(stamp)
            if self.next_bucket <= bucket and stamp <= received < bucket + MINUTE:
                self.buckets[bucket].append(item)
            if not agent_id:
                return
            data = item.get("data") or {}
            agent = self.agents.setdefault(agent_id, {
                "id": agent_id, "parent_id": item["parent_id"], "workload": item["workload"],
                "started_at": item["ts"], "status": "active", "role": data.get("role"),
                "name": data.get("name") or agent_id,
            })
            agent.update(updated_at=item["ts"], message=item["message"])
            if item["type"] == "agent_stopped":
                agent.update(status="stopped", stopped_at=item["ts"])
            elif item["type"] == "runtime_error":
                agent["status"] = "error"

    def close_minute(self, bucket):
        end = bucket + MINUTE
        groups = defaultdict(list)
        for item in self.buckets.pop(bucket, []):
            groups[item["workload"]].append(item)
        expected = defaultdict(set)
        for aid, agent in self.agents.items():
            stop = agent.get("stopped_at")
            if datetime.fromisoformat(agent["started_at"]) < end and (not stop or datetime.fromisoformat(stop) > bucket):
                expected[agent["workload"]].add(aid)
        for workload, roster in expected.items():
            if workload == "control":
                continue
            events = groups[workload]
            verified = {e["agent_id"] for e in events if e["type"] == "heartbeat"} & roster
            calls = [e for e in events if e["type"] == "tool_call"]
            denied = [e for e in calls if e["data"].get("policy_status") == "denied"]
            complete = roster == verified
            # Only the verifier publishes the authoritative review count for a batch.
            reviewed = {e["data"]["batch_id"]: e["data"]["review_items"] for e in events
                        if e["type"] == "task_completed" and "review_items" in e["data"] and "batch_id" in e["data"]}
            flags = len({e["agent_id"] for e in denied})
            row = {"bucket": bucket.isoformat(), "workload_id": workload,
                   "expected_sessions": len(roster), "verified_sessions": len(verified),
                   "audit_coverage": len(verified) / len(roster), "observed_events": len(events),
                   "tool_calls": len(calls) if calls or complete else None,
                   "flagged_sessions": flags if flags or complete else None,
                   "policy_alert_rate": 100 * len(denied) / len(calls) if calls else None,
                   "review_items": sum(reviewed.values()) if reviewed or complete else None}
            self.store.append(self.run_id, "minute", row)
            self.minutes.append(row)
        self.agents = {aid: a for aid, a in self.agents.items() if not a.get("stopped_at")
                       or datetime.fromisoformat(a["stopped_at"]) > end - 3 * MINUTE}

    def tick(self):
        while not self.exit.wait(0.35):
            try:
                with self.lock:
                    origin = floor_minute(now())
                    if self.next_bucket >= origin:
                        continue
                    while self.next_bucket < origin:
                        self.close_minute(self.next_bucket)
                        self.next_bucket += MINUTE
                    rows = list(self.minutes)
                proposal = prescribe_live(rows, origin)
                with self.lock:
                    if proposal:
                        proposal["id"] = self.run_id + "_" + proposal["id"]
                        self.store.append(self.run_id, "prescription", proposal)
                    self.proposal = proposal
            except Exception:
                logging.exception("Could not publish the live minute")

    def snapshot(self, *, public=False):
        with self.lock:
            agents = sorted(self.agents.values(), key=lambda a: a["updated_at"], reverse=True)
            active = [a.copy() for a in agents if a["status"] != "stopped"]
            recent = [a.copy() for a in agents if a["status"] == "stopped"][:18]
            storage = self.store.status()
            return {"run_id": self.run_id, "started_at": self.started.isoformat(), "now": now().isoformat(),
                    "source": "Live workers reviewing synthetic twin telemetry for five demo domains (education, finance, healthcare, legal, news)",
                    "agents": active + recent, "events": list(self.events)[:80], "minutes": list(self.minutes)[-300:],
                    "prescription": self.proposal,
                    "storage": {"status": storage["status"]} if public else storage,
                    "decisions": [] if public else self.store.decisions()[-15:][::-1]}

    def decide(self, proposal_id, decision):
        if decision not in ("approve", "reject") or not isinstance(proposal_id, str):
            raise ValueError("Choose approve or reject for a recommendation.")
        with self.lock:
            status = {"approve": "approved", "reject": "rejected"}[decision]
            prior = next((d for d in self.store.decisions() if d["id"] == proposal_id), None)
            if prior:
                if prior["status"] != status:
                    raise RuntimeError("This recommendation already has a decision.")
                return prior
            if not self.proposal or self.proposal["id"] != proposal_id or now() >= datetime.fromisoformat(self.proposal["created_at"]) + MINUTE:
                raise RuntimeError("This recommendation has expired. Use the latest one.")
            entry = dict(self.proposal, status=status, decided_at=now().isoformat(), decision=decision)
            self.store.append(self.run_id, "decision", entry)
            self.proposal = entry
            if decision == "approve" and entry["action"] != "monitor":
                self.runtime.prioritize(entry["workload_id"])
            return entry


class Handler(BaseHTTPRequestHandler):
    operator = True
    @property
    def application(self):
        return self.server

    def state(self, surge):
        state = self.application.console.snapshot()
        if surge:
            agents, events = surge.agent_map()
            if agents:
                state["agents"], state["events"] = agents, events
        return state

    def surge_summary(self, surge):
        if surge:
            return 200, surge.summary()
        status = getattr(self.application, "surge_status", None)
        if status:
            return 200, {"status": status, "capabilities": {"chat": False, "decisions": False}}
        return 404, {"error": "Surge is not enabled. Start with --surge."}

    def log_message(self, fmt, *args):
        pass

    def send_body(self, status, content_type, payload):
        self.send_response(status)
        if len(payload) > 4096 and "gzip" in self.headers.get("Accept-Encoding", ""):
            payload = gzip.compress(payload, compresslevel=2)
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        try:
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def reply(self, status, obj):
        self.send_body(status, "application/json", json.dumps(obj, separators=(",", ":"), allow_nan=False).encode())

    def local(self):
        host = self.headers.get("Host", "")
        try:
            return urlsplit("//" + host).hostname in ("localhost", "127.0.0.1", "::1") and not urlsplit("//" + host).username
        except ValueError:
            return False

    def do_GET(self):
        if not self.local():
            return self.reply(403, {"error": "Loopback access required."})
        url = urlsplit(self.path)
        path = url.path
        surge = getattr(self.application, "surge", None)
        if path == "/api/state":
            return self.reply(200, self.state(surge))
        if path == "/api/risk-observability" and self.operator:
            observer = self.application.risk.observer
            return self.reply(200, observer.status() if observer else {"status": "disabled"})
        if path == "/api/agent-risk":
            try:
                params = parse_qs(url.query, strict_parsing=True, keep_blank_values=True, max_num_fields=1)
                if set(params) - {"as_of"}:
                    raise ValueError("Unknown agent risk parameter")
                as_of = None
                if "as_of" in params:
                    as_of = datetime.fromisoformat(params["as_of"][0])
                    if as_of.utcoffset() is None or as_of.second or as_of.microsecond:
                        raise ValueError("Choose a whole replay minute with a time zone")
                snapshot = self.application.risk.snapshot(as_of)
            except (ValueError, OverflowError):
                return self.reply(400, {"error": "Choose a whole UTC minute inside the scored replay."})
            return self.reply(200, snapshot)
        if path == "/api/surge":
            return self.reply(*self.surge_summary(surge))
        if path == "/health":
            return self.reply(200, {"service": "sentinel-live", "run_id": self.application.console.run_id})
        assets = {"/": ("index.html", "text/html; charset=utf-8"), "/index.html": ("index.html", "text/html; charset=utf-8"),
                  "/live.js": ("live.js", "text/javascript; charset=utf-8"), "/live.css": ("live.css", "text/css; charset=utf-8"),
                  "/agent-graph.js": ("agent-graph.js", "text/javascript; charset=utf-8"),
                  "/explorer.js": ("explorer.js", "text/javascript; charset=utf-8"),
                  "/risk.js": ("risk.js", "text/javascript; charset=utf-8"),
                  "/surge-widget.js": ("surge-widget.js", "text/javascript; charset=utf-8"),
                  "/surge-widget.css": ("surge-widget.css", "text/css; charset=utf-8")}
        if path not in assets:
            return self.reply(404, {"error": "Unknown route."})
        name, mime = assets[path]
        self.send_body(200, mime, (ROOT / "dashboard" / name).read_bytes())

    def do_POST(self):
        routes = ("/api/decisions", "/api/surge/chat", "/api/surge/decisions")
        if self.path not in routes:
            return self.reply(404, {"error": "Unknown route."})
        surge = getattr(self.server, "surge", None)
        if self.path.startswith("/api/surge/") and not surge:
            if getattr(self.server, "surge_status", None):
                return self.reply(503, {"error": "The Surge agents are waiting for their integrations."})
            return self.reply(404, {"error": "Surge is not enabled. Start with --surge."})
        origin = self.headers.get("Origin")
        if not self.local() or (origin and origin != "http://" + self.headers.get("Host", "")):
            return self.reply(403, {"error": "Local operator access required."})
        if self.headers.get_content_type() != "application/json":
            return self.reply(415, {"error": "Send a JSON decision."})
        try:
            length = int(self.headers.get("Content-Length", 0))
            if not 0 < length <= 2048:
                raise ValueError("Invalid request length.")
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError("Invalid decision.")
            if self.path == "/api/surge/chat":
                surge.ask(body.get("text"))
                return self.reply(202, {"queued": True})
            if self.path == "/api/surge/decisions":
                result = surge.decide(body.get("id"), body.get("decision"))
            else:
                result = self.server.console.decide(body.get("id"), body.get("decision"))
        except (UnicodeError, ValueError) as err:
            message = str(err) if self.path == "/api/surge/chat" else "Invalid decision request."
            return self.reply(400, {"error": message})
        except RuntimeError as err:
            return self.reply(409, {"error": str(err)})
        self.reply(200, result)


class PublicHandler(Handler):
    """Visitor reads share the running models and see the demo worker feed."""
    operator = False
    @property
    def application(self):
        return self.server.application

    def local(self):
        host, port = self.server.server_address[:2]
        return self.headers.get("Host") == f"{host}:{port}"

    def end_headers(self):
        self.send_header("X-Sentinel-View", "public")
        super().end_headers()

    def state(self, surge):
        # The operator Surge agent map can contain private conversation text.
        state = self.application.console.snapshot(public=True)
        state["access"] = "public"
        state["events"] = [dict(e, message="The demo worker encountered an error.", data={})
                           if e["type"] == "runtime_error" else e for e in state["events"]]
        state["agents"] = [dict(a, message="The demo worker encountered an error.")
                           if a["status"] == "error" else a for a in state["agents"]]
        if state["prescription"]:
            proposal = state["prescription"]
            state["prescription"] = {k: proposal[k] for k in (
                "id", "created_at", "workload_id", "action", "method", "title", "reason",
                "evidence", "model", "forecast_origin") if k in proposal}
            state["prescription"]["status"] = "advisory"
        return state

    def surge_summary(self, surge):
        _, summary = super().surge_summary(surge)
        fields = ("run_id", "source", "status", "clock", "paused", "seconds_per_hour",
                  "cycle", "replayed", "outlook", "series", "inference_ms", "validation")
        view = {key: summary[key] for key in fields if key in summary}
        view.setdefault("status", "unavailable")
        detail = summary.get("detail")
        if view["status"] in ("ready", "finished") and isinstance(detail, dict):
            view["detail"] = {
                family: {key: chart[key] for key in ("threshold", "past", "forecast")}
                for family in ("all", "claude-sonnet", "claude-opus", "gpt")
                if isinstance(chart := detail.get(family), dict)
                and all(key in chart for key in ("threshold", "past", "forecast"))
            }
        alerts = [{key: e[key] for key in ("ts", "type", "agent_id", "text") if key in e}
                  for e in summary.get("events", ()) if e.get("type") == "alert"
                  and e.get("agent_id") == "stream_replayer"]
        view.update(access="public", capabilities={"chat": False, "decisions": False},
                    events=alerts, busy="", prescriptions=[])
        return 200, view

    def do_POST(self):
        self.reply(405, {"error": "The public dashboard supports viewing only."})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--visitor-ip", type=IPv4Address, help="Bind a separate visitor origin on this VPC address at port 8766")
    parser.add_argument("--bundle", type=Path, default=ROOT / "build/sentinel-dataset.zip")
    parser.add_argument("--journal", type=Path, default=ROOT / "build/live.sqlite3")
    parser.add_argument("--clickhouse-config", type=Path)
    parser.add_argument("--timestral-endpoint", type=Path, help="Private endpoint descriptor inside the AWS VPC")
    parser.add_argument("--langfuse-config", type=Path, help="Private risk observability credentials file")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--surge", action="store_true",
                       help="Run the full Surge replay with Mistral agents using the local integration settings")
    modes.add_argument("--surge-model-python", type=Path,
                       help="Run the read-only AgentLogs replay using this co-located Timestral interpreter")
    parser.add_argument("--surge-model-root", type=Path, help="Directory containing the pinned Timestral checkpoint")
    args = parser.parse_args()
    if args.visitor_ip and (not args.visitor_ip.is_private or args.visitor_ip.is_unspecified
                            or args.visitor_ip.is_link_local or args.visitor_ip.is_multicast):
        parser.error("--visitor-ip must be a private unicast address")
    if args.surge_model_python and not (args.surge_model_root and args.clickhouse_config):
        parser.error("--surge-model-python requires --surge-model-root and --clickhouse-config")
    risk_predictor = None
    if args.timestral_endpoint:
        from .risk_timestral import RiskTimestral
        endpoint = json.loads(args.timestral_endpoint.read_text())
        risk_predictor = RiskTimestral(endpoint)
    store = LiveStore(args.journal, args.clickhouse_config)
    console = LiveConsole(store, args.bundle)
    with ExitStack() as stack:
        server = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", args.port), Handler))
        if args.visitor_ip:
            visitor = stack.enter_context(ThreadingHTTPServer((str(args.visitor_ip), 8766), PublicHandler))
            visitor.application = server
        server.console = console
        observer = None
        if args.langfuse_config:
            from .risk_observability import RiskObserver
            observer = RiskObserver.from_file(args.langfuse_config)
            stack.callback(observer.close)
        server.risk = RiskFeed(args.bundle, risk_predictor, observer)
        stack.callback(server.risk.closing.set)
        server.risk.start()
        server.surge = None
        closing = threading.Event()
        if args.surge:
            server.surge_status = "warming_up"
            threading.Thread(target=start_full_surge, args=(server, closing), name="surge-start", daemon=True).start()
        elif args.surge_model_python:
            from .surge.dashboard import DashboardSurge
            server.surge = DashboardSurge(args.clickhouse_config, args.surge_model_python, args.surge_model_root)
            server.surge.start()
        signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown, daemon=True).start())
        console.start()
        try:
            if args.visitor_ip:
                threading.Thread(target=visitor.serve_forever, name="visitor-dashboard", daemon=True).start()
                stack.callback(visitor.shutdown)
            server.serve_forever()
        finally:
            closing.set()
            if args.surge_model_python:
                server.surge.close()
            console.stop()


if __name__ == "__main__":
    main()
