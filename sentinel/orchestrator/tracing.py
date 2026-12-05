"""Langfuse tracing: LangChain/LangGraph callback that also records Mistral token cost."""
from contextlib import nullcontext

from langfuse import Langfuse, get_client, propagate_attributes
from langfuse.langchain import CallbackHandler
from langfuse.langchain.CallbackHandler import _parse_usage

from .config import PRICE_CACHED_INPUT, PRICE_INPUT, PRICE_OUTPUT
from .scores import SCORE_FORECAST_LATENCY_MS, SCORE_SURGE_POSSIBLE, score_trace


def langfuse() -> Langfuse:
    """Langfuse client from LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY / LANGFUSE_BASE_URL in .env."""
    return get_client()


def trace_timestral_forecast(run_id, origin, series_ids, predict_fn, *, outlook_fn=None):
    """Run a Timestral predict call inside a Langfuse span and score latency / surge_possible.

    predict_fn() -> (quantiles, latency_ms). Never fails the forecast if Langfuse is down.
    """
    try:
        lf = langfuse()
        ctx = propagate_attributes(
            trace_name="timestral-forecast",
            session_id=run_id,
            tags=["sentinel", "timestral", "forecast"],
            metadata={"origin": origin.isoformat() if hasattr(origin, "isoformat") else str(origin),
                      "series": list(series_ids)},
        )
        obs = lf.start_as_current_observation(
            name="timestral-forecast",
            as_type="span",
            input={"series": list(series_ids), "origin": str(origin)},
        )
    except Exception:
        return predict_fn()

    with ctx:
        with obs as root:
            quantiles, ms = predict_fn()
            output = {"inference_ms": ms, "series": list(series_ids)}
            if outlook_fn is not None:
                try:
                    output["outlook"] = outlook_fn(quantiles)
                except Exception:
                    pass
            try:
                root.update(output=output)
                tid = lf.get_current_trace_id()
                scores = {SCORE_FORECAST_LATENCY_MS: {"value": float(ms), "data_type": "NUMERIC"}}
                if outlook_fn is not None and "outlook" in output:
                    any_possible = any(
                        s.get("surge_possible") for s in (output["outlook"].get("series") or {}).values()
                    )
                    scores[SCORE_SURGE_POSSIBLE] = {
                        "value": 1.0 if any_possible else 0.0,
                        "data_type": "BOOLEAN",
                        "comment": "any series has q90 above train p95 in the forecast window",
                    }
                score_trace(lf, tid, scores)
                lf.flush()
            except Exception:
                pass
            return quantiles, ms


def safe_observation(lf, name, *, as_type="span", input=None, tags=None, session_id=None, metadata=None):
    """Start a Langfuse observation, or nullcontext if the client is unavailable."""
    try:
        attrs = propagate_attributes(
            trace_name=name,
            session_id=session_id or "",
            tags=tags or ["sentinel"],
            metadata=metadata or {},
        )
        obs = lf.start_as_current_observation(name=name, as_type=as_type, input=input or {})
        return attrs, obs
    except Exception:
        return nullcontext(), nullcontext()


def cost_of(usage: dict) -> dict:
    """USD cost per usage type for Mistral Large 4."""
    usage = usage or {}
    cached = usage.get("input_cached_tokens") or usage.get("cache_read") or 0
    fresh_input = max((usage.get("input") or 0) - cached, 0)
    output = usage.get("output") or 0
    cost = {"input": fresh_input * PRICE_INPUT, "output": output * PRICE_OUTPUT}
    if cached:
        cost["input_cached_tokens"] = cached * PRICE_CACHED_INPUT
    cost["total"] = sum(cost.values())
    return cost


class CostTrackingHandler(CallbackHandler):
    """Langfuse's LangChain handler, plus cost_details on every generation.

    Langfuse only infers cost for models it has a price for; setting it here keeps cost correct for
    mistral-large-4-0 without changing project settings. Tokens and latency come from the base handler.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.totals = {"input": 0, "output": 0, "total": 0, "cost_usd": 0.0, "llm_calls": 0}

    def on_llm_end(self, response, *, run_id, parent_run_id=None, **kwargs):
        try:
            usage = _parse_usage(response) or {}
            generation = self._runs.get(run_id)
            if generation is not None and usage:
                cost = cost_of(usage)
                generation.update(cost_details=cost)
                for key in ("input", "output", "total"):
                    self.totals[key] += usage.get(key) or 0
                self.totals["cost_usd"] += cost["total"]
                self.totals["llm_calls"] += 1
        except Exception:  # never let cost accounting break the run
            pass
        return super().on_llm_end(response, run_id=run_id, parent_run_id=parent_run_id, **kwargs)
