"""Token budget and abuse limits, enforced in code. Every limit comes from an env var (defaults below).

- BEFORE every LLM call: estimate its cost (prompt chars / 4 + its max output tokens). If that would
  pass the per-investigation token budget, the call limit or today's global total, the call is not
  made (see check_call()).
- AFTER every LLM call: the real usage from the response metadata goes into llm_usage (usage_from()),
  reasoning tokens separately. OpenAI counts the hidden reasoning tokens in the output tokens, so they are
  already inside every total and every limit; reasoning_tokens says how much of the output was reasoning.
- Output caps are sized for a reasoning model: reasoning and the visible answer share one cap, so a cap that
  only fits the answer can end a call with reasoning and no text (output_limit_note() says so).
- POST /investigations: per-client limits (per hour, per day), today's global total, and at most N
  investigations running at once (admission in app/main.py).
- The action stage: the diagnosis keeps FIX_STAGE_RESERVE_TOKENS back for the fix (generate_fix, one
  regeneration, one retry); approving an action is capped per UTC day globally and per client per 24 h.
"""

import hashlib
from dataclasses import dataclass, fields, replace
from typing import Any

from fastapi import Request

from app.config import ConfigError, Settings


@dataclass(frozen=True)
class BudgetLimits:
    max_tokens_per_investigation: int = 60_000
    max_llm_calls_per_investigation: int = 10
    max_tool_calls_per_investigation: int = 10
    daily_token_limit: int = 500_000
    # Output caps include the hidden reasoning tokens (see the module docstring).
    max_output_tokens_agent_step: int = 1_000
    max_output_tokens_diagnose: int = 2_500
    max_output_tokens_summary: int = 1_500  # the overall summary + the plain "In simple terms" lines
    rate_limit_per_hour: int = 5
    rate_limit_per_day: int = 15
    max_concurrent_investigations: int = 2
    fix_stage_reserve_tokens: int = 20_000  # the diagnosis may use at most the rest
    max_output_tokens_fix: int = 2_000
    max_actions_per_day: int = 10  # executed (approved) actions per UTC day, all clients together
    max_actions_per_ip_per_day: int = 3  # per client address, last 24 h

    @classmethod
    def from_settings(cls, settings: Settings) -> "BudgetLimits":
        values = {}
        for f in fields(cls):
            raw = getattr(settings, f.name)
            if raw is None:
                continue
            try:
                value = int(raw)
            except ValueError:
                raise ConfigError(f"{f.name.upper()} must be a whole number.") from None
            if value < 0:
                raise ConfigError(f"{f.name.upper()} must not be negative.")
            values[f.name] = value
        return cls(**values)


@dataclass(frozen=True)
class Prices:
    """USD per 1M tokens. None when not configured: no cost estimate then."""
    input: float
    cached_input: float
    output: float

    @classmethod
    def from_settings(cls, settings: Settings) -> "Prices | None":
        raw = (settings.openai_price_input_per_1m, settings.openai_price_cached_input_per_1m,
               settings.openai_price_output_per_1m)
        if any(v is None for v in raw):
            return None
        try:
            return cls(*(float(v) for v in raw))
        except ValueError:
            raise ConfigError("OPENAI_PRICE_*_PER_1M must be numbers (USD per 1M tokens).") from None


# The fix stage's LLM calls on top of the per-investigation call limit (which bounds the diagnosis):
# 2 attempts x (1 generation + 1 regeneration) + the final summary.
FIX_STAGE_MAX_LLM_CALLS = 5


def fix_stage_limits(limits: "BudgetLimits") -> "BudgetLimits":
    """Limits for calls after the diagnosis: the whole token budget (the reserve is theirs) and a few more calls."""
    return replace(limits, max_llm_calls_per_investigation=limits.max_llm_calls_per_investigation
                   + FIX_STAGE_MAX_LLM_CALLS)


def empty_usage() -> dict[str, Any]:
    return {"llm_calls": 0, "tool_calls": 0, "verifier_tool_calls": 0, "input_tokens": 0,
            "cached_input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0}


def estimate_tokens(prompt_chars: int, max_output_tokens: int) -> int:
    """Cost estimate of one call: prompt chars / 4 + its max output tokens."""
    return prompt_chars // 4 + max_output_tokens


def tokens_used(usage: dict) -> int:
    return usage["input_tokens"] + usage["output_tokens"]


def check_call(usage: dict, estimate: int, daily_used: int, limits: BudgetLimits,
               reserve_tokens: int = 0, reserve_calls: int = 0) -> str | None:
    """None if the call may go ahead, else the reason it may not.

    ``reserve_*`` keep room for calls that must still follow (the agent loop leaves room for the
    diagnosis and the summary, so running out ends the loop instead of losing the diagnosis).
    """
    if usage["llm_calls"] + 1 + reserve_calls > limits.max_llm_calls_per_investigation:
        return (f"LLM call limit reached ({usage['llm_calls']} of "
                f"{limits.max_llm_calls_per_investigation} per investigation).")
    if tokens_used(usage) + estimate + reserve_tokens > limits.max_tokens_per_investigation:
        return (f"Token budget: this call (~{estimate} tokens) would take the investigation past "
                f"{limits.max_tokens_per_investigation} tokens ({tokens_used(usage)} used).")
    if daily_used + estimate > limits.daily_token_limit:
        return f"Daily demo budget: today's {limits.daily_token_limit} tokens are (nearly) used up."
    return None


def reasoning_tokens_of(message: Any) -> int:
    """Hidden reasoning tokens of one response (usage_metadata.output_token_details.reasoning; both the Chat
    Completions and the Responses API land there in langchain-openai). 0 if not reported."""
    meta = getattr(message, "usage_metadata", None) or {}
    return int((meta.get("output_token_details") or {}).get("reasoning") or 0)


def usage_from(message: Any, prompt_chars: int, output_chars: int) -> tuple[int, int, int, int]:
    """(input, cached input, output, reasoning) tokens from a response's usage_metadata (estimate if
    missing). Output includes reasoning."""
    meta = getattr(message, "usage_metadata", None) or {}
    if not meta:
        return prompt_chars // 4, 0, output_chars // 4, 0
    cached = (meta.get("input_token_details") or {}).get("cache_read") or 0
    return (int(meta.get("input_tokens") or 0), int(cached), int(meta.get("output_tokens") or 0),
            reasoning_tokens_of(message))


def add_usage(usage: dict, input_tokens: int, cached: int, output_tokens: int, reasoning: int = 0) -> dict:
    return {**usage, "llm_calls": usage["llm_calls"] + 1, "input_tokens": usage["input_tokens"] + input_tokens,
            "cached_input_tokens": usage["cached_input_tokens"] + cached,
            "output_tokens": usage["output_tokens"] + output_tokens,
            "reasoning_tokens": usage.get("reasoning_tokens", 0) + reasoning}


def hit_output_limit(message: Any) -> bool:
    """True when the output cap ended the answer: finish_reason "length" (Chat Completions), or the
    Responses API's incomplete/max_output_tokens, which langchain-openai normalizes to "length"."""
    meta = getattr(message, "response_metadata", None) or {}
    return "length" in (meta.get("normalized_finish_reason"), meta.get("finish_reason"))


def output_limit_note(what: str, setting: str, cap: int, message: Any, text: str) -> str | None:
    """The note for a call the output cap ended, else None. An empty answer means the hidden reasoning
    took the whole cap, and the note says so in those words."""
    if message is None or not hit_output_limit(message):
        return None
    reasoning = reasoning_tokens_of(message)
    of_them = f", {reasoning} of them reasoning" if reasoning else ""
    if not text.strip() and not getattr(message, "tool_calls", None):
        return (f"The AI's {what} came back empty: reasoning used the whole output budget ({setting} = {cap} "
                f"tokens{of_them}).")
    return f"The AI's {what} hit the output limit ({setting} = {cap} tokens{of_them}) and was cut off."


def estimated_cost_usd(usage: dict, prices: Prices | None) -> float | None:
    if prices is None:
        return None
    uncached = usage["input_tokens"] - usage["cached_input_tokens"]
    cost = (uncached * prices.input + usage["cached_input_tokens"] * prices.cached_input
            + usage["output_tokens"] * prices.output) / 1_000_000
    return round(cost, 4)


# ---------------------------------------------------------------- clients

def client_ip(request: Request) -> str:
    """The caller's IP behind Render's proxy.

    Render puts Cloudflare in front of services, which sets True-Client-IP; Render's proxy appends
    to X-Forwarded-For, whose first entry is the original client. Falls back to the socket peer.
    A client that sends its own X-Forwarded-For can choose that first entry, so these limits stop
    casual overuse, not a determined attacker.
    """
    true_ip = request.headers.get("true-client-ip", "").strip()
    if true_ip:
        return true_ip
    forwarded = request.headers.get("x-forwarded-for", "")
    first = forwarded.split(",")[0].strip()
    if first:
        return first
    return request.client.host if request.client else "unknown"


def ip_hash(ip: str) -> str:
    """Only a hash of the IP is stored: the limits need equality, not the address."""
    return hashlib.sha256(f"ci-investigator:{ip}".encode()).hexdigest()


RATE_LIMIT_HOUR_MESSAGE = ("Rate limit: at most {n} new investigations per hour from one address. "
                           "Try again later.")
RATE_LIMIT_DAY_MESSAGE = "Rate limit: at most {n} new investigations per day from one address. Try again tomorrow."
DAILY_BUDGET_MESSAGE = "Daily demo budget reached — try again tomorrow."
BUSY_MESSAGE = "The investigator is busy ({n} investigations running) — try again in a minute."
ACTIONS_DAY_MESSAGE = ("Action limit: at most {n} approved actions per day (UTC) across all users of this demo. "
                       "Nothing was executed; try again tomorrow.")
ACTIONS_IP_MESSAGE = ("Action limit: at most {n} approved actions per day from one address. "
                      "Nothing was executed; try again tomorrow.")
