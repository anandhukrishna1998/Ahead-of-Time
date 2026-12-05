# Sentinel (Ahead-of-Time)

Sentinel helps teams decide what to review and when to prepare for a surge in coding-agent activity. It replays public AgentLogs data and synthetic agent telemetry, stores observations in ClickHouse, and uses Timestral-28M to forecast session demand and review workload from data available at the cutoff.

- **Agent risk.** Rank agents by the estimated chance of a policy-denied tool call in the next 10 replay minutes. The estimate uses verified activity, peer signals and, on AWS, a workload-level Timestral forecast. The risk evaluation uses simulated agents. [Risk method and results](docs/AGENT_RISK.md)
- **Session demand.** See which model families may surge in the next 24 hours. A surge is demand above the family's training-period 95th percentile. Expanded charts cover 48 hours and show the median and the q10–q90 forecast band. The backtest compares Timestral with simple baselines on held-out AgentLogs data.
- **Human review.** Inspect demo worker activity and upcoming review workload. In the full local Surge console, Mistral Large 4 agents use LangChain tools to explain forecasts and compare responses. A validator checks each proposal, the operator decides whether to approve it for the replay, and Langfuse records the answer, tool calls and scores.

## Run the local demo

Use Python 3.12 or 3.13 and `uv`. From the repository root, build the replay bundle and start the console.

```sh
uv sync --locked
uv run python -m sentinel prepare
uv run python -m sentinel.live --port 8001
```

This mode stores results in SQLite and carries the latest observation forward for worker forecasts. [Open the local console](http://127.0.0.1:8001/)

## Set up the full local stack

The full Surge console uses ClickHouse Cloud, local Timestral weights, a Mistral API key, and a Langfuse project.

### Set up ClickHouse and load the data

Create a `clickhouse.local.json` file in the repo root with your ClickHouse HTTPS connection details. Use a demo service and a setup user that can create databases and tables and load data.

```json
{
  "host": "YOUR_CLICKHOUSE_HOST",
  "port": 8443,
  "username": "YOUR_CLICKHOUSE_USER",
  "password": "YOUR_CLICKHOUSE_PASSWORD"
}
```

```sh
uv run python -m sentinel check --config clickhouse.local.json
uv run python -m sentinel load --config clickhouse.local.json
```

If `agentlogs.sessions` and `agentlogs.forecast_input` are already populated, skip the history import. The history loader replaces the raw AgentLogs tables in the configured service.

```sh
bash sentinel/history/download.sh
uv run --with duckdb==2.0.1 python -m sentinel.history.prepare
uv run python -m sentinel.history.load --config clickhouse.local.json
```

### Add credentials and Timestral weights

Create `.env` in the repo root. Use the same ClickHouse service and supply your own keys. Keep `.env`, `clickhouse.local.json` and model weights out of Git.

```dotenv
CLICKHOUSE_HOST=YOUR_CLICKHOUSE_HOST
CLICKHOUSE_PORT=8443
CLICKHOUSE_USER=YOUR_CLICKHOUSE_USER
CLICKHOUSE_PASSWORD=YOUR_CLICKHOUSE_PASSWORD
MISTRAL_API_KEY=YOUR_MISTRAL_API_KEY
LANGFUSE_BASE_URL=https://YOUR_LANGFUSE_HOST
LANGFUSE_PUBLIC_KEY=YOUR_LANGFUSE_PUBLIC_KEY
LANGFUSE_SECRET_KEY=YOUR_LANGFUSE_SECRET_KEY
```

Download the pinned checkpoint. Sentinel verifies the weights checksum when it loads the model.

```sh
uv sync --locked --extra timestral
uv run --locked --extra timestral python - <<'PY'
from pathlib import Path
from huggingface_hub import snapshot_download
from sentinel.timestral_contract import CHECKPOINT, MODEL

snapshot_download(
    repo_id=MODEL,
    revision=CHECKPOINT,
    local_dir=Path("data/models/timestral-28m") / CHECKPOINT,
    allow_patterns=["config.json", "model.safetensors", "LICENSE"],
)
PY
```

### Start Surge and check a trace

Stop the basic demo if it is still using port 8001, then start Surge.

```sh
uv run --locked --extra timestral python -m sentinel.live --port 8001 --surge
```

Open [Surge Forecast](http://127.0.0.1:8001/#surge). In **Ask the agents**, send `@forecaster What is the current GPT forecast peak?`. The `surge-chat` trace in Langfuse shows `forecast_answer_grounding`, `tool_call_outcome`, cost and latency. To test `human_approval`, ask for a recommendation and approve or reject the replay proposal if one is offered.

For an on-demand helpfulness score, run `uv run python -m sentinel.surge.judge --trace-id TRACE_ID`. This sends the selected question, answer and forecast evidence to Mistral.

## Deploy on AWS

The AWS stack uses CloudFormation, Fargate for batch jobs and a private EC2 Timestral service. Use an AWS profile, the AWS CLI and the Session Manager plugin. Prepare `build/sentinel-dataset.zip` and load both ClickHouse datasets as above before configuring the console. The examples use `eu-west-3`. [AWS resources and parameters](docs/CLOUD.md)

### Timestral forecasts on EC2

Create the ingestion stack, then use its `SecurityGroup` and `DatasetBucket` outputs for `TASK_SECURITY_GROUP` and `DATASET_BUCKET` in the model stack.

```sh
uv sync --locked --extra services
aws cloudformation deploy --stack-name sentinel-ingestion --template-file infra/ingestion.yml \
  --capabilities CAPABILITY_IAM --parameter-overrides VpcId=VPC_ID PublicSubnet=SUBNET_ID \
  --profile PROFILE --region eu-west-3
aws cloudformation deploy --stack-name sentinel-timestral --template-file infra/timestral.yml \
  --capabilities CAPABILITY_IAM --parameter-overrides VpcId=VPC_ID SubnetId=SUBNET_ID \
  ClientSecurityGroup=TASK_SECURITY_GROUP ArtifactBucket=DATASET_BUCKET \
  --profile PROFILE --region eu-west-3
uv run --locked --extra services python -m infra.deploy_timestral --profile PROFILE --region eu-west-3
```

### Mistral and Langfuse on AWS

Configure ClickHouse access and Langfuse risk tracing for the EC2 console. The local `--surge` workflow above is the entry point for Mistral agent chat and replay approvals.

```sh
uv run --locked --extra services python -m infra.configure_live --profile PROFILE --region eu-west-3
uv run --locked --extra services python -m infra.configure_risk_observability --env-file .env --profile PROFILE --region eu-west-3
uv run --locked --extra services python -m infra.deploy_live --profile PROFILE --region eu-west-3
uv run --locked --extra services python -m infra.open_live --profile PROFILE --region eu-west-3
```

Open the [private console over Session Manager](http://127.0.0.1:8000/). For the optional Fargate jobs, use `infra.configure_services --env-file .env` and `infra.configure_forecast_db` to provision their secrets. Update the ingestion stack with the returned `IntegrationSecretArn` and `ForecastSecretArn` values. [Batch commands](docs/DEVELOPMENT.md#services--forecast-on-aws)

## Development and data

Run `uv run python -m unittest discover`. See [development commands](docs/DEVELOPMENT.md) and [repository instructions](AGENTS.md).

Sentinel uses a filtered, pseudonymized sample and published session history from RISEN Lab's AgentLogs under CC BY 4.0. Workload names come from Microsoft TAMAS under CDLA-Permissive 2.0. [AgentLogs license](https://creativecommons.org/licenses/by/4.0/) · [TAMAS license](https://github.com/microsoft/TAMAS/blob/545c112af9aab93b7ef2b0b60831d93c365c3/LICENSE.CDLA-2.0)
