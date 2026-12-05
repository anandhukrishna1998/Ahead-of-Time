---
name: run-forecast-job
description: Run the AWS Fargate Timestral forecast job against a published dataset/scenario cutoff.
---

# Run forecast job

## When

Need a verified Timestral forecast written to `sentinel.forecasts` via the private EC2 service.

## Prerequisites

- Ingestion + Timestral stacks deployed (`infra/ingestion.yml`, `infra/timestral.yml`)
- `configure_forecast_db` completed; forecast secret ARN available
- Cutoff is timezone-aware whole minute UTC

## Steps

```sh
python -m unittest tests.test_forecast
python infra/run_dataset.py --job forecast \
  --dataset DATASET_ID --scenario SCENARIO_ID \
  --cutoff 2026-10-13T11:15:00+00:00 --lookback 120 \
  --region eu-west-3 --profile PROFILE
```

## Failure cases

- Endpoint not private HTTPS / CA mismatch → redeploy Timestral descriptor.
- No active workload history → choose a later cutoff or confirm features exist.
- Cached forecast ID with inconsistent rows → investigate `timestral_runs` vs `forecasts`; do not invent replacements.

## Verify

```sql
SELECT series_id, target, target_ts, q10, q50, q90
FROM sentinel.forecasts
WHERE forecast_id = 'YOUR_FORECAST_ID'
ORDER BY series_id, target, horizon_step;
```
