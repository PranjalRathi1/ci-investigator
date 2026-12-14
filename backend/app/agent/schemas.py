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


# ---------------------------------------------------------------- the fix (OpenAI strict JSON schema)

RATIONALE_MAX_WORDS = 80
RISK_NOTES_MAX_WORDS = 50


class FixEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(description="Repository path of an existing source file (never a test or workflow file).")
    old_snippet: str = Field(description="Text copied EXACTLY from the current file; it must occur exactly once.")
    new_snippet: str = Field(description="The replacement text.")


class FixProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    edits: list[FixEdit]
    rationale: str = Field(description="At most 80 words: why this change fixes the failing test.")
    risk_notes: str = Field(description="At most 50 words: what else this change could affect.")

    @field_validator("rationale")
    @classmethod
    def _cap_rationale(cls, value: str) -> str:
        return cap_words(value, RATIONALE_MAX_WORDS)

    @field_validator("risk_notes")
    @classmethod
    def _cap_risks(cls, value: str) -> str:
        return cap_words(value, RISK_NOTES_MAX_WORDS)


# ---------------------------------------------------------------- report

class RuleCheck(BaseModel):
    rule: str
    passed: bool
    detail: str


class PlainSummary(BaseModel):
    """'In simple terms' for one failing test: the model's text if it passed the consistency check
    (app/agent/plain.py), else the classification's template."""
    what_broke: str
    what_to_do: str
    source: Literal["llm", "template"]


class SetupFix(BaseModel):
    """For an environment failure: what in the setup broke, from the log and the diff only (never guessed).
    Always a recommendation: environment failures get no automatic fix."""
    file: str | None = None  # the dependency file that changed (requirements*.txt, pyproject.toml, …)
    line: str | None = None  # the line added to it
    commit_sha: str | None = None
    commit_title: str | None = None
    compared_with: str | None = None  # e.g. "compared with main (this branch has no passing run)"
    package: str | None = None  # from pip's "Could not find a version" error
    requested: str | None = None  # e.g. "==99.0.0"
    latest: str | None = None  # the latest version listed in that same error line
    recommendation: str


class DependencyDrift(BaseModel):
    """For an environment failure raised inside an installed package while no project code linked to the test
    changed (rules: environment.installed_package_error). From the traceback paths only; a recommendation."""
    package: str  # the package (or standard-library module) that raised, e.g. "cryptography"
    via: str | None = None  # the installed package that called it, e.g. "trustme"
    stdlib: bool = False  # raised inside Python's standard library
    recommendation: str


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
    plain_summary: PlainSummary | None = None
    setup_fix: SetupFix | None = None  # environment only
    dependency_drift: DependencyDrift | None = None  # environment only


class Usage(BaseModel):
    llm_calls: int
    tool_calls: int
    verifier_tool_calls: int
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    reasoning_tokens: int = 0  # part of output_tokens: the model's hidden reasoning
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
    # The action stage (absent in the diagnosis_report event): what was proposed and done, and what CI said.
    # The outcome comes ONLY from verification results, never from LLM text.
    actions: list[dict] = []
    verified_outcome: dict | None = None
    plain_outcome: str | None = None  # one plain sentence, built only from the verification result
