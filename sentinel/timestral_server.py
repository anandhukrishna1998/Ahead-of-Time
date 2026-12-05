"""VPC-only CPU inference service. The checkpoint is installed before startup."""
import os
from contextlib import asynccontextmanager
from time import perf_counter
from typing import Annotated

import numpy as np
import torch
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field, FiniteFloat
from timestral import TimestralForecaster

from .timestral_contract import CHECKPOINT, MAX_BATCH, MAX_CONTEXT, MIN_CONTEXT, MODEL, QUANTILES, RUNTIME


Series = Annotated[list[FiniteFloat | None], Field(min_length=MIN_CONTEXT, max_length=MAX_CONTEXT)]


class ForecastInput(BaseModel):
    history: Annotated[list[Series], Field(min_length=1, max_length=MAX_BATCH)]
    horizon: Annotated[int, Field(ge=1, le=30)]


@asynccontextmanager
async def lifespan(app):
    torch.set_num_threads(2)
    model = TimestralForecaster.from_pretrained(os.environ["TIMESTRAL_MODEL_DIR"], device="cpu",
                                                local_files_only=True)
    with torch.inference_mode():
        model.forecast(np.zeros((1, 1, MIN_CONTEXT), dtype=np.float32), prediction_length=1)
    app.state.model = model
    yield


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/health")
async def health():
    return {"model": MODEL, "checkpoint": CHECKPOINT, "runtime": RUNTIME, "device": "cpu"}


@app.post("/v1/forecast")
async def forecast(request: ForecastInput):
    if len({len(s) for s in request.history}) != 1 or any(all(v is None for v in s) for s in request.history):
        raise HTTPException(422, "Each series needs an observation and the same number of minutes")
    values = np.asarray(request.history, dtype=np.float32)[:, None, :]
    start = perf_counter()
    with torch.inference_mode():
        output = app.state.model.forecast(values, prediction_length=request.horizon)
        quantiles = torch.stack([output.quantile(q)[:, 0, :] for q in QUANTILES], dim=-1).cpu().numpy()
    if not np.isfinite(quantiles).all():
        raise HTTPException(503, "Nonfinite model output")
    return {**await health(), "levels": QUANTILES, "predictions": quantiles.tolist(),
            "inference_ms": round((perf_counter() - start) * 1000, 3)}
