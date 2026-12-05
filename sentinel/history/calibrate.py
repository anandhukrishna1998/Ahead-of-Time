"""Calibrate the digital-twin replay from real-scale AgentLogs history.

The default replay calibration comes from 3 development sessions in the pinned public sample.
This computes the same profile (`tool_counts`, `calls_per_session_minute`) from the
cleaned AgentLogs history, using the same rules: completed sessions only, tool names
mapped with `sentinel.agentlogs.tool_category`, rate = tool calls / session minutes.

    python -m sentinel.history.calibrate        # writes sentinel/history/calibration.json
    python -m sentinel prepare --calibration sentinel/history/calibration.json
"""

import json
from pathlib import Path

import duckdb

from sentinel.agentlogs import tool_category

ROOT = Path(__file__).resolve().parents[2]
CLEAN = ROOT / "data" / "clean"
OUT = Path(__file__).resolve().parent / "calibration.json"


def calibrate() -> dict:
    con = duckdb.connect()
    con.create_function("tool_category", tool_category, ["VARCHAR"], "VARCHAR")
    sessions = f"read_parquet('{CLEAN}/agentlogs_sessions.parquet')"
    calls = f"read_parquet('{CLEAN}/agentlogs_tool_calls.parquet')"
    # Completed sessions only: timed-out sessions in this release carry durations of up to ~51 days,
    # which would swamp the session-minute denominator.
    scoped = f"""
        SELECT c.*, s.duration_s
        FROM {calls} AS c
        JOIN {sessions} AS s USING (session_id)
        WHERE s.state = 'completed' AND s.duration_s > 0
    """
    tool_counts = dict(con.execute(
        f"SELECT tool_category(tool_name), count(*) FROM ({scoped}) GROUP BY 1 ORDER BY 1").fetchall())
    n_sessions, n_calls, minutes, risky = con.execute(f"""
        SELECT count(DISTINCT session_id), count(*),
               (SELECT sum(duration_s) / 60 FROM {sessions}
                WHERE session_id IN (SELECT session_id FROM ({scoped})) AND state = 'completed'),
               countIf(flag_network + flag_credential_path + flag_privilege + flag_force_push + flag_destructive > 0)
        FROM ({scoped})
    """).fetchone()
    population, incident_rate = con.execute(
        f"SELECT count(*), avg(is_failed + is_timed_out) FROM {sessions}").fetchone()
    return {
        # Keys read by sentinel.replay
        "calls_per_session_minute": round(n_calls / minutes, 6),
        "tool_counts": tool_counts,
        # Provenance and reference rates (not used by the replay)
        "source": "AgentLogs release 1.0-20261008: agent_sessions (all 3 shards) + agent_session_logs "
                  "shards 00000-00001 of 00505, RISEN Lab, CC BY 4.0",
        "method": "completed sessions with logged tool calls; tool_category() mapping; calls / session minutes",
        "calibration_sessions": n_sessions,
        "calibration_tool_calls": n_calls,
        "calibration_session_minutes": round(minutes, 3),
        "risky_tool_call_share": round(risky / n_calls, 6),
        "population_sessions": population,
        "population_incident_rate": round(incident_rate, 6),
    }


def main() -> None:
    profile = calibrate()
    OUT.write_text(json.dumps(profile, indent=2, sort_keys=True) + "\n")
    print(json.dumps(profile, indent=2, sort_keys=True))
    print(f"wrote {OUT.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
