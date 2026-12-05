from collections import Counter, defaultdict
from datetime import timedelta
from hashlib import sha256
from urllib.request import urlopen

import pyarrow as pa
import pyarrow.parquet as pq

from .model import event, identifier, timestamp


RELEASE = "1.0-20261008"
REVISION = "39d14cb6239243c5c1324dfc08a06b5cf3def613"
BASE = f"https://raw.githubusercontent.com/risenlab/agentlogs/{REVISION}/data/dataset-sample"
FILES = {
    "agent_sessions": (12174, "863e8cca5968a67c8929b4ca136e32170db27a790e2031bbc1963770499967ba"),
    "agent_session_logs": (440157, "5c7ad0badfee05c12709605013e43c11fe4512405239b2cb2c66e8d2156732f3"),
}
CALL_FIELDS = [
    f"data.choices.list.element.{branch}.tool_calls.list.element.{column}"
    for branch in ("delta", "message") for column in ("id", "function_name")
] + ["data.choices.list.element.delta.tool_calls.list.element.custom_name"]


def sample(table, columns):
    size, digest = FILES[table]
    with urlopen(f"{BASE}/{table}/part_00000_of_00001.parquet", timeout=30) as response:
        data = response.read(size + 1)
    if len(data) != size or sha256(data).hexdigest() != digest:
        raise ValueError(f"{table} does not match the pinned AgentLogs release")
    parquet = pq.ParquetFile(pa.BufferReader(data))
    return parquet.read(columns=columns).to_pylist()


def tool_category(name):
    if name in {"bash", "shell", "powershell"}:
        return "shell"
    if name in {"view", "read", "grep", "glob", "search"}:
        return "read"
    if name in {"edit", "create", "apply_patch", "str_replace"}:
        return "edit"
    if name in {"think", "report_progress"}:
        return "planning"
    return "other"


def normalize(sessions, logs, tables):
    # Hold out the most recent task, including its earlier sessions. Other tasks
    # straddling the cutoff are excluded from development calibration.
    latest_task = max(sessions, key=lambda row: row["created_at"])["task"]["id"]
    groups = defaultdict(list)
    for row in sessions:
        groups[row["task"]["id"]].append(row)
    cutoff = min(s["created_at"] for s in groups[latest_task])
    index = {}
    splits = {}
    dev_minutes = 0.0
    tool_counts = Counter()
    session_errors = []
    events = tables["agent_events"]
    for task, group in groups.items():
        ends_before = all(s["completed_at"] and s["completed_at"] < cutoff for s in group)
        split = "holdout" if task == latest_task else ("development" if ends_before else "excluded")
        scenario = identifier("scenario", "agentlogs", RELEASE, split)
        splits[scenario] = split
        for s in group:
            sid = identifier("session", "agentlogs", s["id"])
            index[s["id"]] = scenario, sid, split
            start, end = s["created_at"], s["completed_at"]
            common = (scenario, sid, "coding")
            events.append(event(*common, start, start, "session_start", "start", source="agentlogs"))
            if end:
                status = {"completed": "ok", "failed": "error", "error": "error"}.get(s["state"], "unknown")
                events.append(event(*common, end, end, "session_end", "end", source="agentlogs", outcome=status))
                if split == "development":
                    dev_minutes += max((end - start) / timedelta(minutes=1), 0)
                    if status != "unknown":
                        session_errors.append(status == "error")
            tables["agent_inventory"].append({
                "scenario_id": scenario, "session_id": sid, "agent_id": identifier("agent", sid),
                "workload_id": "coding", "role": "coding_assistant", "active_from": timestamp(start),
                "active_until": timestamp(end) if end else None, "expects_heartbeat": False,
            })
    for scenario, split in sorted(splits.items()):
        tables["scenario_splits"].append({"scenario_id": scenario, "split": split, "source": "agentlogs"})

    missing = 0
    first_calls = {}
    for row in logs:
        data = row["data"] or {}
        when = data.get("created")
        if when is None:
            missing += 1
            continue
        scenario, sid, split = index[row["session"]["id"]]
        kind = "model_chunk" if data.get("object") == "chat.completion.chunk" else "log_event"
        outcome = "error" if (data.get("error") or {}).get("code") else "unknown"
        events.append(event(scenario, sid, "coding", when, when, kind, f"log:{row['entry_index']}",
                            source="agentlogs", outcome=outcome))
        for choice in data.get("choices") or []:
            for branch in ("delta", "message"):
                for call in ((choice or {}).get(branch) or {}).get("tool_calls") or []:
                    if not call or not call.get("id"):
                        continue
                    key = (sid, call["id"])
                    previous = first_calls.get(key)
                    if previous is None or when < previous[0]:
                        category = tool_category(call.get("function_name") or call.get("custom_name"))
                        first_calls[key] = when, category, scenario, split
    for (sid, call_id), (when, category, scenario, split) in sorted(first_calls.items()):
        events.append(event(scenario, sid, "coding", when, when, "tool_call", f"call:{call_id}",
                            tool=category, source="agentlogs"))
        if split == "development":
            tool_counts[category] += 1
    if not dev_minutes or not tool_counts:
        raise ValueError("No development activity available to calibrate the replay")
    profile = {"calls_per_session_minute": sum(tool_counts.values()) / dev_minutes,
               "tool_counts": dict(sorted(tool_counts.items())),
               "development_session_minutes": dev_minutes,
               "development_completed_sessions": len(session_errors),
               "development_failed_sessions": sum(session_errors)}
    return {
        "release": RELEASE, "repository_revision": REVISION, "sessions": len(sessions),
        "attribution": "AgentLogs, RISEN Lab, Radboud University",
        "source_url": f"https://github.com/risenlab/agentlogs/tree/{REVISION}/data/dataset-sample",
        "license": "CC BY 4.0", "license_url": "https://creativecommons.org/licenses/by/4.0/",
        "modifications": "Projected metadata, pseudonymized IDs, omitted untimed logs, deduplicated tool calls.",
        "log_rows": len(logs), "skipped_untimed_log_rows": missing, "distinct_timed_calls": len(first_calls),
        "calibration": profile,
    }


def add_agentlogs(tables):
    sessions = sample("agent_sessions", ["id", "task.id", "created_at", "completed_at", "state"])
    logs = sample("agent_session_logs", ["session.id", "entry_index", "data.created", "data.object",
                                         "data.error.code", *CALL_FIELDS])
    return normalize(sessions, logs, tables)
