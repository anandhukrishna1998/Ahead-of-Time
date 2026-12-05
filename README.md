# Ahead-of-Time

Sentinel prepares defensive telemetry for forecasting security-review demand across agent sessions. This first milestone builds a reproducible dataset, loads it into ClickHouse and exposes one-minute features for replay.

## Run the importer

Use Python 3.12 or 3.13 from the repository root.

```sh
python -m pip install -r requirements.txt
python -m sentinel prepare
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

## Real-scale history for forecasting

`sentinel/history/` loads the full AgentLogs `agent_sessions` table (635,886 real Copilot coding-agent sessions,
May 2025 to September 2026) and 2 of the 505 `agent_session_logs` shards, then builds zero-filled hourly series
for Timestral. It shares `clickhouse.local.json` with the importer above and writes only its own tables.

```sh
sentinel/history/download.sh                 # ~470 MB into data/raw/ (git-ignored)
python -m sentinel.history.prepare           # clean parquet into data/clean/
python -m sentinel.history.load --local      # optional dry run on embedded ClickHouse (chDB)
python -m sentinel.history.load              # load into ClickHouse Cloud
```

| Table | Rows | Grain | Timestamp | Targets |
| --- | --- | --- | --- | --- |
| `sentinel.agentlogs_sessions` | 635,886 | one session | `created_at` | `is_failed`, `is_timed_out`, `error_category` |
| `sentinel.agentlogs_tool_calls` | 158,544 | one tool call | `event_ts` | `flag_network`, `flag_credential_path`, `flag_privilege`, `flag_force_push`, `flag_destructive` |
| `sentinel.sessions_hourly` | 97,184 | series × hour | `bucket` | **`incidents`** (failed + timed out), `failure_rate`, `rate_limited`, `sessions`, `premium_requests` |
| `sentinel.tool_calls_daily` | 4,950 | tool category × day | `bucket` | `risky_calls`, `tool_calls` |
| `sentinel.sessions_hourly_split` | view | | | `split`: `train` until 2026-08-31, `holdout` for September 2026 |
| `sentinel.forecasts`, `sentinel.agent_outputs` | empty | | | written by the forecasting and agent services |

`series_id` is a model family (`claude-sonnet`, `claude-opus`, `gpt`, `unknown`, …) or `all`. Prompts, user, repository
and command text are dropped; tool-call arguments are only used to compute the boolean `flag_*` columns.
The source's content-filter and model-latency fields are empty in this release, so they are not used.
