"""The ALLOW_LIVE_LLM kill switch and the retry policy. Nothing here can reach OpenAI: the switch is
never "true" in tests (conftest removes it), and the retry tests use plain callables."""

import asyncio

import httpx2
import openai
import pytest
from langchain_core.messages import HumanMessage

from app.agent.llm import GuardedChatOpenAI, LiveLLMDisabled, LLMCallFailed, call_with_retry, make_chat_model


@pytest.mark.parametrize("value", [None, "", "false", "TRUE", "True", "1", "yes"])
def test_live_model_cannot_be_constructed_unless_the_switch_is_exactly_true(monkeypatch, value):
    if value is not None:
        monkeypatch.setenv("ALLOW_LIVE_LLM", value)
    with pytest.raises(LiveLLMDisabled, match="ALLOW_LIVE_LLM=true"):
        GuardedChatOpenAI(model="any-model", api_key="sk-not-a-real-key")
    with pytest.raises(LiveLLMDisabled):
        make_chat_model("agent", 500)


def test_every_request_path_checks_the_switch_again():
    """Even a model built around the constructor refuses before any request is made."""
    model = GuardedChatOpenAI.model_construct(model_name="any-model")
    with pytest.raises(LiveLLMDisabled):
        asyncio.run(model._agenerate([HumanMessage("hi")]))
    with pytest.raises(LiveLLMDisabled):
        model._generate([HumanMessage("hi")])

    async def first_chunk():
        async for _ in model._astream([HumanMessage("hi")]):
            break

    with pytest.raises(LiveLLMDisabled):
        asyncio.run(first_chunk())


def _status(cls, code: int, body=None):
    request = httpx2.Request("POST", "https://api.invalid/v1/chat/completions")
    return cls("error", response=httpx2.Response(code, request=request), body=body)


def _timeout():
    return openai.APITimeoutError(request=httpx2.Request("POST", "https://api.invalid/v1/chat/completions"))


def attempts(errors: list[Exception]) -> tuple[int, list[float], Exception | None]:
    calls, sleeps = [], []

    async def call():
        calls.append(1)
        if errors:
            raise errors.pop(0)
        return "ok"

    async def sleep(seconds):
        sleeps.append(seconds)

    try:
        asyncio.run(call_with_retry(call, what="test", sleep=sleep))
        return len(calls), sleeps, None
    except Exception as exc:
        return len(calls), sleeps, exc


@pytest.mark.parametrize("make", [
    _timeout,
    lambda: _status(openai.RateLimitError, 429),
    lambda: _status(openai.InternalServerError, 500),
    lambda: _status(openai.APIStatusError, 503),
])
def test_transient_errors_retry_twice_with_backoff(make):
    n, sleeps, exc = attempts([make(), make()])
    assert (n, sleeps, exc) == (3, [1.0, 2.0], None)
    n, sleeps, exc = attempts([make(), make(), make()])
    assert n == 3 and isinstance(exc, LLMCallFailed) and "after 3 attempts" in str(exc)


@pytest.mark.parametrize("make", [
    lambda: _status(openai.BadRequestError, 400),
    lambda: _status(openai.AuthenticationError, 401),
    lambda: _status(openai.PermissionDeniedError, 403),
    lambda: _status(openai.NotFoundError, 404),
    lambda: _status(openai.UnprocessableEntityError, 422),
    lambda: _status(openai.RateLimitError, 429, body={"code": "insufficient_quota"}),
])
def test_other_errors_fail_at_once(make):
    n, sleeps, exc = attempts([make()])
    assert n == 1 and sleeps == [] and isinstance(exc, LLMCallFailed)
