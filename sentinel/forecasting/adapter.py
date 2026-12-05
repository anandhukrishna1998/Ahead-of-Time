"""Timestral forecast adapter with deterministic mock fallback."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from sentinel.config import get_settings

QUANTILES = (0.1, 0.5, 0.9)
TARGETS = ("flagged_sessions", "alert_rate", "audit_coverage")
# Shared AgentLogs hourly targets
SHARED_TARGETS = ("incidents", "failure_rate", "failed")

_forecaster = None
_forecaster_id: str | None = None


@dataclass
class ForecastResult:
    forecast_id: str
    model_id: str
    latency_ms: float
    horizon: int
    # target -> (horizon, quantile) arrays
    quantiles: dict[str, dict[float, np.ndarray]] = field(default_factory=dict)
    history_len: int = 0

    def as_rows(
        self,
        scenario_id: str,
        origin: Any,
        workload_id: str,
        created_at: Any,
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for target, qmap in self.quantiles.items():
            for q, series in qmap.items():
                for step, value in enumerate(series, start=1):
                    rows.append(
                        {
                            "forecast_id": self.forecast_id,
                            "scenario_id": scenario_id,
                            "origin": origin,
                            "workload_id": workload_id,
                            "target": target,
                            "horizon_minutes": self.horizon,
                            "step": step,
                            "quantile": float(q),
                            "prediction": float(value),
                            "model_id": self.model_id,
                            "latency_ms": self.latency_ms,
                            "created_at": created_at,
                        }
                    )
        return rows


def _get_forecaster():
    global _forecaster, _forecaster_id
    settings = get_settings()
    if settings.timestral_mock:
        return None, "mock-persistence-v1"
    if _forecaster is not None:
        return _forecaster, _forecaster_id or settings.timestral_model_id
    try:
        from timestral import TimestralForecaster

        model_id = settings.timestral_model_id
        _forecaster = TimestralForecaster.from_pretrained(
            model_id,
            device=settings.timestral_device,
        )
        _forecaster_id = model_id
        return _forecaster, model_id
    except Exception as exc:  # noqa: BLE001 — fall back for offline hackathon use
        print(f"[timestral] load failed ({exc}); using mock forecaster")
        return None, "mock-persistence-v1"


def _mock_forecast(
    history: np.ndarray,
    horizon: int,
    *,
    clip_min: float | None = None,
    clip_max: float | None = None,
) -> dict[float, np.ndarray]:
    """Deterministic heuristic: persist level with mild trend + fan-out."""
    hist = np.asarray(history, dtype=float)
    if hist.size == 0:
        level = 0.0
        slope = 0.0
    else:
        level = float(np.nanmean(hist[-min(15, hist.size) :]))
        if hist.size >= 5:
            x = np.arange(5)
            y = hist[-5:]
            slope = float(np.polyfit(x, y, 1)[0])
        else:
            slope = 0.0
    steps = np.arange(1, horizon + 1, dtype=float)
    # Dampen extrapolation so short horizons stay near recent level
    damp = 0.25 if clip_max == 1.0 else 1.0
    median = level + (slope * damp) * steps
    base_w = 0.05 if clip_max == 1.0 else max(0.15 * abs(level), 0.5)
    width = base_w + (0.01 if clip_max == 1.0 else 0.05) * steps
    out = {
        0.1: median - width,
        0.5: median,
        0.9: median + width,
    }
    if clip_min is not None or clip_max is not None:
        lo = -np.inf if clip_min is None else clip_min
        hi = np.inf if clip_max is None else clip_max
        out = {q: np.clip(arr, lo, hi) for q, arr in out.items()}
    return out


def _real_forecast(history: np.ndarray, horizon: int, forecaster) -> dict[float, np.ndarray]:
    context = np.asarray(history, dtype=float)
    # Timestral expects finite values; fill NaN with last observation
    if np.isnan(context).any():
        mask = np.isnan(context)
        idx = np.where(~mask, np.arange(len(context)), 0)
        np.maximum.accumulate(idx, out=idx)
        context = context[idx]
    forecast = forecaster.forecast(context, prediction_length=horizon)
    out: dict[float, np.ndarray] = {}
    for q in QUANTILES:
        out[q] = np.asarray(forecast.quantile(q), dtype=float).reshape(-1)[:horizon]
    return out


def _clip_kwargs_for(target: str) -> dict[str, float]:
    if target in {"audit_coverage", "failure_rate"}:
        return {"clip_min": 0.0, "clip_max": 1.0}
    if target in {
        "flagged_sessions",
        "alert_rate",
        "incidents",
        "failed",
        "sessions",
    }:
        return {"clip_min": 0.0}
    return {}


def predict_timestral(
    history_by_target: dict[str, np.ndarray],
    horizon: int | None = None,
    targets: tuple[str, ...] | None = None,
) -> ForecastResult:
    """Forecast each target independently; returns q10/q50/q90 trajectories."""
    settings = get_settings()
    horizon = horizon or settings.forecast_horizon_minutes
    forecaster, model_id = _get_forecaster()
    forecast_id = f"fc_{uuid.uuid4().hex[:10]}"
    t0 = time.perf_counter()
    quantiles: dict[str, dict[float, np.ndarray]] = {}
    hist_len = 0
    target_names = targets or tuple(history_by_target.keys()) or TARGETS
    for target in target_names:
        hist = np.asarray(history_by_target.get(target, []), dtype=float)
        hist_len = max(hist_len, hist.size)
        clip_kwargs = _clip_kwargs_for(target)
        if forecaster is None:
            quantiles[target] = _mock_forecast(hist, horizon, **clip_kwargs)
        else:
            try:
                qmap = _real_forecast(hist, horizon, forecaster)
                if clip_kwargs:
                    lo = clip_kwargs.get("clip_min", -np.inf)
                    hi = clip_kwargs.get("clip_max", np.inf)
                    qmap = {q: np.clip(arr, lo, hi) for q, arr in qmap.items()}
                quantiles[target] = qmap
            except Exception as exc:  # noqa: BLE001
                print(f"[timestral] infer failed for {target}: {exc}; mock fallback")
                quantiles[target] = _mock_forecast(hist, horizon, **clip_kwargs)
                model_id = f"{model_id}+mock-fallback"
    latency_ms = (time.perf_counter() - t0) * 1000.0
    return ForecastResult(
        forecast_id=forecast_id,
        model_id=model_id,
        latency_ms=latency_ms,
        horizon=horizon,
        quantiles=quantiles,
        history_len=hist_len,
    )


def persistence_baseline(
    history_by_target: dict[str, np.ndarray],
    horizon: int | None = None,
) -> ForecastResult:
    """Last-value persistence baseline for forecast quality comparison."""
    settings = get_settings()
    horizon = horizon or settings.forecast_horizon_minutes
    quantiles: dict[str, dict[float, np.ndarray]] = {}
    for target in TARGETS:
        hist = np.asarray(history_by_target.get(target, []), dtype=float)
        level = float(hist[-1]) if hist.size else 0.0
        median = np.full(horizon, level)
        quantiles[target] = {0.1: median * 0.9, 0.5: median, 0.9: median * 1.1}
    return ForecastResult(
        forecast_id=f"fc_persist_{uuid.uuid4().hex[:8]}",
        model_id="persistence-baseline",
        latency_ms=0.0,
        horizon=horizon,
        quantiles=quantiles,
        history_len=max((len(v) for v in history_by_target.values()), default=0),
    )
