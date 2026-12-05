---
name: verify-integrations
description: Verify ClickHouse reader, Mistral Large 4, and Langfuse from the AWS services job.
---

# Verify integrations

## When

Rotating Mistral/Langfuse keys or confirming the services worker still passes.

## Steps

```sh
python -m pip install -r requirements.txt -r requirements-services.txt
python -m infra.configure_services --region eu-west-3 --profile PROFILE
# Redeploy stack with IntegrationSecretArn if needed, then:
python infra/run_dataset.py --job services --region eu-west-3 --profile PROFILE
```

Local unit path (no AWS): there is no full local substitute for the Fargate secrets path. Use `python -m unittest` for dataset/forecast units only.

## Failure cases

- Langfuse auth or trace not indexed → check keys/base URL and wait/retry as in `integrations.py`.
- Model schema mismatch → keep `mistral-large-4-0` + structured `ModelStatus` contract.
- ClickHouse reader can INSERT or read eval tables → fix grants; reader must be read-only on operational telemetry.
