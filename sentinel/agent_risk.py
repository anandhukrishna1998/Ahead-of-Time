"""Ten-minute risk of an audited policy denial in the published synthetic replay."""

import json
import math
import time
from bisect import bisect_right
from collections import Counter, defaultdict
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
    calls: int
    errors: int
    denials_2m: int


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
        self.calls = defaultdict(list)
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
        elif event["event_type"] == "tool_call":
            self.calls[minute].append((available, event.get("outcome") == "error"))
            if event["policy_status"] != "denied":
                return
            self.denials[minute].append((available, bool(event.get("peer_agent_id"))))
            # Events at the cutoff itself become eligible only at the next cutoff.
            origin = max(minute + 1, math.ceil(available / 60))
            self.first_visible_denial = min(self.first_visible_denial, origin)

    def denied_count_at(self, minute, origin):
        """Return the count in one closed, observed minute, using arrivals by origin."""
        if not 0 <= minute < origin <= self.minutes or self.heartbeats[minute] > origin * 60:
            return None
        return sum(arrival <= origin * 60 for arrival, _ in self.denials.get(minute, ()))

    def history(self, origin):
        cutoff = origin * 60
        covered = sum(arrival <= cutoff for arrival in self.heartbeats[origin - HORIZON:origin])
        calls = errors = denials = peer_denials = denials_2m = 0
        for minute in range(origin - HORIZON, origin):
            for arrival, error in self.calls.get(minute, ()):
                if arrival <= cutoff:
                    calls += 1
                    errors += error
            for arrival, has_peer in self.denials.get(minute, ()):
                if arrival <= cutoff:
                    denials += 1
                    peer_denials += has_peer
                    denials_2m += minute >= origin - 2
        return History(covered, denials, peer_denials, self.first_visible_denial <= origin,
                       calls, errors, denials_2m)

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


TELEMETRY_FEATURES = ("log_denials_10m", "recent_denial_2m", "peer_linked_denial_10m",
                      "log_tool_calls_10m", "log_tool_errors_10m", "log_other_agents_denied_10m")
FORECAST_FEATURES = ("asinh_workload_denials_q50", "log_workload_denials_q90_minus_q10")
RIDGE = 10.0  # Fixed before holdout evaluation. Consecutive outcome windows overlap.


def _sigmoid(value):
    return 1 / (1 + math.exp(-max(-40.0, min(40.0, value))))


def _fit(examples, alert_budget):
    """Ridge logistic regression, with identical feature rows grouped for fast CPU fits."""
    groups = defaultdict(lambda: [0, 0])
    for features, outcome in examples:
        counts = groups[features]
        counts[0] += 1
        counts[1] += outcome
    width = len(examples[0][0])
    positives = sum(outcome for _, outcome in examples)
    intercept = math.log((positives + 0.5) / (len(examples) - positives + 0.5))
    coefficients = [intercept] + [0.0] * width
    # One balanced pseudo-observation at the origin also keeps a single-class fit finite.
    groups[(0.0,) * width][0] += 1
    groups[(0.0,) * width][1] += 0.5
    rows = list(groups.items())
    columns = [[(i, 1.0) for i in range(len(rows))]]
    for j in range(width):
        columns.append([(i, x[j]) for i, (x, _) in enumerate(rows) if x[j]])
    logits = [intercept] * len(rows)
    for _ in range(100):
        change = 0.0
        for j, column in enumerate(columns):
            penalty = RIDGE if j else 0.0
            gradient, curvature = -penalty * coefficients[j], penalty
            for i, x in column:
                n, k = rows[i][1]
                p = _sigmoid(logits[i])
                gradient += x * (k - n * p)
                curvature += x * x * n * p * (1 - p)
            delta = max(-1.0, min(1.0, gradient / max(curvature, 1e-12)))
            coefficients[j] += delta
            for i, x in column:
                logits[i] += x * delta
            change = max(change, abs(delta))
        if change < 1e-6:
            break
    # Use a strict cutoff to avoid breaking probability ties by agent ID. The
    # number of development alerts cannot exceed the legacy detector's budget.
    scores = sorted((_probability(coefficients, x) for x, _ in examples), reverse=True)
    threshold = scores[alert_budget] if alert_budget < len(scores) else 0.0
    return coefficients, threshold


def _probability(coefficients, features):
    return _sigmoid(coefficients[0] + sum(w * v for w, v in zip(coefficients[1:], features)))


def _validated_forecast(raw, cutoff):
    if raw is None:
        return None
    if not isinstance(raw, dict) or not all(isinstance(raw.get(k), str) for k in ("origin", "target_start")):
        raise ValueError("Timestral forecast requires an origin and target start")
    if _utc(raw["origin"]) != cutoff or _utc(raw["target_start"]) != cutoff:
        raise ValueError("Timestral forecast does not match the scenario minute")
    values = [raw.get(key) for key in ("q10", "q50", "q90")]
    if (not all(type(x) in (float, int) and math.isfinite(x) for x in values)
            or not values[0] <= values[1] <= values[2]):
        raise ValueError("Invalid Timestral risk quantiles")
    return {key: raw[key] for key in ("origin", "target_start", "q10", "q50", "q90")}


@dataclass(frozen=True)
class Observation:
    session: AgentSession
    history: History
    other_denied: int
    forecast: dict | None

    def telemetry(self):
        h = self.history
        return (math.log1p(h.denials), float(h.denials_2m > 0), float(h.peer_denials > 0),
                math.log1p(h.calls), math.log1p(h.errors), math.log1p(self.other_denied))

    def with_forecast(self):
        f = self.forecast
        return self.telemetry() + (math.asinh(f["q50"]), math.log1p(f["q90"] - f["q10"]))


def _frame(scenario, sessions, origin, forecasts):
    histories = [session.history(origin) for session in sessions]
    other = Counter(s.workload for s, h in zip(sessions, histories) if h.denials)
    cutoff = sessions[0].start + origin * MINUTE
    by_workload = {w: _validated_forecast(forecasts.get((scenario, w, origin)), cutoff)
                   for w in {s.workload for s in sessions}}
    return [Observation(s, h, other[s.workload] - int(h.denials > 0), by_workload[s.workload])
            for s, h in zip(sessions, histories)]


def _examples(scenario, sessions, forecasts):
    for origin in range(HORIZON, sessions[0].minutes - HORIZON + 1):
        for obs in _frame(scenario, sessions, origin, forecasts):
            yield origin, obs, obs.session.target(origin)


class Metrics:
    def __init__(self):
        self.n = self.positives = self.true = self.false = 0
        self.first_positives = self.first_hits = 0
        self.square_error = 0.0

    def update(self, probability, elevated, target, previous_denial):
        self.n += 1
        self.positives += target
        self.true += target and elevated
        self.false += not target and elevated
        if target and not previous_denial:
            self.first_positives += 1
            self.first_hits += elevated
        self.square_error += (target - probability) ** 2

    def report(self):
        return {"scored_windows": self.n, "positive_windows": self.positives,
                "true_positives": self.true, "false_positives": self.false,
                "first_positive_windows": self.first_positives, "first_elevated_windows": self.first_hits,
                "repeat_positive_windows": self.positives - self.first_positives,
                "repeat_elevated_windows": self.true - self.first_hits,
                "brier": self.square_error / self.n if self.n else None}


@dataclass(frozen=True)
class RiskScore:
    probability: float
    threshold: float
    mode: str
    telemetry_probability: float
    telemetry_threshold: float

    @property
    def telemetry_above_threshold(self):
        return self.telemetry_probability > self.telemetry_threshold

    @property
    def above_threshold(self):
        return self.probability > self.threshold

    @property
    def elevated(self):
        return self.above_threshold and self.telemetry_above_threshold


class AgentRisk:
    """Fit once, evaluate out-of-sample, then serve a cutoff-safe replay snapshot."""

    def __init__(self, bundle, seconds_per_minute=2.0, *, clock=time.monotonic, forecast_provider=None):
        if not math.isfinite(seconds_per_minute) or seconds_per_minute <= 0:
            raise ValueError("seconds_per_minute must be finite and positive")
        self.dataset_id, train_id, training, self.scenario_id, self.sessions = _load_replays(bundle)
        self.seconds_per_minute = seconds_per_minute
        self.clock = clock
        self.start, self.end = self.sessions[0].start, self.sessions[0].end
        self.forecasts = (forecast_provider({train_id: training, self.scenario_id: self.sessions})
                          if forecast_provider is not None else {})
        rows = [(obs, target) for _, obs, target in _examples(train_id, training, self.forecasts)
                if obs.history.covered == HORIZON and target is not None]
        if not rows:
            raise ValueError("No complete development windows for agent risk")
        windows = Counter(int(obs.history.denials > 0) for obs, _ in rows)
        positives = Counter(int(obs.history.denials > 0) for obs, target in rows if target)
        self.baseline = sum(positives.values()) / len(rows)
        self.rates = [(positives[i] + PRIOR_WINDOWS * self.baseline) / (windows[i] + PRIOR_WINDOWS)
                      for i in range(2)]
        legacy_alerts = sum(self.rates[obs.history.denials > 0] > self.baseline for obs, _ in rows)
        self.telemetry, self.telemetry_threshold = _fit([(obs.telemetry(), y) for obs, y in rows], legacy_alerts)
        matched = [(obs, y) for obs, y in rows if obs.forecast is not None]
        self.full, self.full_threshold = None, None
        self.paired_telemetry, self.paired_threshold = self.telemetry, self.telemetry_threshold
        if matched and len({y for _, y in matched}) == 2:
            budget = sum(self.rates[obs.history.denials > 0] > self.baseline for obs, _ in matched)
            self.full, self.full_threshold = _fit([(obs.with_forecast(), y) for obs, y in matched], budget)
            if len(matched) != len(rows):
                self.paired_telemetry, self.paired_threshold = _fit(
                    [(obs.telemetry(), y) for obs, y in matched], budget)
        self.model = {
            "name": "Multivariable denial risk v2",
            "method": "Ridge logistic regression fit on earlier synthetic telemetry. When available, "
                      "Timestral informs the displayed probability. An alert requires both the combined "
                      "score and the telemetry-only score to exceed their development thresholds. Each "
                      "threshold caps development alerts at the earlier detector's volume. Complete "
                      "ten-minute agent audit coverage is required.",
            "training_scenario_id": train_id, "timestral_used": self.full is not None,
            "features": list(TELEMETRY_FEATURES + (FORECAST_FEATURES if self.full else ())),
            "telemetry_coefficients": dict(zip(("intercept",) + TELEMETRY_FEATURES, self.telemetry)),
            "timestral_coefficients": (dict(zip(("intercept",) + TELEMETRY_FEATURES + FORECAST_FEATURES, self.full))
                                       if self.full else None),
            "training_window_counts": {"all": len(rows), "with_timestral": len(matched)},
            "alert_thresholds": {"telemetry_only": self.telemetry_threshold, "telemetry_timestral": self.full_threshold},
            "ridge_penalty": RIDGE,
            "cohorts": [{"recent_denial": bool(i), "positive_windows": positives[i],
                         "scored_windows": windows[i], "probability": self.rates[i]} for i in range(2)],
            "limitation": "Synthetic replay only. Policy denials can result from mistakes or intentional attempts. "
                          "The corroboration rule was selected after reviewing this replay. "
                          "Its alert performance requires an independent prospective test.",
        }
        self.evaluation, self.warning_origins, self.example_origin = self._evaluate()
        self.started = clock()
        self._lock = Lock()
        self._key = self._snapshot = None

    def _score(self, obs):
        telemetry = _probability(self.telemetry, obs.telemetry())
        if self.full is not None and obs.forecast is not None:
            return RiskScore(_probability(self.full, obs.with_forecast()), self.full_threshold,
                             "telemetry_timestral", telemetry, self.telemetry_threshold)
        return RiskScore(telemetry, self.telemetry_threshold, "telemetry_only", telemetry, self.telemetry_threshold)

    def _evaluate(self):
        names = ("deployed", "telemetry_only", "recurrence_v1")
        all_scores = {key: Metrics() for key in names}
        matched = {key: Metrics() for key in ("telemetry_timestral", "timestral_ungated", "telemetry_only", "recurrence_v1")}
        counts = dict(total_windows=0, missing_history_windows=0, unobserved_target_windows=0)
        baseline = Metrics()
        warnings, peer_warnings = set(), set()
        for origin, obs, target in _examples(self.scenario_id, self.sessions, self.forecasts):
            counts["total_windows"] += 1
            if obs.history.covered != HORIZON:
                if target is None:
                    counts["unobserved_target_windows"] += 1
                else:
                    counts["missing_history_windows"] += 1
                continue
            result = self._score(obs)
            # Bookmarks depend solely on warnings visible at the inspected minute.
            if result.elevated:
                warnings.add(origin)
                if obs.history.peer_denials:
                    peer_warnings.add(origin)
            if target is None:
                counts["unobserved_target_windows"] += 1
                continue
            legacy = self.rates[obs.history.denials > 0]
            predictions = ((result.probability, result.elevated), (result.telemetry_probability, result.telemetry_above_threshold),
                           (legacy, legacy > self.baseline))
            previous = obs.history.previous_denial
            for key, (score, flag) in zip(names, predictions):
                all_scores[key].update(score, flag, target, previous)
            if result.mode == "telemetry_timestral":
                paired = _probability(self.paired_telemetry, obs.telemetry())
                matched["telemetry_timestral"].update(result.probability, result.elevated, target, previous)
                matched["timestral_ungated"].update(result.probability, result.above_threshold, target, previous)
                matched["telemetry_only"].update(paired, paired > self.paired_threshold, target, previous)
                matched["recurrence_v1"].update(legacy, legacy > self.baseline, target, previous)
            baseline.update(self.baseline, False, target, previous)
        return ({**counts, **all_scores["deployed"].report(), "baseline_brier": baseline.report()["brier"],
                 "comparisons": {k: all_scores[k].report() for k in ("telemetry_only", "recurrence_v1")},
                 "forecast_matched": {k: m.report() for k, m in matched.items()},
                 "timestral_scored_windows": matched["telemetry_timestral"].n,
                 "unit": "Overlapping held-out agent-minute windows. First means no prior observed denial."},
                sorted(warnings), min(peer_warnings or warnings, default=None))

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
        for obs in _frame(self.scenario_id, self.sessions, origin, self.forecasts):
            session, history = obs.session, obs.history
            probability = threshold = alert_inputs = None
            if history.covered == HORIZON:
                result = self._score(obs)
                probability, threshold, mode = result.probability, result.threshold, result.mode
                status = "elevated" if result.elevated else "baseline"
                alert_inputs = {"score_above_threshold": result.above_threshold,
                                "telemetry_probability": result.telemetry_probability,
                                "telemetry_threshold": result.telemetry_threshold,
                                "telemetry_above_threshold": result.telemetry_above_threshold}
                evidence = (f"{history.denials} of {history.calls} verified tool calls denied in 10m "
                            f"({history.denials_2m} in 2m, {history.errors} errors). "
                            f"Other agents with observed denials in this workload: {obs.other_denied}.")
                if history.peer_denials:
                    evidence += f" A peer agent was recorded on {history.peer_denials} of these calls."
                if mode == "telemetry_timestral":
                    f = obs.forecast
                    evidence += (f" Timestral projects {f['q50']:.3g} workload denials in 10m "
                                 f"(q10–q90 {f['q10']:.3g} to {f['q90']:.3g}).")
                else:
                    evidence += " Scored with the telemetry-only model."
            else:
                status = mode = "insufficient_data"
                evidence = f"Heartbeats available for {history.covered} of 10 preceding minutes."
            agents.append({"agent_id": session.agent_id, "session_id": session.session_id,
                           "workload": session.workload, "probability": probability,
                           "score_mode": mode, "alert_threshold": threshold, "alert_inputs": alert_inputs,
                           "timestral": obs.forecast,
                           "features": {"denied_calls_10m": history.denials, "denied_calls_2m": history.denials_2m,
                                        "peer_linked_denied_calls_10m": history.peer_denials, "tool_calls_10m": history.calls,
                                        "tool_errors_10m": history.errors, "other_agents_denied_10m": obs.other_denied},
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
