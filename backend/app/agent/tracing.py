"""Langfuse tracing of every LLM and tool call (LangChain callback). Optional: without the keys,
tracing is off and startup logs a warning.

Each investigation is one trace named "investigation", with session id = investigation id and
metadata repo / run_id / agent_version / model (passed as LangChain run metadata, which the
Langfuse handler maps to trace attributes).
"""

import logging
from typing import Any

from app.config import Settings

log = logging.getLogger(__name__)

_public_key: str | None = None
_client: Any = None


def init_tracing(settings: Settings) -> bool:
    """Create the Langfuse client once at startup. Returns whether tracing is on."""
    global _public_key, _client
    if settings.langfuse_public_key is None or settings.langfuse_secret_key is None:
        log.warning("Langfuse keys missing (LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY): tracing is off.")
        return False
    from langfuse import Langfuse

    public = settings.langfuse_public_key.get_secret_value()
    _client = Langfuse(public_key=public, secret_key=settings.langfuse_secret_key.get_secret_value(),
                       base_url=settings.langfuse_host or None)
    _public_key = public
    return True


def shutdown_tracing() -> None:
    global _client, _public_key
    if _client is not None:
        try:
            _client.shutdown()  # flushes pending spans
        except Exception:
            log.warning("Langfuse shutdown failed", exc_info=True)
    _client = _public_key = None


def trace_config(investigation_id: str, repo: str, run_id: int, agent_version: str, model: str) -> dict:
    """callbacks + metadata for the graph's RunnableConfig (empty callbacks when tracing is off)."""
    callbacks = []
    if _public_key is not None:
        from langfuse.langchain import CallbackHandler

        callbacks.append(CallbackHandler(public_key=_public_key))
    return {
        "callbacks": callbacks,
        "run_name": "investigation",
        "metadata": {
            "langfuse_trace_name": "investigation",
            "langfuse_session_id": investigation_id,
            "repo": repo,
            "run_id": run_id,
            "agent_version": agent_version,
            "model": model,
        },
    }
