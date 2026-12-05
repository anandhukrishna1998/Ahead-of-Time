CREATE TABLE IF NOT EXISTS sentinel.forecasts (
    forecast_id String, created_at DateTime64(3, 'UTC') DEFAULT now64(3),
    model_id LowCardinality(String), source_table LowCardinality(String),
    series_id LowCardinality(String), target LowCardinality(String),
    origin_ts DateTime('UTC'), horizon_step UInt16, target_ts DateTime('UTC'),
    q10 Float64, q50 Float64, q90 Float64, q95 Nullable(Float64),
    is_backtest UInt8, trace_id String DEFAULT ''
) ENGINE = MergeTree ORDER BY (source_table, series_id, target, origin_ts, horizon_step);

CREATE TABLE IF NOT EXISTS sentinel.timestral_runs (
    forecast_id String, dataset_id String, scenario_id String, cutoff DateTime('UTC'),
    model_id String, checkpoint String, model_runtime String, lookback_minutes UInt16,
    observed_minutes Map(String, UInt16), forecast_rows UInt32, inference_ms Float64,
    verified_at DateTime64(3, 'UTC') DEFAULT now64(3)
) ENGINE = ReplacingMergeTree(verified_at) ORDER BY forecast_id;
