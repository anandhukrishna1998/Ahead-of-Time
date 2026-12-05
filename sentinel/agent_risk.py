"""Ten-minute risk of an audited policy denial in the published synthetic replay."""

import json
import math
import time
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from threading import Lock
from zipfile import ZipFile


HORIZON = 10
PRIOR_WINDOWS = 10
MINUTE = timedelta(minutes=1)


def _utc(value):
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("Replay timestamps require an explicit UTC offset")
    return parsed.astimezone(timezone.utc)


def _verified_rows(archive, manifest, table):
    spec = manifest["tables"][table]
    member = archive.getinfo(table + ".jsonl")
    if member.file_size > 128 * 1024 * 1024 or not 1 <= spec["rows"] <= 250_000:
        raise ValueError(f"Unsupported {table} volume")
    digest, count = sha256(), 0
    with archive.open(member) as stream:
        for line in stream:
            count += 1
            if count > spec["rows"]:
                raise ValueError(f"{table} row count mismatch")
            digest.update(line)
            yield json.loads(line)
    if count != spec["rows"] or digest.hexdigest() != spec["sha256"]:
        raise ValueError(f"{table} does not match the dataset manifest")


@dataclass(frozen=True)
class History:
    covered: int
    denials: int
    peer_denials: int
    previous_denial: bool


class AgentSession:
    def __init__(self, row):
        self.agent_id = row["agent_id"]
        self.session_id = row["session_id"]
        self.workload = row["workload_id"]
        self.start, self.end = _utc(row["active_from"]), _utc(row["active_until"])
        if any(t.second or t.microsecond for t in (self.start, self.end)):
            raise ValueError("Expected whole-minute replay boundaries")
        self.minutes = (self.end - self.start) // MINUTE
        if not 2 * HORIZON <= self.minutes <= 1440:
            raise ValueError("Unsupported replay session duration")
        self.heartbeats = [math.inf] * self.minutes
        self.denials = defaultdict(list)
        self.first_visible_denial = math.inf
        self.latest_arrival = self.start

    def observe(self, event):
        when, arrival = _utc(event["event_ts"]), _utc(event["ingested_at"])
        minute = (when - self.start) // MINUTE
        if not 0 <= minute < self.minutes or arrival < when:
            raise ValueError("Replay event has inconsistent timing")
        available = (arrival - self.start).total_seconds()
        self.latest_arrival = max(arrival, self.latest_arrival)
        if event["event_type"] == "heartbeat":
            self.heartbeats[minute] = min(self.heartbeats[minute], available)
        elif event["event_type"] == "tool_call" and event["policy_status"] == "denied":
            self.denials[minute].append((available, bool(event.get("peer_agent_id"))))
            # Events at the cutoff itself become eligible only at the next cutoff.
            origin = max(minute + 1, math.ceil(available / 60))
            self.first_visible_denial = min(self.first_visible_denial, origin)

    def history(self, origin):
        cutoff = origin * 60
        covered = sum(arrival <= cutoff for arrival in self.heartbeats[origin - HORIZON:origin])
        denials = peer_denials = 0
        for minute in range(origin - HORIZON, origin):
            for arrival, has_peer in self.denials.get(minute, ()):
                if arrival <= cutoff:
                    denials += 1
                    peer_denials += has_peer
        return History(covered, denials, peer_denials, self.first_visible_denial <= origin)

    def target(self, origin):
        """Offline outcome only. Require a fully observed [origin, origin + 10m)."""
        end = origin + HORIZON
        if end > self.minutes or any(math.isinf(ts) for ts in self.heartbeats[origin:end]):
            return None
        return any(minute in self.denials for minute in range(origin, end))


def _load_replays(path):
    sessions = {}
    seen_scenarios = set()
    with ZipFile(path) as archive:
        if archive.getinfo("manifest.json").file_size > 1024 * 1024:
            raise ValueError("Unexpected manifest size")
        manifest = json.loads(archive.read("manifest.json"))
        dataset_id = manifest.pop("dataset_id")
        encoded = json.dumps(manifest, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        if manifest["format"] != 1 or sha256(encoded).hexdigest() != dataset_id:
            raise ValueError("Invalid dataset manifest")
        for row in _verified_rows(archive, manifest, "agent_inventory"):
            if row["expects_heartbeat"] is True:
                key = (row["scenario_id"], row["session_id"])
                if key in sessions:
                    raise ValueError("Duplicate replay session")
                sessions[key] = AgentSession(row)
        for row in _verified_rows(archive, manifest, "agent_events"):
            if row["source"] == "digital_twin" and row["audit_verified"] is True:
                session = sessions.get((row["scenario_id"], row["session_id"]))
                if session is None or session.agent_id != row["agent_id"]:
                    raise ValueError("Replay event does not match the inventory")
                seen_scenarios.add(row["scenario_id"])
                session.observe(row)

    cohorts = defaultdict(list)
    for (scenario, _), session in sessions.items():
        if scenario in seen_scenarios:
            cohorts[scenario].append(session)
    if len(cohorts) != 2:
        raise ValueError("Expected chronological development and held-out digital twin replays")
    for cohort in cohorts.values():
        if len({(s.start, s.end) for s in cohort}) != 1 or len({s.agent_id for s in cohort}) != len(cohort):
            raise ValueError("Expected one time-aligned replay session per agent")
    development, holdout = sorted(cohorts, key=lambda key: cohorts[key][0].start)
    training = cohorts[development]
    held = cohorts[holdout]
    if training[0].end > held[0].start or any(s.latest_arrival > held[0].start for s in training):
        raise ValueError("Development observations must be finalized before the held-out replay")
    if {s.agent_id for s in training}.intersection(s.agent_id for s in held):
        raise ValueError("Expected a disjoint held-out agent population")
    return dataset_id, development, training, holdout, held


def _examples(sessions):
    for session in sessions:
        for origin in range(HORIZON, session.minutes - HORIZON + 1):
            yield origin, session.history(origin), session.target(origin)


class AgentRisk:
    """Fit once, evaluate out-of-sample, then serve a cutoff-safe replay snapshot."""

    def __init__(self, bundle, seconds_per_minute=2.0, *, clock=time.monotonic):
        if not math.isfinite(seconds_per_minute) or seconds_per_minute <= 0:
            raise ValueError("seconds_per_minute must be finite and positive")
        self.dataset_id, train_id, training, self.scenario_id, self.sessions = _load_replays(bundle)
        self.seconds_per_minute = seconds_per_minute
        self.clock = clock
        self.start, self.end = self.sessions[0].start, self.sessions[0].end
        # Two development cohorts defined before scoring the held-out population.
        windows, positives = [0, 0], [0, 0]
        for _, history, target in _examples(training):
            if history.covered == HORIZON and target is not None:
                group = int(history.denials > 0)
                windows[group] += 1
                positives[group] += target
        if not sum(windows):
            raise ValueError("No complete development windows for agent risk")
        self.baseline = sum(positives) / sum(windows)
        self.rates = [(p + PRIOR_WINDOWS * self.baseline) / (n + PRIOR_WINDOWS)
                      if n else self.baseline for p, n in zip(positives, windows)]
        self.model = {
            "name": "Empirical denial recurrence v1",
            "method": "Development frequency by presence of an observed denial in the preceding ten minutes, "
                      "smoothed with ten windows at the development base rate. Elevated means above that base rate.",
            "training_scenario_id": train_id,
            "cohorts": [{"recent_denial": bool(i), "positive_windows": positives[i],
                         "scored_windows": windows[i], "probability": self.rates[i]} for i in range(2)],
            "limitation": "Synthetic replay only. A denial records an attempted action blocked by policy. "
                          "This model estimates recurrence and cannot establish intent.",
        }
        self.evaluation, self.warning_origins, self.example_origin = self._evaluate()
        self.started = clock()
        self._lock = Lock()
        self._key = self._snapshot = None

    def _evaluate(self):
        metrics = dict(total_windows=0, scored_windows=0, positive_windows=0,
                       first_positive_windows=0, first_elevated_windows=0,
                       repeat_positive_windows=0, repeat_elevated_windows=0,
                       true_positives=0, false_positives=0, missing_history_windows=0,
                       unobserved_target_windows=0)
        squared = constant_squared = 0.0
        warnings, peer_warnings = set(), set()
        for origin, history, target in _examples(self.sessions):
            metrics["total_windows"] += 1
            probability = self.rates[history.denials > 0]
            elevated = probability > self.baseline
            # Archive navigation follows observed warnings only. Outcome labels
            # never select the example and never feed the prediction.
            if history.covered == HORIZON and elevated:
                warnings.add(origin)
                if history.peer_denials:
                    peer_warnings.add(origin)
            if target is None:
                metrics["unobserved_target_windows"] += 1
                continue
            if history.covered != HORIZON:
                metrics["missing_history_windows"] += 1
                continue
            metrics["scored_windows"] += 1
            squared += (target - probability) ** 2
            constant_squared += (target - self.baseline) ** 2
            if target:
                prefix = "repeat" if history.previous_denial else "first"
                metrics["positive_windows"] += 1
                metrics[prefix + "_positive_windows"] += 1
                metrics[prefix + "_elevated_windows"] += elevated
                metrics["true_positives"] += elevated
            elif elevated:
                metrics["false_positives"] += 1
        n = metrics["scored_windows"]
        metrics.update(brier=squared / n if n else None, baseline_brier=constant_squared / n if n else None,
                       unit="Overlapping held-out agent-minute windows. First means no prior observed denial.")
        return metrics, sorted(warnings), min(peer_warnings or warnings, default=None)

    def snapshot(self):
        step = max(0, int((self.clock() - self.started) / self.seconds_per_minute))
        cycle, offset = divmod(step, self.sessions[0].minutes - 2 * HORIZON + 1)
        origin = HORIZON + offset
        with self._lock:
            if self._key != step:
                self._snapshot = self._at(origin, cycle + 1)
                self._key = step
            return self._snapshot

    def snapshot_at(self, cutoff):
        """Inspect a scoreable historical UTC minute without moving the running clock."""
        if not isinstance(cutoff, datetime) or cutoff.utcoffset() is None or cutoff.second or cutoff.microsecond:
            raise ValueError("A timezone-aware whole-minute cutoff is required")
        origin = (cutoff.astimezone(timezone.utc) - self.start) // MINUTE
        if not HORIZON <= origin <= self.sessions[0].minutes - HORIZON:
            raise ValueError("Cutoff is outside the scoreable replay")
        return self._at(origin, None)

    def _at(self, origin, cycle):
        agents = []
        for session in self.sessions:
            history = session.history(origin)
            probability = None
            if history.covered == HORIZON:
                probability = self.rates[history.denials > 0]
                status = "elevated" if probability > self.baseline else "baseline"
                evidence = (f"{history.denials} verified denied tool "
                            f"{'call' if history.denials == 1 else 'calls'} in the preceding 10 minutes.")
                if history.peer_denials:
                    evidence += f" A peer agent was recorded on {history.peer_denials} of these calls."
            else:
                status = "insufficient_data"
                evidence = f"Heartbeats available for {history.covered} of 10 preceding minutes."
            agents.append({"agent_id": session.agent_id, "session_id": session.session_id,
                           "workload": session.workload, "probability": probability,
                           "status": status, "evidence": evidence, "coverage": history.covered / HORIZON,
                           "denied_calls": history.denials, "peer_denied_calls": history.peer_denials})
        agents.sort(key=lambda a: (a["probability"] is None, -(a["probability"] or 0), a["agent_id"]))
        cutoff = self.start + origin * MINUTE
        past = bisect_right(self.warning_origins, origin)
        recent = self.start + self.warning_origins[past - 1] * MINUTE if past else None
        example = self.start + self.example_origin * MINUTE if self.example_origin is not None else None
        return {"status": "ready", "source": "Held-out synthetic agent-session replay",
                "target": "At least one audit-verified policy-denied tool call in the next 10 minutes",
                "dataset_id": self.dataset_id, "scenario_id": self.scenario_id,
                "as_of": cutoff.isoformat(), "window_end": (cutoff + HORIZON * MINUTE).isoformat(),
                "horizon_minutes": HORIZON, "baseline": self.baseline, "agents": agents,
                "model": self.model, "evaluation": self.evaluation,
                "replay": {"seconds_per_minute": self.seconds_per_minute, "cycle": cycle,
                           "mode": "live" if cycle is not None else "historical",
                           "recent_warning_as_of": recent.isoformat() if recent else None,
                           "example_elevated_cutoff": example.isoformat() if example else None,
                           "start": (self.start + HORIZON * MINUTE).isoformat(),
                           "end": (self.end - HORIZON * MINUTE).isoformat()}}
