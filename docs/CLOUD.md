# Cloud environments — Sentinel

Derived only from files under `infra/`. No account IDs are hardcoded in the templates.

## Dev (local sandbox)

- Run Python locally with `.venv` and `clickhouse.local.json`.
- Do not mount host AWS credential files or SSH keys into future containers.
- Unit tests: `python -m unittest tests.test_data tests.test_forecast`.

## Staging / non-prod (AWS)

Named in README and scripts as region **`eu-west-3`**.

| Resource | Source |
|----------|--------|
| CloudFormation stack (ingestion) | `infra/ingestion.yml` — parameters `VpcId`, `PublicSubnet`, optional `IntegrationSecretArn`, `ForecastSecretArn` |
| CloudFormation stack (Timestral) | `infra/timestral.yml` — `VpcId`, `SubnetId`, `ClientSecurityGroup`, `ArtifactBucket` |
| Dataset bucket | Created by ingestion stack (`Datasets` S3 bucket, private, encrypted) |
| Fargate jobs | `dataset` / `services` / `forecast` via `infra/worker.py` + `infra/run_dataset.py` |
| Secrets | Secrets Manager ARNs printed by `configure_services` / `configure_forecast_db` |

Placeholders (fill from your AWS account / stacks — not in repo):

- `<account_id>`
- `<vpc_id>`
- `<subnet_id>`
- `<task_security_group_id>`
- `<dataset_bucket_name>`
- `<integration_secret_arn>`
- `<forecast_secret_arn>`

## Prod

Same templates; no separate prod stack name is defined in-repo. Treat a distinct AWS account or stack name as prod when the team designates one. Do not provision production from this document.
