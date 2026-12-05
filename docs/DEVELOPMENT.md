# Development — Sentinel

## Prerequisites

- Python 3.12 or 3.13
- ClickHouse Cloud SQL user (HTTPS). Prefer port **443** if 8443 times out on your network.
- Optional: AWS CLI profile for Fargate/EC2 jobs

## Local setup

```sh
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

Copy ClickHouse **Connect → Python** settings into `clickhouse.local.json` (gitignored):

```json
{
  "host": "YOUR-SERVICE.REGION.aws.clickhouse.cloud",
  "port": 443,
  "username": "default",
  "password": "YOUR_PASSWORD"
}
```

## Core loop

```sh
python -m unittest tests.test_data tests.test_forecast
python -m sentinel prepare
python -m sentinel check --config clickhouse.local.json
python -m sentinel load --config clickhouse.local.json
python -m sentinel features --dataset DATASET_ID --scenario SCENARIO_ID \
  --cutoff 2026-10-12T11:30:00+00:00 --minutes 120
```

Discover scenario IDs after load:

```sql
SELECT dataset_id, scenario_id, min(event_ts), max(event_ts)
FROM sentinel.agent_events FINAL
WHERE source = 'digital_twin'
GROUP BY dataset_id, scenario_id;
```

## Services / forecast on AWS

See README sections “Mistral and Langfuse on AWS” and “Timestral forecasts on EC2”.

```sh
python -m pip install -r requirements-services.txt
python -m infra.configure_services --region eu-west-3 --profile PROFILE
python infra/run_dataset.py --job services --region eu-west-3 --profile PROFILE
python infra/run_dataset.py --job forecast --dataset ID --scenario ID \
  --cutoff 2026-10-13T11:15:00+00:00 --lookback 120 --region eu-west-3 --profile PROFILE
```

## Secrets

| File / store | Purpose |
|--------------|---------|
| `clickhouse.local.json` | Local SQL user |
| `key.env` / Secrets Manager | Mistral + Langfuse (services job) |
| Forecast secret ARN | Forecast writer login + endpoint descriptor |

Never commit these files.

## Debugging

- `check` hangs: usually wrong port or network path to Cloud (try 443).
- Forecast rejects endpoint: must be private HTTPS IP + CA from deployment.
- Feature query empty: cutoff not whole-minute UTC, or wrong dataset/scenario.
