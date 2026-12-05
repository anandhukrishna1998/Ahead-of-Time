-- Build the regular-grid target series that Timestral reads.
-- Every hour (or day) from first to last observation gets a row, zeros included.

TRUNCATE TABLE IF EXISTS sentinel.sessions_hourly;

INSERT INTO sentinel.sessions_hourly
WITH
    bounds AS (
        SELECT toStartOfHour(min(created_at)) AS lo, toStartOfHour(max(created_at)) AS hi
        FROM sentinel.agentlogs_sessions
    ),
    grid AS (
        SELECT s.series_id, (SELECT lo FROM bounds) + toIntervalHour(n.number) AS bucket
        FROM numbers(assumeNotNull(toUInt64(dateDiff('hour', (SELECT lo FROM bounds), (SELECT hi FROM bounds)) + 1))) AS n
        CROSS JOIN (
            SELECT DISTINCT model_family AS series_id FROM sentinel.agentlogs_sessions
            UNION ALL SELECT 'all'
        ) AS s
    ),
    agg AS (
        SELECT
            series_id,
            toStartOfHour(created_at)                       AS bucket,
            count()                                         AS sessions,
            sum(is_failed)                                  AS failed,
            sum(is_cancelled)                               AS cancelled,
            sum(is_timed_out)                               AS timed_out,
            countIf(error_category = 'rate_limit')          AS rate_limited,
            countIf(error_category = 'quota_exhausted')     AS quota_exhausted,
            sum(premium_requests)                           AS premium_requests,
            avgOrNull(duration_s)                           AS avg_duration_s
        FROM sentinel.agentlogs_sessions
        ARRAY JOIN [model_family, 'all'] AS series_id
        GROUP BY series_id, bucket
    )
SELECT
    g.series_id,
    toDateTime(g.bucket, 'UTC')                             AS bucket,
    a.sessions,
    a.failed,
    a.cancelled,
    a.timed_out,
    a.rate_limited,
    a.quota_exhausted,
    a.failed + a.timed_out                                  AS incidents,
    if(a.sessions = 0, 0, (a.failed + a.timed_out) / a.sessions) AS failure_rate,
    a.premium_requests,
    ifNull(a.avg_duration_s, 0)                             AS avg_duration_s
FROM grid AS g
LEFT JOIN agg AS a ON a.series_id = g.series_id AND a.bucket = g.bucket
SETTINGS join_use_nulls = 0;

TRUNCATE TABLE IF EXISTS sentinel.tool_calls_daily;

INSERT INTO sentinel.tool_calls_daily
WITH
    bounds AS (SELECT toDate(min(event_ts)) AS lo, toDate(max(event_ts)) AS hi FROM sentinel.agentlogs_tool_calls),
    grid AS (
        SELECT s.series_id, (SELECT lo FROM bounds) + n.number AS bucket
        FROM numbers(assumeNotNull(toUInt64(dateDiff('day', (SELECT lo FROM bounds), (SELECT hi FROM bounds)) + 1))) AS n
        CROSS JOIN (
            SELECT DISTINCT tool_category AS series_id FROM sentinel.agentlogs_tool_calls
            UNION ALL SELECT 'all'
        ) AS s
    ),
    agg AS (
        SELECT
            series_id,
            toDate(event_ts)                                AS bucket,
            count()                                         AS tool_calls,
            uniqExact(session_id)                           AS sessions,
            countIf(flag_network + flag_credential_path + flag_privilege
                    + flag_force_push + flag_destructive > 0) AS risky_calls,
            sum(flag_network)                               AS network_calls,
            sum(flag_credential_path)                       AS credential_calls,
            sum(flag_privilege)                             AS privilege_calls,
            sum(flag_destructive)                           AS destructive_calls
        FROM sentinel.agentlogs_tool_calls
        ARRAY JOIN [tool_category, 'all'] AS series_id
        GROUP BY series_id, bucket
    )
SELECT g.series_id, g.bucket, a.tool_calls, a.sessions, a.risky_calls,
       a.network_calls, a.credential_calls, a.privilege_calls, a.destructive_calls
FROM grid AS g
LEFT JOIN agg AS a ON a.series_id = g.series_id AND a.bucket = g.bucket
SETTINGS join_use_nulls = 0;

-- Train / holdout split for the backtest: the model never sees September 2026.
CREATE OR REPLACE VIEW sentinel.sessions_hourly_split AS
SELECT *, if(bucket >= toDateTime('2026-09-01 00:00:00', 'UTC'), 'holdout', 'train') AS split
FROM sentinel.sessions_hourly;
