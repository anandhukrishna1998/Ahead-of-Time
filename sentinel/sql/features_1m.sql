WITH
    fromUnixTimestamp64Milli({cutoff_ms:Int64}, 'UTC') AS cutoff,
    cutoff - toIntervalMinute({minutes:UInt32}) AS window_start,
    roster AS (
        SELECT workload_id, session_id, active_from, active_until, expects_heartbeat
        FROM sentinel.agent_inventory FINAL
        WHERE dataset_id = {dataset:String} AND scenario_id = {scenario:String}
          AND dataset_id IN (SELECT dataset_id FROM sentinel.dataset_releases FINAL)
          AND active_from < cutoff
    ),
    grid AS (
        SELECT bucket, workload_id, session_id, expects_heartbeat
        FROM roster CROSS JOIN (
            SELECT window_start + toIntervalMinute(number) AS bucket FROM numbers({minutes:UInt32})
        ) AS minutes_grid
        WHERE active_from < bucket + INTERVAL 1 MINUTE AND (isNull(active_until) OR active_until > bucket)
    ),
    facts AS (
        SELECT toStartOfMinute(event_ts) AS bucket, workload_id, session_id,
               count() AS events, countIf(event_type = 'tool_call') AS calls,
               countIf(event_type = 'tool_call' AND policy_status != 'unknown') AS known_calls,
               countIf(event_type = 'tool_call' AND policy_status = 'denied') AS denials,
               countIf(outcome = 'error') AS errors,
               countIf(event_type = 'heartbeat' AND audit_verified = 1) > 0 AS has_heartbeat
        FROM sentinel.agent_events FINAL
        WHERE dataset_id = {dataset:String} AND scenario_id = {scenario:String}
          AND event_ts >= window_start AND event_ts < cutoff AND ingested_at <= cutoff
        GROUP BY bucket, workload_id, session_id
    ),
    totals AS (
        SELECT g.bucket AS bucket, g.workload_id AS workload_id,
               countIf(g.expects_heartbeat) AS expected,
               countIf(g.expects_heartbeat AND f.has_heartbeat) AS verified,
               sum(ifNull(f.events, 0)) AS seen, sum(ifNull(f.calls, 0)) AS calls_seen,
               sum(ifNull(f.known_calls, 0)) AS known, sum(ifNull(f.denials, 0)) AS denied,
               countIf(f.denials > 0) AS flagged, sum(ifNull(f.errors, 0)) AS errors_seen
        FROM grid AS g LEFT JOIN facts AS f USING (bucket, workload_id, session_id)
        GROUP BY g.bucket, g.workload_id
    )
SELECT bucket, workload_id, expected AS expected_sessions, verified AS verified_sessions,
       verified / nullIf(expected, 0) AS audit_coverage,
       if(seen > 0 OR audit_coverage = 1, seen, NULL) AS observed_events,
       if(calls_seen > 0 OR audit_coverage = 1, calls_seen, NULL) AS tool_calls,
       if(flagged > 0 OR (audit_coverage = 1 AND known = calls_seen), flagged, NULL) AS flagged_sessions,
       if(known = calls_seen, 100.0 * denied / nullIf(calls_seen, 0), NULL) AS policy_alert_rate,
       if(errors_seen > 0 OR audit_coverage = 1, errors_seen, NULL) AS observed_errors
FROM totals ORDER BY bucket, workload_id
