"""Langfuse tracing helpers — no-op friendly when keys are missing."""

from __future__ import annotations

from contextlib import contextmanager
from functools import lru_cache
from typing import Any, Iterator

from sentinel.config import get_settings


@lru_cache
def get_langfuse():
    settings = get_settings()
    if not settings.langfuse_public_key or not settings.langfuse_secret_key:
        return None
    try:
        from langfuse import Langfuse

        return Langfuse(
            public_key=settings.langfuse_public_key,
            secret_key=settings.langfuse_secret_key,
            host=settings.langfuse_host,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[langfuse] init failed: {exc}")
        return None


@contextmanager
def traced(name: str, metadata: dict[str, Any] | None = None) -> Iterator[dict[str, Any]]:
    """Yield a mutable span context with optional Langfuse trace id (SDK v5)."""
    lf = get_langfuse()
    ctx: dict[str, Any] = {"trace_id": "", "name": name, "metadata": metadata or {}}
    observation = None
    if lf is not None:
        try:
            observation = lf.start_observation(name=name, metadata=metadata or {})
            ctx["trace_id"] = (
                getattr(observation, "trace_id", None)
                or lf.get_current_trace_id()
                or getattr(observation, "id", "")
                or ""
            )
            ctx["_observation"] = observation
        except Exception as exc:  # noqa: BLE001
            print(f"[langfuse] observation start failed: {exc}")
    try:
        yield ctx
        if observation is not None:
            try:
                observation.update(output=ctx.get("output"))
            except Exception:
                pass
    finally:
        if observation is not None:
            try:
                observation.end()
            except Exception:
                pass
        if lf is not None:
            try:
                lf.flush()
            except Exception:  # noqa: BLE001
                pass


def langchain_callbacks():
    """Return LangChain callback handlers when Langfuse is configured."""
    settings = get_settings()
    if not settings.langfuse_public_key:
        return []
    try:
        from langfuse.langchain import CallbackHandler

        return [CallbackHandler()]
    except Exception:
        try:
            from langfuse.callback import CallbackHandler

            return [CallbackHandler()]
        except Exception as exc:  # noqa: BLE001
            print(f"[langfuse] callback unavailable: {exc}")
            return []
