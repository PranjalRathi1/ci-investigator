"""The LLM: the ALLOW_LIVE_LLM kill switch, the model factory, and retries on transient errors only.

- GuardedChatOpenAI refuses to be constructed, and refuses every call, unless ALLOW_LIVE_LLM is
  exactly "true". Tests and local checks use a fake model (tests/fake_llm.py) instead.
- The model name comes only from OPENAI_MODEL.
- Every call role gets its own reasoning effort (REASONING_EFFORT_<ROLE>) and output cap. The model is a
  reasoning model: its hidden reasoning tokens count against the same output cap as the answer, so a high
  effort with a small cap can leave no visible text at all. "lowest" means the lowest level the model's
  profile (shipped with langchain-openai) lists; a level the profile doesn't list is refused here, before
  any request. langchain-openai sends the effort as `reasoning_effort` (Chat Completions) or
  `reasoning: {"effort": ...}` (Responses API, used for the agent's tool calls).
- The OpenAI SDK's own retries are off (max_retries=0); call_with_retry() retries at most twice,
  with exponential backoff, and only on timeouts, connection errors, 429 and 5xx. 400/401/403/404/422
  fail at once.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any, Protocol, TypeVar

import httpx
import openai
from langchain_core.language_models import BaseChatModel
from langchain_openai import ChatOpenAI

from app.config import ConfigError, get_settings, live_llm_allowed
from app.pipeline.ingest import ReadableError

log = logging.getLogger(__name__)

T = TypeVar("T")
MAX_RETRIES = 2
BACKOFF_SECONDS = 1.0
REQUEST_TIMEOUT_SECONDS = 60.0


class LiveLLMDisabled(ReadableError):
    """A live OpenAI call was attempted while ALLOW_LIVE_LLM is not "true"."""

    def __init__(self):
        super().__init__("Live LLM calls are disabled: set ALLOW_LIVE_LLM=true to let the agent call OpenAI.")


class LLMCallFailed(ReadableError):
    """The model call failed (after retries, if the error was transient)."""


def _require_live() -> None:
    if not live_llm_allowed(get_settings()):
        raise LiveLLMDisabled()


class GuardedChatOpenAI(ChatOpenAI):
    """ChatOpenAI that checks the kill switch when built and again before every request."""

    def __init__(self, **kwargs: Any):
        _require_live()
        super().__init__(**kwargs)

    def _generate(self, *args: Any, **kwargs: Any):
        _require_live()
        return super()._generate(*args, **kwargs)

    async def _agenerate(self, *args: Any, **kwargs: Any):
        _require_live()
        return await super()._agenerate(*args, **kwargs)

    def _stream(self, *args: Any, **kwargs: Any):
        _require_live()
        return super()._stream(*args, **kwargs)

    async def _astream(self, *args: Any, **kwargs: Any):
        _require_live()
        async for chunk in super()._astream(*args, **kwargs):
            yield chunk


class ModelFactory(Protocol):
    def __call__(self, role: str, max_tokens: int, reasoning_effort: str | None = None) -> BaseChatModel: ...


# The openai SDK's ReasoningEffort values, least reasoning first. Not every model supports every value.
EFFORT_LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
LOWEST = "lowest"
# summary: it only rephrases a finished report. agent / diagnose / fix: low (the evidence rules, not the
# model's confidence, decide the classification; the fix is checked by code and then by CI).
DEFAULT_EFFORT = {"agent": "low", "diagnose": "low", "summary": LOWEST, "fix": "low"}
# A model without a known profile: "lowest" falls back to the level most reasoning models accept.
UNKNOWN_MODEL_LOWEST = "low"


def configured_effort(role: str, settings) -> str:
    """REASONING_EFFORT_<ROLE>, else the role's default: one of EFFORT_LEVELS or "lowest"."""
    raw = getattr(settings, f"reasoning_effort_{role}", None) or DEFAULT_EFFORT[role]
    value = raw.strip().lower()
    if value != LOWEST and value not in EFFORT_LEVELS:
        raise ConfigError(f"REASONING_EFFORT_{role.upper()} must be one of: {', '.join(EFFORT_LEVELS)}, {LOWEST}.")
    return value


def resolve_effort(requested: str, supported: list[str] | None, role: str = "") -> str:
    """The level to send. ``supported``: the model profile's reasoning_effort_levels (None: unknown model)."""
    if not supported:
        return UNKNOWN_MODEL_LOWEST if requested == LOWEST else requested
    if requested == LOWEST:
        return min(supported, key=lambda level: EFFORT_LEVELS.index(level) if level in EFFORT_LEVELS else 99)
    if requested not in supported:
        setting = f"REASONING_EFFORT_{role.upper()}" if role else "The reasoning effort"
        raise ConfigError(f"{setting}={requested} is not supported by this model; it supports: "
                          f"{', '.join(supported)} (or {LOWEST}).")
    return requested


def openai_model_name() -> str:
    """OPENAI_MODEL; never hard-coded."""
    return get_settings().openai_model or ""


def make_chat_model(role: str, max_tokens: int, reasoning_effort: str | None = None) -> BaseChatModel:
    """The live model for one role (agent / diagnose / summary / fix) with its output cap and reasoning
    effort (``reasoning_effort`` overrides the role's setting, e.g. "lowest" for the summary's retry)."""
    _require_live()
    settings = get_settings("OPENAI_API_KEY", "OPENAI_MODEL")
    if settings.openai_api_key is None:  # pragma: no cover - get_settings already checked
        raise ConfigError("Missing required setting(s): OPENAI_API_KEY")
    requested = (reasoning_effort or configured_effort(role, settings)).strip().lower()
    model = GuardedChatOpenAI(
        model=settings.openai_model,
        api_key=settings.openai_api_key,
        max_tokens=max_tokens,  # sent as max_completion_tokens (Responses API: max_output_tokens)
        max_retries=0,  # call_with_retry() decides what is retried
        timeout=REQUEST_TIMEOUT_SECONDS,
        stream_usage=True,  # usage on the last streamed chunk too
        tags=[role],
    )
    supported = (model.profile or {}).get("reasoning_effort_levels")
    return model.model_copy(update={"reasoning_effort": resolve_effort(requested, supported, role)})


def is_transient(exc: BaseException) -> bool:
    if isinstance(exc, (openai.APITimeoutError, openai.APIConnectionError, asyncio.TimeoutError,
                        httpx.TimeoutException, httpx.TransportError)):
        return True
    if isinstance(exc, openai.RateLimitError):
        return getattr(exc, "code", None) != "insufficient_quota"  # no amount of waiting fixes that
    if isinstance(exc, openai.APIStatusError):
        return exc.status_code >= 500
    return False


async def call_with_retry(call: Callable[[], Awaitable[T]], *, what: str,
                          sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> T:
    """Run ``call``; on a transient error retry at most MAX_RETRIES times (1 s, 2 s)."""
    for attempt in range(MAX_RETRIES + 1):
        try:
            return await call()
        except LiveLLMDisabled:
            raise
        except Exception as exc:
            if not is_transient(exc) or attempt == MAX_RETRIES:
                tries = f" after {attempt + 1} attempts" if attempt else ""
                raise LLMCallFailed(f"The AI model call ({what}) failed{tries}: {type(exc).__name__}.") from exc
            delay = BACKOFF_SECONDS * 2 ** attempt
            log.warning("%s: transient %s, retrying in %.0f s", what, type(exc).__name__, delay)
            await sleep(delay)
    raise AssertionError("unreachable")  # pragma: no cover
