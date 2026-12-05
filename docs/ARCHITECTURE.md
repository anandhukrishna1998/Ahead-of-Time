# Architecture — Sentinel (Ahead-of-Time)

## Purpose

Build reproducible agent-session telemetry, store it in ClickHouse, and produce Timestral quantile forecasts of security-relevant demand signals for replay and evaluation.

## Data flow

```text
AgentLogs sample (pinned) ──┐
TAMAS workload names ───────┼─► prepare → sentinel-dataset.zip
Synthetic digital twin ─────┘         │
                                      ▼
                            ClickHouse Cloud
                         sentinel.* + sentinel_eval.*
                                      │
                         features_1m.sql (cutoff-safe)
                                      │
                                      ▼
                         Private Timestral-28M (EC2)
                                      │
                                      ▼
                         sentinel.forecasts
                         sentinel.timestral_runs
```

The continuous live console runs a coordinator, analysts and verifiers on the existing Timestral EC2 host. Each wall-clock event enters a local SQLite journal. The live service aggregates completed minutes, calls the private model and independently derives an evidence-based review recommendation. The browser reads the service through Session Manager. An approved review can change the coordinator's work order. The journal replicates events and decisions to `sentinel.live_records` and verified quantiles to `sentinel.forecasts`. Mistral Large 4 and Langfuse remain a separate connection/trace verification path in the `services` Fargate job.

## Persistence

| Namespace | Contents |
|-----------|----------|
| `sentinel` | `agent_events`, inventory, permissions, workload metadata, `forecasts`, `timestral_runs`, `dataset_releases` |
| `sentinel_eval` | `scenario_splits`, `eval_truth` (evaluator only) |

## Forecast contract

Defined in `sentinel/timestral_contract.py`:

- Model: Timestral-28M (pinned checkpoint + runtime hashes)
- Targets / horizons: `flagged_sessions` 30m; `policy_alert_rate` 15m; `audit_coverage` 15m
- Context: 60–180 completed minutes
- Quantiles: q10, q50, q90

## AWS shape

- `infra/ingestion.yml` — Fargate jobs (dataset / services / forecast), private S3 bundle bucket
- `infra/timestral.yml` — dedicated EC2 Timestral service + SG allowing task SG
- Region used in docs/scripts examples: **eu-west-3**
- Account / VPC / subnet IDs are deploy-time parameters, not hardcoded
