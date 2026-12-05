"""Langfuse tracing: LangChain/LangGraph callback that also records Mistral token cost."""
from langfuse import Langfuse, get_client
from langfuse.langchain import CallbackHandler
from langfuse.langchain.CallbackHandler import _parse_usage

from .config import PRICE_CACHED_INPUT, PRICE_INPUT, PRICE_OUTPUT


def langfuse() -> Langfuse:
    """Langfuse client from LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY / LANGFUSE_BASE_URL in .env."""
    return get_client()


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
