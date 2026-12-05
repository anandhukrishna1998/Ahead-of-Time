-- AgentLogs history schema (database: agentlogs). Statements are separated by ";" on their own line end.
-- Raw (cleaned) tables -----------------------------------------------------------

CREATE DATABASE IF NOT EXISTS agentlogs;

CREATE TABLE IF NOT EXISTS agentlogs.sessions
(
    session_id        String,
    created_at        DateTime64(3, 'UTC'),
    completed_at      Nullable(DateTime64(3, 'UTC')),
    duration_s        Nullable(Int64),
    model             LowCardinality(String),
    model_family      LowCardinality(String),
    reasoning_effort  LowCardinality(String),
    state             LowCardinality(String),
    is_failed         UInt8,
    is_cancelled      UInt8,
    is_timed_out      UInt8,
    error_category    LowCardinality(String),
    trigger_type      LowCardinality(String),
    premium_requests  Float64,
    usage_type        LowCardinality(String),
    remote_steerable  UInt8,
    log_found         UInt8,
    is_synthetic      UInt8 DEFAULT 0
)
ENGINE = MergeTree
PARTITION BY toYYYYMM(created_at)
ORDER BY (model_family, created_at);

CREATE TABLE IF NOT EXISTS agentlogs.tool_calls
(
    event_id              String,
    session_id            String,
    entry_index           Int64,
    call_index            UInt32,
    event_ts              DateTime64(3, 'UTC'),
    tool_name             LowCardinality(String),
    tool_category         LowCardinality(String),
    model                 LowCardinality(String),
    flag_network          UInt8,
    flag_credential_path  UInt8,
    flag_privilege        UInt8,
    flag_force_push       UInt8,
    flag_destructive      UInt8,
    is_synthetic          UInt8 DEFAULT 0
)
ENGINE = MergeTree
PARTITION BY toYYYYMM(event_ts)
ORDER BY (session_id, event_ts, entry_index, call_index);

-- One model-ready table for Timestral: target + covariates + split, one row per series per hour.

CREATE TABLE IF NOT EXISTS agentlogs.forecast_input
(
    series_id         LowCardinality(String),   -- all, claude-sonnet, claude-opus, gpt
    ts                DateTime('UTC'),          -- start of the hour
    split             LowCardinality(String),   -- train (< 2026-09-01) or holdout
    -- target
    incidents         UInt32,                   -- failed + timed_out sessions started this hour
    -- target parts
    failed            UInt32,
    timed_out         UInt32,
    -- past covariates (known only after the hour)
    sessions          UInt32,
    cancelled         UInt32,
    rate_limited      UInt32,
    quota_exhausted   UInt32,
    git_conflict      UInt32,
    agent_error       UInt32,
    internal_error    UInt32,
    failure_rate      Float32,                  -- incidents / sessions, 0 if no sessions
    premium_requests  Float32,
    avg_duration_s    Float32,
    tool_calls        UInt32,                   -- from the 2 sampled log shards only
    risky_tool_calls  UInt32,
    -- future-known covariates (calendar)
    hour_of_day       UInt8,
    day_of_week       UInt8,                    -- 1 = Monday
    is_weekend        UInt8
)
ENGINE = MergeTree
ORDER BY (series_id, ts);
