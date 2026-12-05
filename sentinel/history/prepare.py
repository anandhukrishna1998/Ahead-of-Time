"""Turn raw AgentLogs parquet into clean, privacy-safe parquet ready for ClickHouse.

Reads   data/raw/agent_sessions/*.parquet and data/raw/agent_session_logs/*.parquet
Writes  data/clean/agentlogs_sessions.parquet    one row per session (no prompts, users or repos)
        data/clean/agentlogs_tool_calls.parquet  one row per tool call (no command text, only derived flags)

Run:  python -m sentinel.history.prepare
"""

from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parents[2]
RAW = ROOT / "data" / "raw"
CLEAN = ROOT / "data" / "clean"

SESSIONS_SQL = """
SELECT
    id                                              AS session_id,
    created_at,
    completed_at,
    date_diff('second', created_at, completed_at)   AS duration_s,
    coalesce(model, 'unknown')                      AS model,
    CASE
        WHEN model IS NULL                THEN 'unknown'
        WHEN model ILIKE '%opus%'         THEN 'claude-opus'
        WHEN model ILIKE '%sonnet%'       THEN 'claude-sonnet'
        WHEN model ILIKE '%haiku%'        THEN 'claude-haiku'
        WHEN model ILIKE '%gpt%' OR model ILIKE '%codex%' THEN 'gpt'
        WHEN model ILIKE '%gemini%'       THEN 'gemini'
        ELSE 'other'
    END                                             AS model_family,
    coalesce(reasoning_effort, 'default')           AS reasoning_effort,
    state,
    (state = 'failed')::UTINYINT                    AS is_failed,
    (state = 'cancelled')::UTINYINT                 AS is_cancelled,
    (state = 'timed_out')::UTINYINT                 AS is_timed_out,
    CASE
        WHEN error IS NULL OR error = ''            THEN 'none'
        WHEN error ILIKE '%cancelled by the user%'  THEN 'cancelled_by_user'
        WHEN error ILIKE '%rate limit%'             THEN 'rate_limit'
        WHEN error ILIKE '%premium requests%'       THEN 'quota_exhausted'
        WHEN error ILIKE '%timeout%'                THEN 'timeout'
        WHEN error ILIKE '%internal error%'         THEN 'internal_error'
        WHEN error ILIKE '%git%' OR error ILIKE '%pushed to%' THEN 'git_conflict'
        WHEN error ILIKE '%encountered an error%'   THEN 'agent_error'
        ELSE 'other'
    END                                             AS error_category,
    coalesce(event.type, 'unknown')                 AS trigger_type,
    coalesce(premium_requests, 0)::DOUBLE           AS premium_requests,
    coalesce(usage.type, 'none')                    AS usage_type,
    remote_steerable::UTINYINT                      AS remote_steerable,
    log_found::UTINYINT                             AS log_found
FROM read_parquet('{raw}/agent_sessions/*.parquet')
WHERE created_at IS NOT NULL
"""

# One row per tool call. Raw arguments are only used to compute boolean flags, then dropped.
# Tool-call rows have no timestamp of their own: we take the timestamp of the model chunk
# that issued the call (that chunk carries data.created).
EVENTS_SQL = r"""
WITH calls AS (
    SELECT
        session.id                    AS session_id,
        entry_index,
        data.created                  AS event_ts,
        coalesce(data.model, '')      AS model,
        unnest(data.choices[1].delta.tool_calls) AS tc
    FROM read_parquet('{raw}/agent_session_logs/*.parquet')
    WHERE data.choices[1].delta.tool_calls IS NOT NULL
),
named AS (
    SELECT session_id, entry_index, event_ts, model,
           tc.function_name AS tool_name,
           coalesce(tc.function_arguments, '') AS args,
           row_number() OVER (PARTITION BY session_id, entry_index) AS call_index
    FROM calls
    WHERE tc.function_name IS NOT NULL AND event_ts IS NOT NULL
)
SELECT
    md5(session_id || '-' || entry_index || '-' || call_index) AS event_id,
    session_id,
    entry_index,
    call_index::UINTEGER                  AS call_index,
    event_ts,
    tool_name,
    CASE
        WHEN tool_name IN ('bash', 'read_bash', 'write_bash', 'stop_bash', 'shell') THEN 'shell'
        WHEN tool_name IN ('view', 'read_code', 'read_file', 'glob')                 THEN 'read'
        WHEN tool_name IN ('edit', 'create', 'str_replace_editor', 'apply_patch', 'write_file') THEN 'edit'
        WHEN tool_name IN ('rg', 'grep', 'search', 'find')                           THEN 'search'
        WHEN tool_name LIKE 'run_%setup%'                                            THEN 'setup'
        WHEN tool_name IN ('code_review', 'codeql_checker', 'parallel_validation')   THEN 'review'
        WHEN tool_name LIKE 'github%' OR tool_name LIKE '%mcp%'                      THEN 'mcp'
        WHEN tool_name LIKE 'report_%' OR tool_name = 'reply_to_comment'             THEN 'report'
        ELSE 'other'
    END                                   AS tool_category,
    model,
    (tool_name LIKE '%bash%' AND regexp_matches(args, '\b(curl|wget|ssh|scp|nc|ncat|telnet)\b'))::UTINYINT
                                          AS flag_network,
    regexp_matches(args, '(\.env\b|id_rsa|\.ssh/|\.aws/credentials|\.npmrc|\.netrc|\.git-credentials|\.pypirc)')::UTINYINT
                                          AS flag_credential_path,
    (tool_name LIKE '%bash%' AND regexp_matches(args, '\b(sudo|chmod\s+777|chown)\b'))::UTINYINT
                                          AS flag_privilege,
    (tool_name LIKE '%bash%' AND regexp_matches(args, 'git\s+push.*(--force|\s-f\b)'))::UTINYINT
                                          AS flag_force_push,
    (tool_name LIKE '%bash%' AND regexp_matches(args, 'rm\s+-rf'))::UTINYINT
                                          AS flag_destructive
FROM named
"""


def main() -> None:
    CLEAN.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect()
    for name, sql in [("agentlogs_sessions", SESSIONS_SQL), ("agentlogs_tool_calls", EVENTS_SQL)]:
        out = CLEAN / f"{name}.parquet"
        con.execute(f"COPY ({sql.format(raw=RAW)}) TO '{out}' (FORMAT parquet, COMPRESSION zstd)")
        n = con.execute(f"SELECT count(*) FROM read_parquet('{out}')").fetchone()[0]
        print(f"{name}: {n:,} rows -> {out.relative_to(ROOT)}")

    print(duckdb.connect().sql(f"""
        SELECT sum(flag_network) network, sum(flag_credential_path) credential_path,
               sum(flag_privilege) privilege, sum(flag_force_push) force_push,
               sum(flag_destructive) destructive
        FROM read_parquet('{CLEAN}/agentlogs_tool_calls.parquet')"""))


if __name__ == "__main__":
    main()
