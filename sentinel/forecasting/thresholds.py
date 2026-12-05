"""Frozen threshold screening over Timestral quantiles."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np

from sentinel.config import get_settings
from sentinel.forecasting.adapter import ForecastResult


@dataclass
class ScreenAlert:
    workload_id: str
    forecast_id: str
    reason: str
    target: str
    quantile: float
    value: float
    threshold: float
    severity: str


def apply_frozen_thresholds(
    forecast: ForecastResult,
    workload_id: str,
) -> list[ScreenAlert]:
    """Escalate when upper risk quantiles cross policy thresholds or coverage drops."""
    s = get_settings()
    alerts: list[ScreenAlert] = []

    flagged = forecast.quantiles.get("flagged_sessions", {})
    if 0.9 in flagged and flagged[0.9].size:
        peak = float(flagged[0.9].max())
        if peak >= s.flagged_q90_threshold:
            alerts.append(
                ScreenAlert(
                    workload_id=workload_id,
                    forecast_id=forecast.forecast_id,
                    reason="flagged_sessions_q90_cross",
                    target="flagged_sessions",
                    quantile=0.9,
                    value=peak,
                    threshold=s.flagged_q90_threshold,
                    severity="elevated" if peak < s.flagged_q90_threshold * 1.5 else "high",
                )
            )

    alert_rate = forecast.quantiles.get("alert_rate", {})
    if 0.9 in alert_rate and alert_rate[0.9].size:
        peak = float(alert_rate[0.9].max())
        if peak >= s.alert_rate_q90_threshold:
            alerts.append(
                ScreenAlert(
                    workload_id=workload_id,
                    forecast_id=forecast.forecast_id,
                    reason="alert_rate_q90_cross",
                    target="alert_rate",
                    quantile=0.9,
                    value=peak,
                    threshold=s.alert_rate_q90_threshold,
                    severity="elevated",
                )
            )

    coverage = forecast.quantiles.get("audit_coverage", {})
    if 0.1 in coverage and coverage[0.1].size:
        # Require sustained drop (median of early horizon), not a single noisy step
        early = coverage[0.1][: min(5, coverage[0.1].size)]
        trough = float(np.median(early))
        if trough <= s.coverage_q10_threshold:
            alerts.append(
                ScreenAlert(
                    workload_id=workload_id,
                    forecast_id=forecast.forecast_id,
                    reason="audit_coverage_q10_drop",
                    target="audit_coverage",
                    quantile=0.1,
                    value=trough,
                    threshold=s.coverage_q10_threshold,
                    severity="high",
                )
            )

    return alerts


def alerts_as_dicts(alerts: list[ScreenAlert]) -> list[dict[str, Any]]:
    return [
        {
            "workload_id": a.workload_id,
            "forecast_id": a.forecast_id,
            "reason": a.reason,
            "target": a.target,
            "quantile": a.quantile,
            "value": a.value,
            "threshold": a.threshold,
            "severity": a.severity,
        }
        for a in alerts
    ]
