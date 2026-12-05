-- Build agentlogs.forecast_input: the one model-ready table Timestral reads.
-- Every hour from first to last session gets a row for each series, zeros included.

TRUNCATE TABLE IF EXISTS agentlogs.forecast_input;

INSERT INTO agentlogs.forecast_input
WITH
    bounds AS (
        SELECT toStartOfHour(min(created_at)) AS lo, toStartOfHour(max(created_at)) AS hi
        FROM agentlogs.sessions
    ),
    grid AS (
        SELECT s.series_id, (SELECT lo FROM bounds) + toIntervalHour(n.number) AS ts
        FROM numbers(assumeNotNull(toUInt64(dateDiff('hour', (SELECT lo FROM bounds), (SELECT hi FROM bounds)) + 1))) AS n
        CROSS JOIN (SELECT arrayJoin(['all', 'claude-sonnet', 'claude-opus', 'gpt']) AS series_id) AS s
    ),
    sess AS (
        SELECT
            series_id,
            toStartOfHour(created_at)                   AS ts,
            count()                                     AS sessions,
            sum(is_failed)                              AS failed,
            sum(is_timed_out)                           AS timed_out,
            sum(is_cancelled)                           AS cancelled,
            countIf(error_category = 'rate_limit')      AS rate_limited,
            countIf(error_category = 'quota_exhausted') AS quota_exhausted,
            countIf(error_category = 'git_conflict')    AS git_conflict,
            countIf(error_category = 'agent_error')     AS agent_error,
            countIf(error_category = 'internal_error')  AS internal_error,
            sum(premium_requests)                       AS premium_requests,
            avgOrNull(duration_s)                       AS avg_duration_s
        FROM agentlogs.sessions
        ARRAY JOIN [model_family, 'all'] AS series_id
        GROUP BY series_id, ts
    ),
    calls AS (
        SELECT
            series_id,
            toStartOfHour(event_ts)                     AS ts,
            count()                                     AS tool_calls,
            countIf(flag_network + flag_credential_path + flag_privilege
                    + flag_force_push + flag_destructive > 0) AS risky_tool_calls
        FROM agentlogs.tool_calls
        ARRAY JOIN [multiIf(lower(model) LIKE '%opus%', 'claude-opus',
                            lower(model) LIKE '%sonnet%', 'claude-sonnet',
                            lower(model) LIKE '%gpt%' OR lower(model) LIKE '%codex%', 'gpt',
                            'other'), 'all'] AS series_id
        GROUP BY series_id, ts
    )
SELECT
    g.series_id,
    toDateTime(g.ts, 'UTC')                                         AS ts,
    if(g.ts >= toDateTime('2026-09-01 00:00:00', 'UTC'), 'holdout', 'train') AS split,
    s.failed + s.timed_out                                          AS incidents,
    s.failed,
    s.timed_out,
    s.sessions,
    s.cancelled,
    s.rate_limited,
    s.quota_exhausted,
    s.git_conflict,
    s.agent_error,
    s.internal_error,
    if(s.sessions = 0, 0, (s.failed + s.timed_out) / s.sessions)    AS failure_rate,
    s.premium_requests,
    ifNull(s.avg_duration_s, 0)                                     AS avg_duration_s,
    c.tool_calls,
    c.risky_tool_calls,
    toHour(g.ts)                                                    AS hour_of_day,
    toDayOfWeek(g.ts)                                               AS day_of_week,
    toDayOfWeek(g.ts) >= 6                                          AS is_weekend
FROM grid AS g
LEFT JOIN sess  AS s ON s.series_id = g.series_id AND s.ts = g.ts
LEFT JOIN calls AS c ON c.series_id = g.series_id AND c.ts = g.ts
SETTINGS join_use_nulls = 0;

-- Compatibility views in sentinel for code on feature/sentinel-mvp, which still reads these names.
-- They hold no data; drop them once that code reads agentlogs.* directly.
CREATE DATABASE IF NOT EXISTS sentinel;

CREATE OR REPLACE VIEW sentinel.sessions_hourly AS
SELECT series_id, ts AS bucket, sessions, failed, cancelled, timed_out, rate_limited, quota_exhausted,
       incidents, failure_rate, premium_requests, avg_duration_s
FROM agentlogs.forecast_input;

CREATE OR REPLACE VIEW sentinel.sessions_hourly_split AS
SELECT series_id, ts AS bucket, split, sessions, failed, cancelled, timed_out, rate_limited, quota_exhausted,
       incidents, failure_rate, premium_requests, avg_duration_s
FROM agentlogs.forecast_input;

CREATE OR REPLACE VIEW sentinel.agentlogs_tool_calls AS
SELECT * FROM agentlogs.tool_calls;
