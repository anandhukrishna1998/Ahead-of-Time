"""Forecast cycle against shared sessions_hourly → sentinel.forecasts."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sentinel.config import get_settings
from sentinel.forecasting.adapter import ForecastResult, predict_timestral
from sentinel.forecasting.thresholds import ScreenAlert, alerts_as_dicts
from sentinel.storage.client import ClickHouseClient, get_client
from sentinel.storage.shared import (
    DEFAULT_SERIES,
    DEFAULT_TARGETS,
    history_by_target,
    latest_train_origin,
    read_hourly_history,
    series_snapshot,
    store_shared_forecasts,
)

# Re-export for callers
__all__ = ["run_shared_forecast_cycle", "apply_shared_thresholds"]


def apply_shared_thresholds(forecast: ForecastResult, series_id: str) -> list[ScreenAlert]:
    """Screen on forecasted incidents / failure_rate for agent populations."""
    settings = get_settings()
    alerts: list[ScreenAlert] = []

    incidents = forecast.quantiles.get("incidents", {})
    if 0.9 in incidents and incidents[0.9].size:
        peak = float(incidents[0.9].max())
        # Absolute incident count heuristic for hourly series
        thr = max(settings.flagged_q90_threshold, 3.0)
        if peak >= thr:
            alerts.append(
                ScreenAlert(
                    workload_id=series_id,
                    forecast_id=forecast.forecast_id,
                    reason="incidents_q90_cross",
                    target="incidents",
                    quantile=0.9,
                    value=peak,
                    threshold=thr,
                    severity="high" if peak >= thr * 1.5 else "elevated",
                )
            )

    fail_rate = forecast.quantiles.get("failure_rate", {})
    if 0.9 in fail_rate and fail_rate[0.9].size:
        peak = float(fail_rate[0.9].max())
        thr = 0.08  # 8% hourly failure rate
        if peak >= thr:
            alerts.append(
                ScreenAlert(
                    workload_id=series_id,
                    forecast_id=forecast.forecast_id,
                    reason="failure_rate_q90_cross",
                    target="failure_rate",
                    quantile=0.9,
                    value=peak,
                    threshold=thr,
                    severity="elevated",
                )
            )

    failed = forecast.quantiles.get("failed", {})
    if 0.9 in failed and failed[0.9].size:
        peak = float(failed[0.9].max())
        thr = 5.0
        if peak >= thr:
            alerts.append(
                ScreenAlert(
                    workload_id=series_id,
                    forecast_id=forecast.forecast_id,
                    reason="failed_sessions_q90_cross",
                    target="failed",
                    quantile=0.9,
                    value=peak,
                    threshold=thr,
                    severity="elevated",
                )
            )
    return alerts


def run_shared_forecast_cycle(
    origin: datetime | None = None,
    series_ids: tuple[str, ...] = DEFAULT_SERIES,
    lookback_hours: int = 168,
    horizon_hours: int | None = None,
    client: ClickHouseClient | None = None,
    trace_id: str = "",
) -> dict[str, Any]:
    """Read sessions_hourly, forecast with Timestral, write shared forecasts, screen."""
    settings = get_settings()
    ch = client or get_client()
    origin = origin or latest_train_origin(ch)
    horizon = horizon_hours or min(48, settings.forecast_horizon_minutes)  # hours for hourly series
    # Use dedicated hourly horizon (default 24h ahead into holdout)
    if horizon_hours is None:
        horizon = 24

    forecasts: dict[str, ForecastResult] = {}
    snapshots: dict[str, Any] = {}
    all_alerts: list[ScreenAlert] = []
    rows_written = 0

    for series_id in series_ids:
        hist_df = read_hourly_history(series_id, origin, lookback_hours=lookback_hours, client=ch)
        snapshots[series_id] = series_snapshot(series_id, origin, client=ch)
        if hist_df.empty:
            continue
        history = history_by_target(hist_df, DEFAULT_TARGETS)
        fc = predict_timestral(history, horizon=horizon, targets=DEFAULT_TARGETS)
        n = store_shared_forecasts(
            forecast_id=fc.forecast_id,
            model_id=fc.model_id,
            series_id=series_id,
            origin=origin,
            horizon=horizon,
            quantiles=fc.quantiles,
            is_backtest=True,
            trace_id=trace_id,
            client=ch,
        )
        rows_written += n
        forecasts[series_id] = fc
        all_alerts.extend(apply_shared_thresholds(fc, series_id))

    return {
        "origin": origin,
        "horizon_hours": horizon,
        "lookback_hours": lookback_hours,
        "series_ids": list(series_ids),
        "forecasts": forecasts,
        "snapshots": snapshots,
        "alerts": all_alerts,
        "alert_dicts": alerts_as_dicts(all_alerts),
        "forecast_rows_written": rows_written,
    }
