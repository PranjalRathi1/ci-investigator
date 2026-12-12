"""FakeLLM: a scripted chat model for tests and local fake-environment checks. No network, ever.

One FakeScript drives every role (agent / diagnose / summary / fix) through
``script.factory(role, max_tokens, reasoning_effort=None)``, which has the same signature as
app.agent.llm.make_chat_model. Every call is recorded in ``script.calls`` (with the model's cap and the
reasoning effort it was built with); usage metadata mimics OpenAI's (input, output, cached input and
reasoning tokens; reasoning is part of output, as in OpenAI's usage).
"""

import json
from collections.abc import Callable
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.runnables import RunnableLambda
from pydantic import ConfigDict

ToolStep = list[tuple[str, dict]]


class FakeScript:
    def __init__(self, agent_steps: list[ToolStep] | None = None,
                 diagnosis: list[dict] | Callable[[list], list[dict]] | None = None,
                 summary: str = "Fake summary: see the findings below.",
                 errors: list[Exception] | None = None,
                 fixes: list[dict | Callable[[list], dict]] | None = None):
        self.agent_steps = list(agent_steps or [])  # consumed in order; then the agent answers with text
        self._initial_steps = list(self.agent_steps)  # and the next investigation starts the script again
        self.diagnosis = diagnosis or []
        self.summary = summary
        self.summary_finish: str | None = None  # e.g. "length": the stream's finish reason
        # Scripted summary answers, one per summary call, before ``summary``: (text, finish reason, reasoning
        # tokens). ("", "length", 1500) is a reasoning model whose hidden reasoning used the whole cap.
        self.summary_answers: list[tuple[str, str | None, int]] = []
        self.errors = list(errors or [])  # raised one per call, before answering
        # generate_fix answers, used in order and then from the start again; none scripted: an empty (invalid) fix
        self.fixes = list(fixes or [])
        self._fix_calls = 0
        self.calls: list[dict] = []
        self.prompts: list[list] = []
        self._last_input = 0

    def factory(self, role: str, max_tokens: int, reasoning_effort: str | None = None) -> "FakeLLM":
        return FakeLLM(script=self, role=role, max_tokens=max_tokens, reasoning_effort=reasoning_effort)

    def roles(self) -> list[str]:
        return [c["role"] for c in self.calls]

    def _record(self, role: str, messages: list, max_tokens: int, reasoning_effort: str | None = None) -> dict:
        chars = sum(len(m.content) if isinstance(m.content, str) else len(json.dumps(m.content)) for m in messages)
        inp = chars // 4 + 50
        cached = (min(self._last_input, inp) // 128) * 128 if role in ("agent", "diagnose") else 0
        self._last_input = inp if role in ("agent", "diagnose") else self._last_input
        self.calls.append({"role": role, "prompt_chars": chars, "max_tokens": max_tokens,
                           "reasoning_effort": reasoning_effort})
        self.prompts.append(list(messages))  # what the model was sent
        if self.errors and (error := self.errors.pop(0)) is not None:  # None: this call answers normally
            raise error
        return {"input_tokens": inp, "cached": cached}

    def next_fix(self, messages: list) -> dict:
        if not self.fixes:
            return {"edits": [], "rationale": "No fix scripted.", "risk_notes": "None."}
        fix = self.fixes[self._fix_calls % len(self.fixes)]
        self._fix_calls += 1
        return fix(messages) if callable(fix) else fix

    @staticmethod
    def usage(record: dict, output: str, reasoning: int = 0) -> dict:
        out = (len(output) // 4 + 5 if output else 0) + reasoning
        meta = {"input_tokens": record["input_tokens"], "output_tokens": out,
                "total_tokens": record["input_tokens"] + out,
                "input_token_details": {"cache_read": record["cached"]}}
        if reasoning:
            meta["output_token_details"] = {"reasoning": reasoning}
        return meta


class FakeLLM(BaseChatModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)
    script: Any
    role: str = "agent"
    max_tokens: int = 0
    reasoning_effort: str | None = None  # None: the role's own setting

    @property
    def _llm_type(self) -> str:
        return "fake-llm"

    def bind_tools(self, tools: list, **kwargs: Any):
        return self.bind(tools=[getattr(t, "name", str(t)) for t in tools])

    def _generate(self, *args: Any, **kwargs: Any) -> ChatResult:  # pragma: no cover - async only
        raise NotImplementedError("FakeLLM is async-only")

    async def _agenerate(self, messages: list, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> ChatResult:
        record = self.script._record(self.role, messages, self.max_tokens, self.reasoning_effort)
        steps = self.script.agent_steps
        if steps:
            step = steps.pop(0)
            n = len(self.script.calls)
            calls = [{"name": name, "args": args, "id": f"call_{n}_{i}", "type": "tool_call"}
                     for i, (name, args) in enumerate(step)]
            message = AIMessage(content="", tool_calls=calls)
            output = json.dumps(calls)
        else:
            message = AIMessage(content="I have enough evidence.")
            output = message.content
            self.script.agent_steps = list(self.script._initial_steps)
        message.usage_metadata = FakeScript.usage(record, output)
        return ChatResult(generations=[ChatGeneration(message=message)])

    def with_structured_output(self, schema: Any, *, include_raw: bool = False, **kwargs: Any):
        async def run(messages: list) -> Any:
            role = "fix" if self.role == "fix" else "diagnose"
            record = self.script._record(role, messages, self.max_tokens, self.reasoning_effort)
            if role == "fix":
                answer = self.script.next_fix(messages)
            else:
                tests = self.script.diagnosis(messages) if callable(self.script.diagnosis) else self.script.diagnosis
                answer = {"tests": tests}
            content = json.dumps(answer)
            raw = AIMessage(content=content, usage_metadata=FakeScript.usage(record, content))
            parsed = schema.model_validate(answer)
            return {"raw": raw, "parsed": parsed, "parsing_error": None} if include_raw else parsed

        return RunnableLambda(run)

    async def _astream(self, messages: list, stop: Any = None, run_manager: Any = None, **kwargs: Any):
        record = self.script._record(self.role, messages, self.max_tokens, self.reasoning_effort)
        if self.script.summary_answers:
            text, finish_reason, reasoning = self.script.summary_answers.pop(0)
        else:
            text, finish_reason, reasoning = self.script.summary, self.script.summary_finish, 0
        words = text.split(" ") if text else []
        for i, word in enumerate(words):
            yield ChatGenerationChunk(message=AIMessageChunk(content=word + (" " if i < len(words) - 1 else "")))
        finish = {"finish_reason": finish_reason} if finish_reason else {}
        yield ChatGenerationChunk(message=AIMessageChunk(content="", response_metadata=finish,
                                                         usage_metadata=FakeScript.usage(record, text, reasoning)))
