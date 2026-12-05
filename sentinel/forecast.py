"""Read closed-minute features, call private Timestral, and publish replay forecasts."""
import hashlib
import http.client
import ipaddress
import json
import math
import os
import ssl
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from .storage import SQL_DIR, connect_settings, features
from .timestral_contract import CHECKPOINT, HORIZONS, MAX_BATCH, MAX_CONTEXT, MIN_CONTEXT, MODEL, QUANTILES, RUNTIME


MINUTE = timedelta(minutes=1)


def build_series(rows, cutoff, lookback):
    start = cutoff - lookback * MINUTE
    histories = {}
    seen = set()
    active = set()
    for row in rows:
        bucket = row["bucket"]
        if bucket.tzinfo is None:
            bucket = bucket.replace(tzinfo=timezone.utc)
        i, remainder = divmod(bucket - start, MINUTE)
        if remainder or not 0 <= i < lookback:
            raise ValueError("A feature bucket is outside the completed-minute grid")
        workload = row["workload_id"]
        if (workload, i) in seen:
            raise ValueError("Duplicate workload/minute feature bucket")
        seen.add((workload, i))
        if i == lookback - 1:
            active.add(workload)
        for target in HORIZONS:
            key = workload, target
            if key not in histories:
                histories[key] = [None] * lookback
            value = row[target]
            if value is not None:
                if not math.isfinite(value):
                    raise ValueError("Nonfinite feature value")
                histories[key][i] = float(value)
    return {key: histories[key] for key in sorted(histories)
            if key[0] in active and any(v is not None for v in histories[key])}


def predict(endpoint, histories, horizons=HORIZONS):
    url = urlsplit(endpoint["url"])
    if (url.scheme != "https" or not url.hostname or not ipaddress.ip_address(url.hostname).is_private
            or url.username or url.password or url.port not in (443, None) or url.path not in ("", "/")):
        raise ValueError("Expected the private HTTPS address from the model deployment")
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    tls.load_verify_locations(cadata=endpoint["ca_pem"])
    connection = http.client.HTTPSConnection(url.hostname, port=443, context=tls, timeout=60)
    keys, values, latency_ms = list(histories), {}, 0.0
    try:
        for start in range(0, len(keys), MAX_BATCH):
            batch = keys[start:start + MAX_BATCH]
            horizon = max(horizons[key[1]] for key in batch)
            payload = json.dumps({"history": [histories[key] for key in batch], "horizon": horizon}, allow_nan=False)
            connection.request("POST", "/v1/forecast", body=payload, headers={"Content-Type": "application/json"})
            response = connection.getresponse()
            body = response.read(1024 * 1024 + 1)
            if response.status != 200 or len(body) > 1024 * 1024:
                raise RuntimeError(f"Timestral request failed (HTTP {response.status})")
            data = json.loads(body)
            if ((data["model"], data["checkpoint"], data["runtime"], data["device"]) != (MODEL, CHECKPOINT, RUNTIME, "cpu")
                    or tuple(data["levels"]) != QUANTILES or len(data["predictions"]) != len(batch)):
                raise ValueError("Unexpected Timestral model, quantile levels or batch size")
            for key, steps in zip(batch, data["predictions"]):
                if len(steps) != horizon or any(len(q) != 3 or not all(math.isfinite(x) for x in q)
                                                or not q[0] <= q[1] <= q[2] for q in steps):
                    raise ValueError("Invalid Timestral forecast shape or quantiles")
                values[key] = steps[:horizons[key[1]]]
            latency_ms += data["inference_ms"]
    finally:
        connection.close()
    return values, latency_ms


def run(db, endpoint, dataset, scenario, cutoff, lookback=120, predictor=None):
    """predictor: optional in-process callable(histories) -> (values, latency_ms), e.g.
    sentinel.local_timestral.predict. Default: the private HTTPS service at `endpoint`."""
    if cutoff.tzinfo is None or cutoff.second or cutoff.microsecond or not MIN_CONTEXT <= lookback <= MAX_CONTEXT:
        raise ValueError("Use a timezone-aware whole-minute cutoff and 60–180 context minutes")
    cutoff = cutoff.astimezone(timezone.utc)
    feature_hash = hashlib.sha256((SQL_DIR / "features_1m.sql").read_text().encode()).hexdigest()
    identity = [dataset, scenario, cutoff.isoformat(), lookback, MODEL, CHECKPOINT, RUNTIME,
                HORIZONS, QUANTILES, feature_hash, "timestral-replay-v1"]
    run_id = "ts_" + hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    params = {"id": run_id}
    report = {"forecast_id": run_id, "model": MODEL, "checkpoint": CHECKPOINT, "dataset": dataset,
              "scenario": scenario, "cutoff": cutoff.isoformat(), "lookback": lookback}
    verify_sql = ("SELECT count(), uniqExact((series_id,target,horizon_step)) FROM sentinel.forecasts "
                  "WHERE forecast_id={id:String}")
    cached = db.query("SELECT forecast_rows, inference_ms FROM sentinel.timestral_runs FINAL "
                      "WHERE forecast_id={id:String}", parameters=params).result_rows
    if cached:
        n, latency = cached[0]
        if tuple(db.query(verify_sql, parameters=params).first_row) != (n, n):
            raise RuntimeError("The published forecast has inconsistent row counts")
        return dict(report, rows=n, inference_ms=latency, cached=True)
    histories = build_series(features(db, dataset, scenario, cutoff, lookback).named_results(), cutoff, lookback)
    if not histories:
        raise ValueError("No active workload has observed target history at this cutoff")
    values, latency = predictor(histories) if predictor else predict(endpoint, histories)
    rows = {(workload, target, step):
            [run_id, MODEL, "agent_events", workload, target, cutoff, step, cutoff + step * MINUTE, *q, 1]
            for (workload, target), steps in values.items() for step, q in enumerate(steps, 1)}
    stored = db.query("SELECT series_id,target,horizon_step FROM sentinel.forecasts WHERE forecast_id={id:String}",
                      parameters=params).result_rows
    existing = set(stored)
    if len(stored) != len(existing) or not existing.issubset(rows):
        raise RuntimeError("Unexpected rows already exist for this forecast ID")
    missing = sorted(rows.keys() - existing)
    if missing:
        token = hashlib.sha256(json.dumps([run_id, missing]).encode()).hexdigest()
        db.insert("sentinel.forecasts", [rows[key] for key in missing],
                  column_names=["forecast_id", "model_id", "source_table", "series_id", "target", "origin_ts",
                                "horizon_step", "target_ts", "q10", "q50", "q90", "is_backtest"],
                  settings={"insert_deduplicate": 1, "insert_deduplication_token": token})
    if tuple(db.query(verify_sql, parameters=params).first_row) != (len(rows), len(rows)):
        raise RuntimeError("Stored forecast rows failed verification")
    counts = {f"{w}/{t}": sum(v is not None for v in series) for (w, t), series in histories.items()}
    db.insert("sentinel.timestral_runs",
              [[run_id, dataset, scenario, cutoff, MODEL, CHECKPOINT, RUNTIME, lookback, counts, len(rows), latency]],
              column_names=["forecast_id", "dataset_id", "scenario_id", "cutoff", "model_id", "checkpoint",
                            "model_runtime", "lookback_minutes", "observed_minutes", "forecast_rows", "inference_ms"])
    return dict(report, rows=len(rows), inference_ms=latency, cached=False)


def main():
    import boto3

    secret = boto3.client("secretsmanager").get_secret_value(SecretId=os.environ["FORECAST_SECRET_ARN"])
    descriptor = boto3.client("s3").get_object(Bucket=os.environ["DATA_BUCKET"], Key="timestral/endpoint.json")
    endpoint = json.loads(descriptor["Body"].read())
    request = json.loads(os.environ["SENTINEL_FORECAST_REQUEST"])
    with connect_settings(json.loads(secret["SecretString"])) as db:
        result = run(db, endpoint, request["dataset"], request["scenario"],
                     datetime.fromisoformat(request["cutoff"]), request["lookback"])
    print("SENTINEL_RESULT " + json.dumps(result))


if __name__ == "__main__":
    main()
