CREATE TABLE IF NOT EXISTS sentinel.live_records (
    run_id String,
    kind LowCardinality(String),
    record_id String,
    recorded_at DateTime64(3, 'UTC'),
    payload String
) ENGINE = ReplacingMergeTree
ORDER BY (run_id, kind, record_id)
TTL toDateTime(recorded_at) + INTERVAL 7 DAY;
