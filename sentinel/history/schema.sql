-- Sentinel ClickHouse schema. Statements are separated by ";" on their own line end.
-- Raw (cleaned) tables -----------------------------------------------------------

CREATE DATABASE IF NOT EXISTS sentinel;

CREATE TABLE IF NOT EXISTS sentinel.agentlogs_sessions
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

CREATE TABLE IF NOT EXISTS sentinel.agentlogs_tool_calls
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

-- Target series for Timestral (rebuilt by features.sql) --------------------------

CREATE TABLE IF NOT EXISTS sentinel.sessions_hourly
(
    series_id         LowCardinality(String),   -- model_family, or 'all'
    bucket            DateTime('UTC'),
    sessions          UInt64,
    failed            UInt64,
    cancelled         UInt64,
    timed_out         UInt64,
    rate_limited      UInt64,
    quota_exhausted   UInt64,
    incidents         UInt64,                   -- failed + timed_out  (main target)
    failure_rate      Float64,                  -- incidents / sessions, 0 when no sessions
    premium_requests  Float64,
    avg_duration_s    Float64
)
ENGINE = MergeTree
ORDER BY (series_id, bucket);

CREATE TABLE IF NOT EXISTS sentinel.tool_calls_daily
(
    series_id         LowCardinality(String),   -- tool_category, or 'all'
    bucket            Date,
    tool_calls        UInt64,
    sessions          UInt64,
    risky_calls       UInt64,                   -- any flag_* set
    network_calls     UInt64,
    credential_calls  UInt64,
    privilege_calls   UInt64,
    destructive_calls UInt64
)
ENGINE = MergeTree
ORDER BY (series_id, bucket);

-- Forecasts and agent outputs (written by the app) -------------------------------

CREATE TABLE IF NOT EXISTS sentinel.forecasts
(
    forecast_id   String,
    created_at    DateTime64(3, 'UTC') DEFAULT now64(3),
    model_id      LowCardinality(String),       -- e.g. timestral-28m
    source_table  LowCardinality(String),       -- e.g. sessions_hourly
    series_id     LowCardinality(String),
    target        LowCardinality(String),       -- e.g. incidents
    origin_ts     DateTime('UTC'),              -- last observed bucket used
    horizon_step  UInt16,
    target_ts     DateTime('UTC'),
    q10           Float64,
    q50           Float64,
    q90           Float64,
    q95           Nullable(Float64),
    is_backtest   UInt8,
    trace_id      String DEFAULT ''
)
ENGINE = MergeTree
ORDER BY (source_table, series_id, target, origin_ts, horizon_step);

CREATE TABLE IF NOT EXISTS sentinel.agent_outputs
(
    run_id      String,
    trace_id    String,
    created_at  DateTime64(3, 'UTC') DEFAULT now64(3),
    agent       LowCardinality(String),         -- orchestrator, data, forecast, critic, drafter
    kind        LowCardinality(String),         -- plan, evidence, proposal, critique, approval
    status      LowCardinality(String),         -- pending, approved, rejected
    payload     String                          -- JSON
)
ENGINE = MergeTree
ORDER BY (run_id, created_at);
