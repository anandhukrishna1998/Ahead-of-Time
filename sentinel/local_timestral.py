"""In-process Timestral-28M with the same contract as the private EC2 service (sentinel/timestral_server.py).

Same pinned checkpoint and weights checksum, CPU only, q10/q50/q90. `predict(histories)` returns the same
`(values, latency_ms)` shape as `sentinel.forecast.predict`, so `forecast.run(..., predictor=predict)` works.
"""
import hashlib
import math
from functools import lru_cache
from time import perf_counter

import numpy as np
import torch

from .timestral_contract import CHECKPOINT, HORIZONS, MAX_BATCH, QUANTILES, WEIGHTS_SHA256


@lru_cache(maxsize=1)
def model(model_root=None):
    from timestral import TimestralForecaster

    if model_root is None:
        from .orchestrator.config import TIMESTRAL_DIR
        model_root = TIMESTRAL_DIR
    path = model_root / CHECKPOINT
    with (path / "model.safetensors").open("rb") as weights:
        digest = hashlib.file_digest(weights, "sha256").hexdigest()
    if digest != WEIGHTS_SHA256:
        raise RuntimeError("Timestral weights do not match the pinned checksum")
    forecaster = TimestralForecaster.from_pretrained(str(path), device="cpu", local_files_only=True)
    return forecaster


def predict(histories):
    """histories: {(workload, target): [float | None] * lookback} -> ({key: [[q10, q50, q90], ...]}, ms)."""
    forecaster = model()
    keys, values, latency_ms = list(histories), {}, 0.0
    for start in range(0, len(keys), MAX_BATCH):
        batch = keys[start:start + MAX_BATCH]
        horizon = max(HORIZONS[key[1]] for key in batch)
        series = np.asarray([[np.nan if v is None else v for v in histories[k]] for k in batch], dtype=np.float32)
        began = perf_counter()
        with torch.inference_mode():
            output = forecaster.forecast(series[:, None, :], prediction_length=horizon)
            quantiles = torch.stack([output.quantile(q)[:, 0, :] for q in QUANTILES], dim=-1).cpu().numpy()
        latency_ms += (perf_counter() - began) * 1000
        for key, steps in zip(batch, quantiles.tolist()):
            if any(not all(math.isfinite(x) for x in q) or not q[0] <= q[1] <= q[2] for q in steps):
                raise ValueError("Invalid Timestral forecast shape or quantiles")
            values[key] = steps[:HORIZONS[key[1]]]
    return values, round(latency_ms, 3)
