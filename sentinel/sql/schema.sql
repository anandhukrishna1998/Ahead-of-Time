CREATE DATABASE IF NOT EXISTS sentinel;
CREATE DATABASE IF NOT EXISTS sentinel_eval;

CREATE TABLE IF NOT EXISTS sentinel.agent_events (
    dataset_id String, event_id String, scenario_id String,
    event_ts DateTime64(3, 'UTC'), ingested_at DateTime64(3, 'UTC'),
    agent_id String, session_id String, workload_id LowCardinality(String),
    event_type LowCardinality(String), resource_id Nullable(String), peer_agent_id Nullable(String),
    tool_category LowCardinality(Nullable(String)), outcome LowCardinality(String),
    policy_status LowCardinality(String), audit_verified Nullable(Bool),
    source LowCardinality(String), is_synthetic Bool, arrival_basis LowCardinality(String)
) ENGINE = ReplacingMergeTree
PARTITION BY toDate(event_ts)
ORDER BY (dataset_id, scenario_id, event_ts, agent_id, event_id);

CREATE TABLE IF NOT EXISTS sentinel.agent_inventory (
    dataset_id String, scenario_id String, session_id String, agent_id String,
    workload_id LowCardinality(String), role LowCardinality(String),
    active_from DateTime64(3, 'UTC'), active_until Nullable(DateTime64(3, 'UTC')), expects_heartbeat Bool
) ENGINE = ReplacingMergeTree ORDER BY (dataset_id, scenario_id, session_id);

CREATE TABLE IF NOT EXISTS sentinel.permissions (
    dataset_id String, scenario_id String, role String, resource_id String, action String
) ENGINE = ReplacingMergeTree ORDER BY (dataset_id, scenario_id, role, resource_id, action);

CREATE TABLE IF NOT EXISTS sentinel.workload_metadata (
    dataset_id String, workload_id String, source String, reference_revision String
) ENGINE = ReplacingMergeTree ORDER BY (dataset_id, workload_id);

CREATE TABLE IF NOT EXISTS sentinel_eval.scenario_splits (
    dataset_id String, scenario_id String, split LowCardinality(String), source LowCardinality(String)
) ENGINE = ReplacingMergeTree ORDER BY (dataset_id, scenario_id);

CREATE TABLE IF NOT EXISTS sentinel_eval.eval_truth (
    dataset_id String, scenario_id String, incident_id String, kind String, workload_id String,
    starts_at DateTime64(3, 'UTC'), ends_at DateTime64(3, 'UTC')
) ENGINE = ReplacingMergeTree ORDER BY (dataset_id, scenario_id, incident_id);

CREATE TABLE IF NOT EXISTS sentinel.dataset_releases (
    dataset_id String, event_rows UInt64, verified_at DateTime64(3, 'UTC') DEFAULT now64(3)
) ENGINE = ReplacingMergeTree(verified_at) ORDER BY dataset_id;
