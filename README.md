# Sentinel (Ahead of Time)

Predictive AI security control plane for the Mistral × ClickHouse hackathon.

Forecast agent-risk with **Timestral**, investigate with **Mistral Large**, prescribe human-approved actions in a digital twin. Data plane: **ClickHouse**. Traces: **Langfuse**.

This branch merges:
- **origin/main** — working Cloud importer (`clickhouse.local.json`, verified TLS)
- **MVP** — forecast → investigate → prescribe → Streamlit + backtest

## Setup (uv)

```bash
uv sync
source .venv/bin/activate
# or: uv run python -m sentinel …
```

Optional Timestral weights:

```bash
uv sync --extra timestral
```

## ClickHouse Cloud (same as main)

In the service **Connect → Python** panel, put HTTPS details in `clickhouse.local.json` (gitignored), or:

```bash
uv run python -m sentinel sync-config
uv run python -m sentinel check
```

```bash
uv run python scripts/smoke_ch.py
uv run python scripts/setup_db.py --load-scenario
```

If `check` hangs on `:443`, Cloud is unreachable from this network. Local fallback:

```bash
docker compose up -d
mv clickhouse.local.json /tmp/clickhouse.local.json.bak   # so client uses .env
export CLICKHOUSE_HOST=localhost CLICKHOUSE_PORT=8123 CLICKHOUSE_SECURE=false CLICKHOUSE_PASSWORD=
uv run python scripts/setup_db.py --load-scenario
```

## Dataset pipeline (from main)

```bash
uv run python -m sentinel prepare
uv run python -m sentinel load --config clickhouse.local.json
```

## Shared hackathon dataset (primary)

Reads `sessions_hourly` / AgentLogs risk flags; writes `forecasts` + `agent_outputs`.

```bash
uv run python scripts/run_shared_cycle.py --horizon-hours 24 --lookback-hours 168
```

Origin defaults to end of the **train** split (2026-08-31) so the 24h horizon lands in **holdout**.

## Forecast / prescribe MVP (synthetic twin fallback)

```bash
cp .env.example .env   # Mistral + Langfuse keys
uv run streamlit run sentinel/app.py
uv run python -m sentinel.backtest --scenario-id holdout_v1 --seed 99
```

## Safety

- Investigator tools are read-only / allowlisted.
- Approvals mutate the digital twin only.
- Never invent Timestral numbers if the model is unavailable (`TIMESTRAL_MOCK=true` for offline).
