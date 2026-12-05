-- Cutoff-safe one-minute feature aggregation.
-- Parameters: {scenario:String}, {start:DateTime64(3)}, {cutoff:DateTime64(3)}

SELECT
    toStartOfMinute(event_ts) AS bucket,
    workload_id,
    uniqExact(agent_id) AS observed_agents,
    count() AS events,
    countIf(event_type = 'tool_call') AS tool_calls,
    countIf(policy_status = 'denied') AS denied_calls,
    uniqExactIf(session_id, policy_status = 'denied') AS flagged_sessions,
    countIf(outcome = 'error') AS errors
FROM sentinel.agent_events
WHERE scenario_id = {scenario:String}
  AND event_ts >= {start:DateTime64(3)}
  AND event_ts < {cutoff:DateTime64(3)}
  AND ingested_at <= {cutoff:DateTime64(3)}
GROUP BY bucket, workload_id
ORDER BY bucket, workload_id;
