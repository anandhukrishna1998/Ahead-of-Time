CREATE TABLE IF NOT EXISTS sentinel.agent_outputs (
    run_id String,
    trace_id String,
    agent LowCardinality(String),
    kind LowCardinality(String),
    status LowCardinality(String),
    payload String,
    created_at DateTime64(3, 'UTC') DEFAULT now64(3)
) ENGINE = MergeTree
ORDER BY (run_id, created_at);
