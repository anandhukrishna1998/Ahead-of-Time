"""Connections for the local orchestrator: ClickHouse, Mistral Large 4 and Langfuse, all from .env."""
import os
from pathlib import Path

import clickhouse_connect
from dotenv import load_dotenv

from ..storage import connect_settings

ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT / ".env")
# Langfuse Python SDK accepts LANGFUSE_BASE_URL; local .env often uses LANGFUSE_HOST.
if os.environ.get("LANGFUSE_HOST") and not os.environ.get("LANGFUSE_BASE_URL"):
    os.environ["LANGFUSE_BASE_URL"] = os.environ["LANGFUSE_HOST"]

MISTRAL_MODEL = "mistral-large-4-0"
# USD per token, from docs.mistral.ai/models/mistral-large-4-0 ($0.70 / $0.07 cached / $2.10 per 1M tokens)
PRICE_INPUT = 0.70 / 1_000_000
PRICE_CACHED_INPUT = 0.07 / 1_000_000
PRICE_OUTPUT = 2.10 / 1_000_000

TIMESTRAL_DIR = ROOT / "data" / "models" / "timestral-28m"


def clickhouse():
    """Connect with the .env login. Some networks block 8443, so fall back to 443 (same service)."""
    host = os.environ["CLICKHOUSE_HOST"].removeprefix("https://").split("/")[0].split(":")[0]
    settings = {"host": host, "username": os.environ.get("CLICKHOUSE_USER") or "default",
                "password": os.environ["CLICKHOUSE_PASSWORD"]}
    port = int(os.environ.get("CLICKHOUSE_PORT") or 8443)
    for attempt in dict.fromkeys([port, 443]):
        try:
            return connect_settings(dict(settings, port=attempt))
        except clickhouse_connect.driver.exceptions.OperationalError:
            continue
    raise RuntimeError("ClickHouse Cloud is unreachable on ports 8443 and 443")


def mistral_api_key():
    return os.environ["MISTRAL_API_KEY"]
