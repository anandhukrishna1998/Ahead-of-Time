# Ahead-of-Time

Sentinel runs a live operator console and a reproducible telemetry replay. The live coordinator assigns batches of public and synthetic records to analyst and verifier agents. Their work produces new timestamped events, forecasts of review demand and recommendations for a human reviewer.

For AI coding agents and the engineering contract, see [AGENTS.md](AGENTS.md). Local setup detail: [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md).

## Watch the live agents

Anyone can open the [public Sentinel dashboard](https://8vtagnh4o2.execute-api.eu-west-3.amazonaws.com/). Predictions, the 3D agent map, charts, activity and review guidance use the running Sentinel service in Paris. Visitor questions use the published figures and stay in the browser. Shared approvals and operator conversations are private.

Operators can open the private console through AWS Session Manager, then visit [the local dashboard](http://127.0.0.1:8000/).

```sh
python -m infra.open_live --profile PROFILE
```

The launcher needs the AWS CLI and the Session Manager plugin on PATH. It also accepts `--plugin-dir` and `--port`. The console polls every second. Closing the port forward disconnects the browser. Work continues on EC2 until the `sentinel-live` systemd service is stopped.

**Predictions** opens with two forecasts. Each panel shows the source cutoff in UTC. The security and demand replays have independent clocks.

| Operator question | Data and forecast |
| --- | --- |
| Which agent is at elevated risk of attempting an unauthorized action in the next 10 minutes? | The security panel estimates each agent's chance of at least one audit-verified, policy-denied tool call in the next ten replay minutes. It combines the agent's recent tool activity and denials, evidence from peers, and a Timestral forecast for the agent's workload. |
| Which model family could experience a surge over the next 24 hours? | Timestral-28M reads 504 closed hourly session counts per series. The dashboard compares its median and upper forecast with the 95th percentile of training-period demand for each series. The underlying data is historical AgentLogs session activity. |

The security model learns on the October 12 development replay. October 13 supplies a separate group of agents for evaluation. At each cutoff it uses only events that have already happened and arrived. It withholds an agent score if any of the preceding ten heartbeat minutes are missing. Each response from `/api/agent-risk` includes the full-precision Timestral inputs to the scorer, the agent's evidence and the held-out comparison with telemetry alone and the original recent-denial rule. A policy denial can result from a mistake or an intentional attempt. See the [security forecast data and evaluation](docs/AGENT_RISK.md).

Watch **Agent coordination** for workers starting and handing verified results back to the coordinator. The analysts count actual source records. Verifiers independently check the counts and route batches containing denials or errors to human review. The workers cycle through the prepared bundle, so later passes revisit the same source records. Their assignments, tool calls, heartbeats and decisions carry current execution times.

**Forecast** updates after each completed UTC minute. The EC2 deployment sends numeric observations to the private Timestral service and keeps missing history unknown. Cold starts initially have sparse context. In addition to flagged sessions, policy-alert rate and audit coverage, the live console forecasts review items and worker tool calls for the next 15 minutes. A local SQLite journal buffers delivery to ClickHouse. The `sentinel.live_records` table retains activity, observations and decisions for seven days. Verified model predictions are written to `sentinel.forecasts` with `source_table='live_records'`.

**Prescription & review** shows the rule that fired and measurements behind it. Approving a review gives the workload priority for its next read-only batch. Rejecting records the decision. Each proposal expires at the next minute. These are deterministic worker agents and review rules.

To run a separate offline console, first prepare `build/sentinel-dataset.zip` using the importer below. Then run the following command and open the port you chose. This mode journals locally and labels its last-observation forecast as a persistence baseline.

```sh
python -m sentinel.live --port 8001
```

To provision and update the live service on an existing Sentinel model stack, run the following with a prepared bundle and local bootstrap database configuration. The live SQL login writes to the live journal and forecast tables and reads the AgentLogs columns needed for hourly counts. The release installer pulls its credential from Secrets Manager and verifies ClickHouse delivery, the agent ranking and all four 24-hour series before accepting the release.

```sh
python -m infra.configure_live --profile PROFILE --region eu-west-3
python -m infra.configure_risk_observability --profile PROFILE --region eu-west-3
python -m infra.deploy_live --profile PROFILE --region eu-west-3
```

## Sentinel Surge: forecast agent-demand surges and ask the agents

The EC2 dashboard reads aggregated public session counts from ClickHouse and computes Surge forecasts on the host's pinned Timestral installation. This read-only replay publishes its revisions and threshold alerts in memory. The hosted replay starts a fresh pass when it reaches the end of the source data. The dashboard identifies the pass and historical timestamp.

The public HTTPS endpoint uses API Gateway and a VPC Lambda to reach a visitor listener on EC2 port 8766. The operator listener stays on loopback at port 8765. To publish or update the public endpoint after deploying the live service, run `python -m infra.deploy_public --profile PROFILE --region eu-west-3`. The command prints the shareable URL.

For the full Surge discussion and approval workflow, configure ClickHouse, Mistral and Langfuse in `.env`. The local replay uses the pinned Timestral weights and the `agentlogs.sessions` and `agentlogs.forecast_input` tables in ClickHouse. Run `uv run python -m sentinel prepare` if you also want the synthetic risk panel and live demo workers.

```sh
uv sync --extra timestral
uv run python -m sentinel.live --port 8001 --surge
```

Open the [local Surge Forecast page](http://127.0.0.1:8001/#surge).

| In the dashboard | What you see |
| --- | --- |
| **Surge Forecast** (sidebar) | Hourly session counts for all families, Claude Sonnet, Claude Opus and GPT. The summary and alerts use the next 24 hours. Expand a chart to explore up to seven days of observations and 48 hours of forecasts, with a median, a q10–q90 band and the surge threshold. |
| **Ask the agents** (top bar, every page) | Chat with the orchestrator, or write `@forecaster` / `@analyst` to ask one agent directly. Hand-offs between agents and their answers appear as they happen. When a q90 forecast crosses the threshold, the agents investigate on their own and post an alert. |
| **Prescriptions** (Surge Forecast) | The action the agents propose for the peak (for example raise quota headroom or reroute overflow), with q50 and q90. A validator checks the numbers against the live forecast; nothing applies until you click **Approve**. |
| **Agent Map** (sidebar) | The six Surge agents and their messages: orchestrator, forecaster and impact analyst (Mistral Large 4), plus the stream replayer, validator and approval gate. |

How it works: the real AgentLogs sessions of September 2026 replay into `agentlogs.live_sessions` (one simulated hour
every 10 s); the materialized view `agentlogs.live_hourly_mv` keeps hourly counts; each closed hour Timestral-28M
writes a 48 h forecast to `agentlogs.live_forecasts`. A surge is an hour above the 95th percentile of the training
history. On real data Timestral catches 95% of surge hours 1–6 h ahead with about 30% typical error, against 34% for
the best naive rule (`python -m sentinel.experiments.covariate_backtest targets`). The replay pauses while the agents
deliberate. Each conversation has one Langfuse trace with Mistral generation and tool observations. ClickHouse stores proposals and decisions in `sentinel.agent_outputs`.

### Verify Langfuse scores locally

In **Ask the agents**, send `@forecaster What is the current GPT forecast peak?` and find the new `surge-chat` trace in your configured Langfuse project. When the replay detects a q90 threshold crossing, check the `surge-alert` trace. If a demo prescription is awaiting approval, choose **Reject** to verify that `human_approval` records `rejected` on its originating trace.

| Trace | Scores |
| --- | --- |
| `surge-chat` and `surge-alert` | `run_cost_usd`, `latency_s`, `surge_alert_fired` (`false` for chat and `true` for automatic alerts) |
| Surge final answer | `forecast_answer_grounding` checks the quoted model family, peak hour, q50, q90, threshold and surge classification against outlook results from the same turn |
| Surge tool observation | `tool_call_outcome` records `success`, `invalid_input`, `execution_error` or `rejected` on the individual tool observation |
| Surge prescription validation | `validation_passed`, `evidence_grounded` on the chat or alert that submitted the prescription |
| `sentinel-run` (batch orchestrator) | `validation_passed`, `evidence_grounded`, `run_cost_usd`, `latency_s` |
| Surge or batch operator decision | `human_approval` (`approved` or `rejected`) on the originating trace |

`forecast_answer_grounding` reports `grounded` when the quoted peaks match the tool evidence and `ungrounded` when a quoted peak differs or lacks evidence. Forecast prose without a checkable peak line is `unverified`. Answers outside the current outlook check are `not_applicable`.

For a manual qualitative check, run the judge on one completed Surge trace. The command sends the selected request, reply and forecast evidence to the configured Mistral model and writes `surge_answer_helpfulness` to the original trace.

```sh
uv run python -m sentinel.surge.judge --trace-id TRACE_ID
```

To test the batch trace, run the orchestrator against the published replay. It prints the Langfuse trace URL. If the run reports `awaiting_approval`, substitute its run ID in the second command.

```sh
uv run python -m sentinel.orchestrator run --cutoff 2026-10-13T11:15:00+00:00
uv run python -m sentinel.orchestrator approve --run-id RUN_ID --decision reject --reason "Local score check"
```

The forecast-only scores `forecast_latency_ms` and `surge_possible_any_series` are defined in the tracing helper and still need to be connected to the forecast path.

## Run the importer

Use Python 3.12 or 3.13 from the repository root.

```sh
uv sync
uv run python -m sentinel prepare
```

In the service's **Connect → Python** panel, copy the HTTPS connection details into a local file named `clickhouse.local.json`. Git ignores this file. The importer uses the SQL user's credentials over verified TLS. [ClickHouse Python connection guide](https://clickhouse.com/docs/integrations/language-clients/python/index)

```json
{
  "host": "YOUR-SERVICE.REGION.aws.clickhouse.cloud",
  "port": 8443,
  "username": "YOUR_DATABASE_USER",
  "password": ""
}
```

```sh
python -m sentinel check
python -m sentinel load
```

The loader uses `CREATE DATABASE` for `sentinel` and `sentinel_eval`, plus `CREATE TABLE`, `SELECT` and `INSERT` on their dataset tables. An administrator can pre-create the schema using [schema.sql](sentinel/sql/schema.sql). Give future investigation users read access only to the required tables in `sentinel`. Evaluation labels and split assignments live in `sentinel_eval`. The ZIP includes evaluation data and belongs with the ingestion and evaluation operators.

## Dataset

| Input | Data retained |
| --- | --- |
| AgentLogs release 1.0-20261008 | Four public coding sessions. The importer projects categorical fields and UTC times, pseudonymizes session IDs and counts each streamed tool request once. |
| Microsoft TAMAS | Five documented workload domains supply reference metadata for the twin. |
| Synthetic replay | Two three-hour scenarios, 100 sessions each, with heartbeats, permitted work, policy alerts and a monitoring interruption. |

The public sample has 458 log entries. Of these, 416 have event timestamps. The importer retains those entries, 218 distinct timestamped tool requests and eight session boundaries. Logs without timestamps are counted in the manifest. The sample lacks collector arrival times, so its replay uses `ingested_at = event_ts` and records `arrival_basis = event_time_proxy`. Its policy status is unknown.

The replay uses the three development sessions for tool mix and activity rate. The most recent task is held out. The twin models idle session minutes, a benign activity spike, a synthetic 1.5% error chance for allowed calls, and delivery delays of zero to six seconds. Seeds, incident windows and evaluation labels are offline inputs. These choices support a demo and do not estimate production incident prevalence.

The bundle at `build/sentinel-dataset.zip` contains a manifest and one JSON Lines file per table. Source checksums and a content-derived dataset ID make releases reproducible. The loader verifies the bundle before writing, checks logical row counts using `FINAL`, and publishes a release marker after every table verifies. Identical retries keep the same logical rows.

AgentLogs data is adapted from RISEN Lab, Radboud University, under CC BY 4.0. Modifications include field projection, pseudonymization, tool categorization and timestamp filtering. The manifest also carries the attribution. [Pinned sample](https://github.com/risenlab/agentlogs/tree/39d14cb6239243c5c1324dfc08a06b5cf3def613/data/dataset-sample) · [License](https://creativecommons.org/licenses/by/4.0/)

TAMAS workload names come from Microsoft's benchmark directory. [Pinned benchmark](https://github.com/microsoft/TAMAS/tree/545c112af9aab93b7ef2b0b60831d93c81c365c3/data) · [Data license](https://github.com/microsoft/TAMAS/blob/545c112af9aab93b7ef2b0b60831d93c81c365c3/LICENSE.CDLA-2.0)

## Query a replay

Retrieve identifiers and the time range from the loaded telemetry.

```sql
SELECT dataset_id, scenario_id, min(event_ts), max(event_ts)
FROM sentinel.agent_events FINAL
WHERE source = 'digital_twin'
  AND dataset_id IN (SELECT dataset_id FROM sentinel.dataset_releases FINAL)
GROUP BY dataset_id, scenario_id
ORDER BY min(event_ts);
```

```sh
python -m sentinel features --dataset DATASET_ID --scenario SCENARIO_ID --cutoff 2026-10-12T11:30:00+00:00 --minutes 120
```

The query uses completed minutes and excludes records delivered after the cutoff. Coverage uses verified heartbeats from expected sessions. A collector outage leaves activity counts unknown. Each result includes a workload, expected and verified session counts, audit coverage, observed events, tool calls, flagged sessions, observed errors and the policy-alert rate per 100 observed calls.

## AWS execution

The [CloudFormation template](infra/ingestion.yml) provisions a one-off Fargate job and a private, encrypted S3 bucket. The [launcher](infra/run_dataset.py) archives the current Git commit into the bucket and waits for the task to finish. The task prepares the dataset, tests repeat imports and replay queries against an embedded ClickHouse engine, then writes `datasets/<source-commit>/sentinel-dataset.zip`. Its security group permits outbound HTTPS. The task role can read the source prefix and write the dataset prefix. The live importer uses the local connection file.

```sh
aws cloudformation deploy --stack-name sentinel-ingestion --template-file infra/ingestion.yml --capabilities CAPABILITY_IAM --parameter-overrides VpcId=YOUR_VPC PublicSubnet=YOUR_PUBLIC_SUBNET --region eu-west-3
python infra/run_dataset.py --region eu-west-3
```

Run the normalization test with `python -m unittest tests.test_data`. After preparing a bundle, `python -m tests.verify_bundle --config clickhouse.local.json` verifies row counts, repeat imports, missing coverage and late arrivals against the configured database. The test writes the dataset to the two Sentinel namespaces.

## Mistral and Langfuse on AWS

The services task verifies its database login with `SELECT 1`. LangChain sends a fixed connection-test prompt to Mistral Large 4, then checks the structured response. The worker reads back the trace and generation observation from Langfuse. Its output includes the connection results, model, token counts and trace link.

Place `MISTRAL_API_KEY`, `LANGFUSE_BASE_URL`, `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` in the local `key.env` file. To configure AWS, run the following from the repository root with an authenticated AWS profile.

```sh
uv sync --extra services
uv run python -m infra.configure_services --region eu-west-3 --profile YOUR_PROFILE
```

The setup command stores the API credentials in the encrypted `sentinel/integrations` secret and creates a dedicated ClickHouse reader. It checks the reader's access to operational telemetry and its restrictions on inserts and evaluation data. The bootstrap SQL password stays in the local connection file. Re-running setup updates the provider keys for subsequent tasks.

Pass the secret ARN printed by setup to the stack and launch the worker.

```sh
aws cloudformation deploy --stack-name sentinel-ingestion --template-file infra/ingestion.yml --capabilities CAPABILITY_IAM --parameter-overrides VpcId=YOUR_VPC PublicSubnet=YOUR_PUBLIC_SUBNET IntegrationSecretArn=YOUR_SECRET_ARN --region eu-west-3 --profile YOUR_PROFILE
python infra/run_dataset.py --job services --region eu-west-3 --profile YOUR_PROFILE
```

## Timestral forecasts on EC2

The private HTTPS service runs Mistral's Timestral-28M on a dedicated two-vCPU EC2 instance. It loads a checksum-verified local checkpoint at startup. The security group admits TLS from the Sentinel task security group. The Fargate forecast task retrieves the endpoint and its CA from the private dataset bucket. It sends numeric histories and receives q10, q50 and q90. The model runs on the instance CPU. [Official model](https://huggingface.co/mistralai/Timestral-28M/tree/49b26409ac87b5935539a5d8ffe7f397b720db47) · [Inference implementation](https://github.com/mistralai/timestral/tree/a534bdbd244d64f3d9d743f46c7bf6fc330ed4ff)

Use the VPC, subnet, security group and bucket of the existing ingestion stack. Install the service and configure its caller from the repository root.

```sh
aws cloudformation deploy --stack-name sentinel-timestral --template-file infra/timestral.yml --capabilities CAPABILITY_IAM --parameter-overrides VpcId=YOUR_VPC SubnetId=YOUR_PUBLIC_SUBNET ClientSecurityGroup=YOUR_TASK_SG ArtifactBucket=YOUR_DATASET_BUCKET --region eu-west-3 --profile YOUR_PROFILE
python -m infra.deploy_timestral --region eu-west-3 --profile YOUR_PROFILE
python -m infra.configure_forecast_db --region eu-west-3 --profile YOUR_PROFILE
aws cloudformation deploy --stack-name sentinel-ingestion --template-file infra/ingestion.yml --capabilities CAPABILITY_IAM --parameter-overrides ForecastSecretArn=YOUR_FORECAST_SECRET_ARN --region eu-west-3 --profile YOUR_PROFILE
```

The database setup command prints the forecast secret ARN. The forecast task uses its own SQL login to read telemetry and write predictions. The EC2 model service uses the checkpoint on disk and starts automatically on boot. Re-running the model installer updates the service from the current commit and refreshes the private endpoint descriptor.

```sh
python infra/run_dataset.py --job forecast --dataset DATASET_ID --scenario SCENARIO_ID --cutoff 2026-10-13T11:15:00+00:00 --lookback 120 --region eu-west-3 --profile YOUR_PROFILE
```

Each active workload gets a 30-minute forecast for flagged sessions and 15-minute forecasts for policy-alert rate and audit coverage. Context covers 60–180 completed minutes. A missing measurement remains missing, and a target with entirely unknown history is omitted. Each timestamp labels the **end** of the predicted minute. With an 11:15 UTC origin, step 1 covers 11:15–11:16 UTC. Audit coverage is a fraction, and alert rate is per 100 observed calls.

The task returns a forecast ID after verifying the stored rows. Repeat requests for the same published data, origin, model and feature settings reuse the result. `sentinel.timestral_runs` records the checkpoint, input scope, observation counts and inference latency. The existing `sentinel.forecasts` schema stores the native model quantiles.

```sql
SELECT series_id, target, target_ts, q10, q50, q90
FROM sentinel.forecasts
WHERE forecast_id = 'YOUR_FORECAST_ID'
ORDER BY series_id, target, horizon_step;
```

## Real-scale history for forecasting

`sentinel/history/` loads the full AgentLogs `agent_sessions` table (635,886 real Copilot coding-agent sessions,
May 2025 to September 2026) and 2 of the 505 `agent_session_logs` shards, then builds zero-filled hourly series
for Timestral. It shares `clickhouse.local.json` with the importer above and writes to its own **`agentlogs`** database, separate from `sentinel`.

```sh
sentinel/history/download.sh                 # ~470 MB into data/raw/ (git-ignored)
python -m sentinel.history.prepare           # clean parquet into data/clean/
python -m sentinel.history.load --local      # optional dry run on embedded ClickHouse (chDB)
python -m sentinel.history.load              # load into ClickHouse Cloud
```

| Table | Rows | Grain | Timestamp | Targets |
| --- | --- | --- | --- | --- |
| `agentlogs.sessions` | 635,886 | one session | `created_at` | `is_failed`, `is_timed_out`, `error_category` |
| `agentlogs.tool_calls` | 158,544 | one tool call | `event_ts` | `flag_network`, `flag_credential_path`, `flag_privilege`, `flag_force_push`, `flag_destructive` |
| `agentlogs.forecast_input` | 48,592 | series × hour, zero-filled | `ts` | **`incidents`** (failed + timed out), plus `split` and 17 covariate columns |

Three views in `sentinel` (`sessions_hourly`, `sessions_hourly_split`, `agentlogs_tool_calls`) hold no data and point at
`agentlogs` for code that still uses the old names. Forecasts and agent outputs stay in `sentinel`.

`series_id` is `all`, `claude-sonnet`, `claude-opus` or `gpt`. `split` is `train` until 2026-08-31 and `holdout` for September 2026. Prompts, user, repository
and command text are dropped; tool-call arguments are only used to compute the boolean `flag_*` columns.
The source's content-filter and model-latency fields are empty in this release, so they are not used.

### Calibrating the replay from real history

By default the digital twin takes its tool mix and call rate from 3 development sessions in the public sample.
`python -m sentinel.history.calibrate` recomputes the same profile from 2,524 completed AgentLogs sessions
(151,928 tool calls) into `sentinel/history/calibration.json`. Build a twin with it using
`python -m sentinel prepare --calibration sentinel/history/calibration.json`. Without the flag the bundle and its
dataset ID are unchanged. The real profile has 6.03 tool calls per session-minute (sample: 3.65) and adds `read`
(22%) and `edit` (9%) calls, which the sample lacks.
