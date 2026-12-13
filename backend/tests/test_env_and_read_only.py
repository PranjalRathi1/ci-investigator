"""Environment failures on a branch with no green run (default-branch fallback, the dependency pin), read-only
repositories (a suggested patch that `git apply` accepts) and regressions outside Python (no patch).
FakeLLM + FakeGitHub: nothing reaches OpenAI or GitHub."""

import shutil
import subprocess
import uuid

import pytest

from app.actions import policy
from app.github.log_extract import cut_line
from tests.agent_harness import (
    DEMO_PRICING,
    ENV_JOB_SUBJECT,
    ENV_RUN_URL,
    ENV_SHA,
    PIP_ERROR,
    Harness,
    demo_agent_steps,
    demo_diagnosis,
    demo_fix,
    demo_history_github,
    demo_sha,
    env_failure_diagnosis,
    env_failure_github,
    run,
)
from tests.fake_llm import FakeScript
from tests.test_actions import outcome, payload, until_approval


def env_investigation(store, mode: str = "actionable") -> tuple[Harness, uuid.UUID]:
    h = Harness(env_failure_github(), FakeScript([], env_failure_diagnosis()))

    async def scenario():
        async with h.serving():
            return await h.investigate(store, run_url=ENV_RUN_URL, mode=mode)
    return h, run(scenario())


# ---------------------------------------------------------------- E: environment failures

def test_pip_version_list_keeps_the_latest_versions_when_cut():
    line, was_cut = cut_line(PIP_ERROR)
    assert len(PIP_ERROR) > 300 and not was_cut and len(line) <= 300
    assert line.endswith("9.0.0, 9.1.0, 9.2.0)") and "(from versions: 2.0.0, 2.0.1, …," in line


@pytest.mark.parametrize("mode", ["actionable", "read_only"])
def test_env_failure_names_the_pin_the_commit_and_the_latest_version_and_offers_no_fix(store, mode):
    h, inv_id = env_investigation(store, mode)
    report = payload(store, inv_id, "report")
    (finding,) = report["findings"]
    assert (finding["test_id"], finding["classification"]) == (ENV_JOB_SUBJECT, "environment")
    setup = finding["setup_fix"]
    direct = "Change the pytest pin in requirements.txt to a version that exists (latest: 9.2.0)."
    assert setup["recommendation"] == direct
    # the recommended action and the plain "What to do" tell the user exactly that, not "explain the problem"
    assert finding["recommended_action"] == direct and finding["plain_summary"]["what_to_do"] == direct
    assert (setup["file"], setup["line"], setup["commit_sha"], setup["commit_title"]) == (
        "requirements.txt", "pytest==99.0.0", ENV_SHA, "build: bump pytest")
    assert (setup["package"], setup["requested"], setup["latest"]) == ("pytest", "==99.0.0", "9.2.0")
    assert setup["compared_with"] == "compared with main (this branch has no passing run)"
    checks = {c["rule"]: c for c in finding["rule_checks"]}
    assert checks["environment.dependency_file_changed"]["detail"] == (
        "requirements.txt changed (compared with main (this branch has no passing run)): +pytest==99.0.0 in eeeeeee "
        "(build: bump pytest)")
    assert checks["environment.pip_version_not_found"]["detail"] == (
        "pip found no pytest==99.0.0; the latest available is 9.2.0")
    # the plain progress line gets the numbers it needs from the event, not from the (cut) payload text
    (compared,) = [p for p in store.payloads(inv_id, "tool_result") if p["tool"] == "compare_commits"]
    assert compared["facts"] == {"green_run": False, "commits": 1, "base_branch": "main",
                                 "compared_with": "compared with main (this branch has no passing run)"}
    # a recommendation only: environment failures never get an automatic fix
    proposed = payload(store, inv_id, "actions_proposed")
    assert proposed["kind"] is None and direct in " ".join(proposed["human_check"])
    assert "fix_generated" not in store.types(inv_id) and "approval_requested" not in store.types(inv_id)
    assert h.fake.writes == [] and outcome(store, inv_id)["outcome"] == "handed_over"
    # the summary call gets the recommendation as a fact, so plain text may quote its values
    summary_input = [p for p, c in zip(h.script.prompts, h.script.calls) if c["role"] == "summary"][0][-1].content
    assert direct in summary_input and "explain the setup problem" not in summary_input


def test_compare_commits_falls_back_to_the_default_branch_only_without_a_green_run(store):
    h, inv_id = env_investigation(store)
    compares = [r for r in store.payloads(inv_id, "tool_result") if r.get("tool") == "compare_commits"]
    assert compares and "compared with main (this branch has no passing run)" in compares[0]["payload"]
    data = h.tool_cache.entries
    (key,) = [k for k in data if ":compare_commits:" in k]
    assert h.tool_cache.ttls[key] == 600  # the default branch moves: not cached forever
    assert '"last_green_run": null' in data[key] and '"window"' not in data[key]  # never counted as a green run


def test_without_a_dependency_change_the_pip_error_alone_still_names_the_values(store):
    fake = env_failure_github()
    fake.compares.clear()  # the default branch can't be compared
    h = Harness(fake, FakeScript([], env_failure_diagnosis()))

    async def scenario():
        async with h.serving():
            return await h.investigate(store, run_url=ENV_RUN_URL)
    inv_id = run(scenario())
    (finding,) = payload(store, inv_id, "report")["findings"]
    assert finding["setup_fix"]["recommendation"] == ("Change the pytest pin (pytest==99.0.0) to a version that "
                                                      "exists (latest: 9.2.0).")
    assert finding["setup_fix"]["file"] is None and finding["setup_fix"]["commit_sha"] is None


# ---------------------------------------------------------------- C: read-only repositories

@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_read_only_suggested_patch_applies_with_git_apply(store, tmp_path):
    h = Harness(demo_history_github(), FakeScript(demo_agent_steps(), demo_diagnosis(), fixes=[demo_fix()]))
    inv_id = until_approval(store, h, mode="read_only")
    fix = payload(store, inv_id, "fix_generated")
    assert fix["ok"] is True and fix["suggested_only"] is True
    assert outcome(store, inv_id)["outcome"] == "suggested_patch" and h.fake.writes == []

    original = h.fake.files[("shop/pricing.py", demo_sha(18))]  # the file at the branch head
    (tmp_path / "shop").mkdir()
    (tmp_path / "shop" / "pricing.py").write_bytes(original.encode())
    (tmp_path / "ci-fix.patch").write_bytes(fix["diff"].encode())  # exactly what "Download .patch" saves
    git = ["git", "-c", "core.autocrlf=false"]  # keep the file's own line endings whatever the user's git config
    check = subprocess.run([*git, "apply", "--check", "ci-fix.patch"], cwd=tmp_path, capture_output=True, text=True)
    assert check.returncode == 0, check.stderr
    subprocess.run([*git, "apply", "ci-fix.patch"], cwd=tmp_path, check=True)
    assert (tmp_path / "shop" / "pricing.py").read_bytes().decode() == DEMO_PRICING


def test_a_regression_outside_python_gets_an_explanation_and_no_patch():
    findings = [{"test_id": "web/cart.test.js::total", "classification": "regression", "confidence": "medium",
                 "suspected_file": "web/cart.js", "rule_checks": []}]
    for mode in ("actionable", "read_only"):
        plan = policy.propose(findings, mode)
        assert plan["kind"] is None and plan["no_patch"] == ["web/cart.test.js::total"]
        assert policy.NO_PATCH_FOR_LANGUAGE in plan["why"]
        assert plan["human_check"] and "web/cart.js" in plan["human_check"][0]
    python = policy.propose([{**findings[0], "suspected_file": "shop/cart.py"}], "actionable")
    assert python["kind"] == "fix_pr" and python["no_patch"] == []
