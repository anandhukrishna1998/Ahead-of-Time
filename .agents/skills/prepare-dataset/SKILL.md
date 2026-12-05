---
name: prepare-dataset
description: Build and optionally load the Sentinel telemetry ZIP from pinned AgentLogs + twin data.
---

# Prepare dataset

## When

Changing `agentlogs.py`, `replay.py`, `bundle.py`, or schema, or refreshing ClickHouse contents.

## Steps

```sh
python -m pip install -r requirements.txt
python -m unittest tests.test_data
python -m sentinel prepare
python -m sentinel check --config clickhouse.local.json
python -m sentinel load --config clickhouse.local.json
```

## Failure cases

- AgentLogs checksum/size mismatch → pinned revision changed; update `FILES` hashes deliberately.
- ClickHouse connect timeout → verify host/port (prefer 443) and IP allow list.
- Load row-count mismatch → do not ignore; fix bundle or schema before publishing `dataset_releases`.

## Output

`build/sentinel-dataset.zip` and verified tables under `sentinel` / `sentinel_eval`.
