# AGENTS.md — Ahead-of-Time / Sentinel

Engineering contract for humans and coding agents. Keep this file short; put procedure detail in `.agents/skills/` and path rules in `.cursor/rules/`.

## Project overview

Sentinel builds **cutoff-safe defensive telemetry** for agent sessions, loads it into **ClickHouse Cloud**, and forecasts security-review demand with **Timestral-28M** (private EC2). Mistral Large 4 + Langfuse are verified from AWS workers. Domain: multi-agent security monitoring — forecast first, prescribe later; no unsupervised live remediation.

Third-party data terms stay separate: AgentLogs (CC BY 4.0), TAMAS (CDLA). Attribute them; do not relicense upstream data.

## Architecture & boundaries

| Layer | Location | May import |
|-------|----------|------------|
| Dataset build | `sentinel/agentlogs.py`, `replay.py`, `bundle.py`, `model.py` | stdlib + pyarrow |
| ClickHouse I/O | `sentinel/storage.py`, `sentinel/sql/` | clickhouse-connect |
| Forecast | `sentinel/forecast.py`, `timestral_contract.py` | storage, boto3 (worker only) |
| Model service | `sentinel/timestral_server.py` | timestral, FastAPI (EC2 only) |
| Integrations check | `sentinel/integrations.py` | LangChain Mistral, Langfuse |
| AWS jobs | `infra/*.py`, `infra/*.yml` | boto3; no app logic duplication |

**Rules**
- Operational telemetry lives in `sentinel.*`. Labels/splits live in `sentinel_eval.*`. Investigation paths must not write eval tables or invent Timestral numbers.
- Forecast origins are timezone-aware whole minutes. Feature SQL must enforce `event_ts < cutoff` and `ingested_at <= cutoff`.
- Secrets stay in `*.local.json`, `*.env`, AWS Secrets Manager — never commit them.
- Do not call the private Timestral host from a public network; the contract requires a private HTTPS endpoint + CA.

## Directory map

```
sentinel/           Python package (prepare / load / features / forecast / integrations)
sentinel/sql/       ClickHouse DDL + features_1m.sql + forecasts.sql
infra/              CloudFormation + Fargate/EC2 deploy helpers
tests/              unittest suite (data + forecast unit checks)
docs/               Architecture, development, cloud, delivery, release
.agents/skills/     Repeatable project procedures
.cursor/rules/      Path-scoped Cursor rules
```

## Verified commands

From repo root, Python 3.12+, with deps installed:

```sh
python -m pip install -r requirements.txt
python -m unittest tests.test_data tests.test_forecast
python -m sentinel prepare
python -m sentinel check --config clickhouse.local.json
python -m sentinel load --config clickhouse.local.json
python -m sentinel features --dataset DATASET_ID --scenario SCENARIO_ID --cutoff 2026-10-12T11:30:00+00:00 --minutes 120
```

AWS (needs profile + stack params; region documented as `eu-west-3` in README):

```sh
python -m pip install -r requirements.txt -r requirements-services.txt
python infra/run_dataset.py --job dataset|services|forecast --region eu-west-3 --profile PROFILE
```

No repo-local lint/typecheck/CI workflow exists today. Do not invent `ruff`/`pytest` commands until they are added to manifests.

**Coding-agent sandbox:** Prefer running installs/tests inside `.venv`. Do not mount host SSH keys or cloud credential files into any future container. There is no project compose/devcontainer yet — treat host AWS profiles and `clickhouse.local.json` as sensitive.

## Engineering & security invariants

1. Pin AgentLogs/TAMAS revisions and checksums when fetching samples (`sentinel/agentlogs.py`).
2. Timestral model/checkpoint/runtime/quantile levels must match `sentinel/timestral_contract.py`.
3. Forecast writes go through the published `sentinel.forecasts` schema; verify row counts after insert.
4. Langfuse traces for real agent runs; connection test lives in `integrations.py`.
5. Human approval before any containment that would touch real systems (none on `main` yet).

## Change discipline / definition of done

- Touch only files needed for the task.
- Run `python -m unittest tests.test_data tests.test_forecast` when changing dataset, features, or forecast logic.
- Never commit `.env`, `*.local.json`, keys, or model weights.
- Update README only when operator commands or architecture change.

## Delivery & release

- Tracker / PR workflow: see [docs/DELIVERY.md](docs/DELIVERY.md).
- Versioning: see [docs/RELEASE.md](docs/RELEASE.md).

## License

No `LICENSE` file is published yet. Do not invent a license. Confirm with the copyright holder before adding one (see licensing discussion in bootstrap report).
