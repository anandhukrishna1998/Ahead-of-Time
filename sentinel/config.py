"""Runtime configuration loaded from environment / .env."""

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    mistral_api_key: str = ""
    mistral_model: str = "mistral-large-latest"

    timestral_model_id: str = "mistralai/Timestral-28M"
    timestral_device: str = "cpu"
    timestral_mock: bool = Field(
        default=False,
        description="If true, use a deterministic mock forecaster (no model download).",
    )

    clickhouse_host: str = "localhost"
    clickhouse_port: int = 8123
    clickhouse_user: str = "default"
    clickhouse_password: str = ""
    clickhouse_database: str = "sentinel"
    clickhouse_secure: bool = Field(
        default=False,
        description="Use HTTPS (required for ClickHouse Cloud on 443).",
    )

    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
    langfuse_host: str = "https://cloud.langfuse.com"

    scenario_seed: int = 42
    default_scenario_id: str = "cascade_v1"

    # Policy / budget knobs (frozen before holdout)
    review_budget_per_cycle: int = 10
    flagged_q90_threshold: float = 8.0
    alert_rate_q90_threshold: float = 12.0
    coverage_q10_threshold: float = 0.75
    forecast_lookback_minutes: int = 120
    forecast_horizon_minutes: int = 30
    lambda_disruption: float = 1.0
    mu_review: float = 0.5


@lru_cache
def get_settings() -> Settings:
    return Settings()
