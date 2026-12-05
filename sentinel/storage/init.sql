-- Sentinel ClickHouse schema (hackathon MVP)
CREATE DATABASE IF NOT EXISTS sentinel;

CREATE TABLE IF NOT EXISTS sentinel.agent_events
(
    event_id String,
    scenario_id String,
    event_ts DateTime64(3, 'UTC'),
    ingested_at DateTime64(3, 'UTC'),
    agent_id String,
    session_id String,
    workload_id String,
    event_type LowCardinality(String),
    resource_id String,
    peer_agent_id String,
    tool_category LowCardinality(String),
    outcome LowCardinality(String),
    policy_status LowCardinality(String),
    audit_verified UInt8,
    source LowCardinality(String),
    is_synthetic UInt8
)
ENGINE = MergeTree
PARTITION BY toDate(event_ts)
ORDER BY (scenario_id, event_ts, agent_id, event_id);

CREATE TABLE IF NOT EXISTS sentinel.agent_inventory
(
    scenario_id String,
    agent_id String,
    session_id String,
    workload_id String,
    role LowCardinality(String),
    expected_active UInt8,
    last_heartbeat DateTime64(3, 'UTC'),
    authorized_resources Array(String),
    criticality UInt8
)
ENGINE = ReplacingMergeTree
ORDER BY (scenario_id, agent_id, session_id);

CREATE TABLE IF NOT EXISTS sentinel.features_1m
(
    scenario_id String,
    bucket DateTime64(3, 'UTC'),
    workload_id String,
    observed_agents UInt32,
    events UInt32,
    tool_calls UInt32,
    denied_calls UInt32,
    flagged_sessions UInt32,
    errors UInt32,
    expected_sessions UInt32,
    verified_heartbeats UInt32,
    audit_coverage Float64,
    alert_rate Float64,
    computed_at DateTime64(3, 'UTC')
)
ENGINE = ReplacingMergeTree(computed_at)
ORDER BY (scenario_id, workload_id, bucket);

CREATE TABLE IF NOT EXISTS sentinel.graph_features
(
    scenario_id String,
    bucket DateTime64(3, 'UTC'),
    workload_id String,
    flagged_component_size UInt32,
    flagged_edge_count UInt32,
    growth_rate Float64,
    computed_at DateTime64(3, 'UTC')
)
ENGINE = ReplacingMergeTree(computed_at)
ORDER BY (scenario_id, workload_id, bucket);

CREATE TABLE IF NOT EXISTS sentinel.forecasts
(
    forecast_id String,
    scenario_id String,
    origin DateTime64(3, 'UTC'),
    workload_id String,
    target LowCardinality(String),
    horizon_minutes UInt16,
    step UInt16,
    quantile Float32,
    prediction Float64,
    model_id String,
    latency_ms Float64,
    created_at DateTime64(3, 'UTC')
)
ENGINE = MergeTree
ORDER BY (scenario_id, origin, workload_id, target, step, quantile);

CREATE TABLE IF NOT EXISTS sentinel.proposals
(
    proposal_id String,
    scenario_id String,
    cutoff DateTime64(3, 'UTC'),
    workload_id String,
    forecast_id String,
    risk_level LowCardinality(String),
    proposed_action LowCardinality(String),
    alternative_actions Array(String),
    affected_scope Array(String),
    evidence_ids Array(String),
    rationale String,
    uncertainty String,
    requires_approval UInt8,
    simulated_cost Float64,
    security_impact Float64,
    disruption_cost Float64,
    review_cost Float64,
    trace_id String,
    created_at DateTime64(3, 'UTC')
)
ENGINE = MergeTree
ORDER BY (scenario_id, cutoff, proposal_id);

CREATE TABLE IF NOT EXISTS sentinel.approvals
(
    approval_id String,
    proposal_id String,
    scenario_id String,
    decision LowCardinality(String),
    reason String,
    decided_at DateTime64(3, 'UTC'),
    actor String
)
ENGINE = MergeTree
ORDER BY (scenario_id, proposal_id, decided_at);

CREATE TABLE IF NOT EXISTS sentinel.results
(
    result_id String,
    scenario_id String,
    proposal_id String,
    action LowCardinality(String),
    applied UInt8,
    twin_state_hash String,
    security_impact Float64,
    tasks_completed Float64,
    reviews_used UInt32,
    trace_id String,
    recorded_at DateTime64(3, 'UTC')
)
ENGINE = MergeTree
ORDER BY (scenario_id, recorded_at, result_id);

-- Labels / latent state: evaluator access only — never exposed to investigator tools
CREATE TABLE IF NOT EXISTS sentinel.eval_truth
(
    scenario_id String,
    incident_id String,
    onset_ts DateTime64(3, 'UTC'),
    end_ts DateTime64(3, 'UTC'),
    label LowCardinality(String),
    severity UInt8,
    notes String
)
ENGINE = MergeTree
ORDER BY (scenario_id, onset_ts, incident_id);
