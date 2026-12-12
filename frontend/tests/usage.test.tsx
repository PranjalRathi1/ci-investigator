// The usage line shows the model's hidden reasoning tokens separately (they are already inside the total).

import assert from "node:assert/strict";
import { test } from "node:test";

import { deriveFindings, usageLine, type InvestigationEvent } from "@/lib/events";

const base = { llmCalls: 6, toolCalls: 3, inputTokens: 9000, cachedInputTokens: 0, outputTokens: 2400, costUsd: null };

test("reasoning tokens are shown next to the total when the model reported some", () => {
  assert.equal(usageLine({ ...base, reasoningTokens: 1500 }), "6 AI calls · 3 tool calls · ~11,400 tokens (~1,500 reasoning)");
  assert.equal(usageLine({ ...base, reasoningTokens: 0 }), "6 AI calls · 3 tool calls · ~11,400 tokens");
});

test("the report's usage.reasoning_tokens reaches the Findings panel; an older report without it reads as 0", () => {
  const report = (usage: Record<string, unknown>): InvestigationEvent[] => [
    { seq: 1, type: "diagnosis_report", createdAt: "2026-12-13T10:00:00Z",
      payload: { summary: "s", findings: [], notes: [], usage: { llm_calls: 1, tool_calls: 0, input_tokens: 10,
                 cached_input_tokens: 0, output_tokens: 700, ...usage } } },
  ];
  assert.equal(deriveFindings(report({ reasoning_tokens: 600 })).report?.usage.reasoningTokens, 600);
  assert.equal(deriveFindings(report({})).report?.usage.reasoningTokens, 0);
});
