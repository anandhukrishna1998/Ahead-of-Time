"""Forecast closed minutes of live work and propose evidence-backed human review."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from math import isfinite

from .timestral_contract import HORIZONS, MAX_CONTEXT, MIN_CONTEXT, MODEL


MINUTE = timedelta(minutes=1)
LIVE_HORIZONS = {**HORIZONS, "review_items": 15, "tool_calls": 15}
BASELINE = "Persistence baseline"


def _utc(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("Live timestamps must include a timezone")
    return value.astimezone(timezone.utc)


def _histories(rows, cutoff):
    """Keep simultaneous grids; absent minutes or observations stay unknown."""
    first = cutoff - MAX_CONTEXT * MINUTE
    by_minute = {}
    latest = {}
    for row in rows:
        minute = _utc(row["bucket"])
        if minute < first or minute >= cutoff:
            continue
        if minute.second or minute.microsecond:
            raise ValueError("A live feature bucket must begin on a whole minute")
        if row.get("ingested_at") is not None and _utc(row["ingested_at"]) > cutoff:
            continue
        key = (row["workload_id"], minute)
        if key in by_minute:
            raise ValueError("Duplicate live feature bucket")
        by_minute[key] = row
        if minute == cutoff - MINUTE:
            latest[row["workload_id"]] = row
    if not latest:
        return {}, {}
    oldest = min(minute for _, minute in by_minute)
    length = max(MIN_CONTEXT, (cutoff - oldest) // MINUTE)
    first = cutoff - length * MINUTE
    histories = {}
    for (workload, minute), row in by_minute.items():
        if workload not in latest:
            continue
        for target in LIVE_HORIZONS:
            value = row.get(target)
            if value is None:
                continue
            value = float(value)
            if not isfinite(value) or value < 0:
                raise ValueError("A live metric is outside its domain")
            if target == "audit_coverage" and value > 1 or target == "policy_alert_rate" and value > 100:
                raise ValueError("A live rate is outside its domain")
            series_key = workload, target
            if series_key not in histories:
                histories[series_key] = [None] * length
            histories[series_key][(minute - first) // MINUTE] = value
    return histories, latest


def _forecast(histories, cutoff, predict):
    model = MODEL if predict is not None else BASELINE
    result = {"status": "warming_up", "model": model, "origin": cutoff.isoformat(),
              "horizon_minutes": max(LIVE_HORIZONS.values()), "series": [],
              "detail": "Waiting for a completed minute of observed activity."}
    if not histories:
        return result
    if predict is not None:
        try:
            predictions, latency = predict(histories)
            series = []
            for key, history in sorted(histories.items()):
                steps = predictions[key]
                if len(steps) != LIVE_HORIZONS[key[1]]:
                    raise ValueError("Unexpected live forecast horizon")
                if any(len(step) != 3 or not all(isfinite(x) for x in step)
                       or not step[0] <= step[1] <= step[2] for step in steps):
                    raise ValueError("Invalid live forecast quantiles")
                series.append(_series(key, history, steps, cutoff))
            if not isfinite(latency) or latency < 0:
                raise ValueError("Invalid inference duration")
        except Exception:
            # Status is browser-visible. Endpoint addresses, tokens and provider errors stay private.
            result.update(status="unavailable", detail="The private Timestral request did not return a verified forecast.")
            return result
        result.update(status="ready", series=series, inference_ms=latency,
                      detail="Private EC2 inference on observed minutes. Missing history stays unknown; bands show q10–q90.")
    else:
        for key, history in sorted(histories.items()):
            if history[-1] is not None:
                steps = [(None, history[-1], None)] * LIVE_HORIZONS[key[1]]
                result["series"].append(_series(key, history, steps, cutoff))
        if result["series"]:
            result.update(status="ready", detail="Local baseline repeats the last completed minute at every forecast step.")
    return result


def _series(key, history, steps, cutoff):
    workload, target = key
    return {"workload_id": workload, "target": target, "horizon_minutes": len(steps),
            "observed_minutes": sum(v is not None for v in history), "context_minutes": len(history),
            "points": [{"step": i, "at": (cutoff + i * MINUTE).isoformat(),
                        "low": low, "estimate": median, "high": high}
                       for i, (low, median, high) in enumerate(steps, 1)]}


def _prescribe(latest, forecast, cutoff):
    """Prioritize observed blocked work, review findings, coverage gaps, then expected demand."""
    if not latest:
        return None
    projected = {s["workload_id"]: s["points"][0]["estimate"] for s in forecast["series"]
                 if s["target"] == "review_items"}
    candidates = []
    for workload, row in sorted(latest.items()):
        evidence = []
        flags, items, coverage = (row.get(k) for k in ("flagged_sessions", "review_items", "audit_coverage"))
        estimate = projected.get(workload)
        if flags is not None:
            evidence.append(f"{flags:g} live worker sessions had a blocked operation in the last completed minute.")
        if items is not None:
            evidence.append(f"Workers identified {items:g} source review items in that minute.")
        if coverage is not None:
            evidence.append(f"{coverage:.0%} of expected live agents checked in.")
        if estimate is not None:
            evidence.append(f"{forecast['model']} estimates {estimate:.2f} review items for the next minute.")

        if flags is not None and flags > 0:
            priority, magnitude = 4, flags
            action, title = "review_blocked", "Review blocked worker operations"
            reason = "The live worker policy gate blocked an operation. Inspect the affected batch before closing it."
        elif items is not None and items > 0:
            priority, magnitude = 3, items
            action, title = "review_findings", "Review the flagged source records"
            reason = "The workers found records that require a human check."
        elif coverage is not None and coverage < 1:
            priority, magnitude = 2, 1 - coverage
            action, title = "check_coverage", "Check missing agent reports"
            reason = "Some expected agents did not report during the last completed minute."
        elif estimate is not None and estimate >= 1:
            priority, magnitude = 1, estimate
            action, title = "prepare_review", "Prepare for incoming review work"
            reason = "Expected demand reaches at least one review item in the next minute."
        elif flags is not None and items is not None and coverage == 1:
            priority, magnitude = 0, 0
            action, title = "monitor", "Continue monitoring"
            reason = "All expected agents checked in and workers recorded zero review items or blocked sessions."
        else:
            continue
        candidates.append(((priority, magnitude), workload, action, title, reason, evidence))
    if not candidates:
        return None
    _, workload, action, title, reason, evidence = max(candidates, key=lambda candidate: candidate[0])
    key = f"{cutoff.isoformat()}|{workload}|{action}"
    return {"id": "review_" + sha256(key.encode()).hexdigest()[:20], "created_at": cutoff.isoformat(),
            "status": "pending", "workload_id": workload, "action": action, "method": "rules",
            "title": title, "reason": reason, "evidence": evidence}


def decide_live(rows, cutoff, *, predict=None):
    """Consume already cutoff-safe aggregates. A VPC predictor must verify the model contract."""
    cutoff = _utc(cutoff)
    if cutoff.second or cutoff.microsecond:
        raise ValueError("Live forecast origins must be whole minutes")
    histories, latest = _histories(rows, cutoff)
    forecast = _forecast(histories, cutoff, predict)
    return forecast, _prescribe(latest, forecast, cutoff)
