"""Structured LLM output (the diagnosis) and the final report."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Classification = Literal["regression", "flaky", "suspected_flaky", "environment", "insufficient_evidence"]
Confidence = Literal["high", "medium", "low"]
TOOL_NAMES = ("get_failed_run_summary", "get_log_excerpt", "compare_commits", "get_file_snippet",
              "get_test_history")
EXPLANATION_MAX_WORDS = 80
ALTERNATIVE_MAX_WORDS = 25
MAX_ALTERNATIVES = 2


def cap_words(value: str, limit: int) -> str:
    words = value.split()
    return value if len(words) <= limit else " ".join(words[:limit]) + " …"


# ---------------------------------------------------------------- diagnosis (OpenAI strict JSON schema)
# Every field is required (nullable where it may be empty): OpenAI's strict mode needs that.

class LineRange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start: int
    end: int


class AlternativeConsidered(BaseModel):
    model_config = ConfigDict(extra="forbid")
    classification: Classification
    why_rejected: str = Field(description="At most 25 words, based on the evidence.")

    @field_validator("why_rejected")
    @classmethod
    def _cap_words(cls, value: str) -> str:
        return cap_words(value, ALTERNATIVE_MAX_WORDS)


class TestDiagnosis(BaseModel):
    __test__ = False  # not a pytest class
    model_config = ConfigDict(extra="forbid")

    test_id: str
    proposed_classification: Classification
    suspected_commit_sha: str | None
    suspected_file: str | None
    suspected_lines: LineRange | None
    explanation: str = Field(description="At most 80 words.")
    evidence_used: list[str] = Field(description="Names of the tools whose results support this.")
    # No maxItems in the schema (OpenAI's strict mode); the cap of 2 is applied below.
    alternatives_considered: list[AlternativeConsidered] = Field(
        description="At most 2 other classifications you considered for this test, each with why it was rejected.")

    @field_validator("explanation")
    @classmethod
    def _cap_words(cls, value: str) -> str:
        return cap_words(value, EXPLANATION_MAX_WORDS)

    @field_validator("evidence_used")
    @classmethod
    def _known_tools(cls, value: list[str]) -> list[str]:
        return [name for name in dict.fromkeys(value) if name in TOOL_NAMES]

    @model_validator(mode="after")
    def _real_alternatives(self) -> "TestDiagnosis":
        """At most 2, each a different class from the proposal and from each other."""
        seen = {self.proposed_classification}
        kept = []
        for alt in self.alternatives_considered:
            if alt.classification not in seen and len(kept) < MAX_ALTERNATIVES:
                seen.add(alt.classification)
                kept.append(alt)
        self.alternatives_considered = kept
        return self


class Diagnosis(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tests: list[TestDiagnosis]


# ---------------------------------------------------------------- report

class RuleCheck(BaseModel):
    rule: str
    passed: bool
    detail: str


class Finding(BaseModel):
    test_id: str
    kind: Literal["test", "job"]
    job_name: str | None = None
    proposed_classification: Classification | None
    classification: Classification
    confidence: Confidence | None
    suspected_commit_sha: str | None = None
    suspected_commit_url: str | None = None
    suspected_file: str | None = None
    suspected_lines: LineRange | None = None
    suspected_file_url: str | None = None
    rule_checks: list[RuleCheck]
    recommended_action: str
    explanation: str
    alternatives_considered: list[AlternativeConsidered] = []  # from the AI's diagnosis
    adjusted_reason: str | None = None  # "Adjusted by evidence rules because …"
    fetched_by_verifier: list[str] = []


class Usage(BaseModel):
    llm_calls: int
    tool_calls: int
    verifier_tool_calls: int
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    estimated_cost_usd: float | None
    budget_limited: bool
    budget_reason: str | None = None


class Report(BaseModel):
    owner: str
    repo: str
    run_id: int
    run_attempt: int
    head_sha: str
    findings: list[Finding]
    summary: str
    summary_source: Literal["llm", "template"]
    budget_limited: bool
    budget_reason: str | None = None
    usage: Usage
    agent_version: str
    model: str
    notes: list[str] = []  # e.g. why the agent stopped early, why the summary is a template
