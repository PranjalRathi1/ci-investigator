"""Shared setup for agent tests: the "run #18" scenario in a FakeGitHub, our real MCP server served
in process (ASGI, no network) and reached through langchain-mcp-adapters, and AgentDeps with a FakeLLM.

Run #18 contains a regression and a flaky failure at the same time:
- tests/test_cart.py::test_cart_total broke when shop/cart.py changed after the last green run;
- tests/test_notifications.py::test_order_confirmation_is_delivered failed and passed on one commit.

demo_history_github() is a second, longer scenario shaped like the real ci-investigator-demo history
(runs #1..#18): an import chain test_cart.py → shop/cart.py → shop/pricing.py, an earlier regression
that was reverted, and a flaky test that also failed in run #7, whose commit only reworded the
docstring of the module it imports (behaviour-neutral, so that failure is not explained by it).
"""

import asyncio
import uuid
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI
from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_mcp_adapters.tools import load_mcp_tools
from langgraph.checkpoint.memory import InMemorySaver

from app.agent.budget import BudgetLimits
from app.agent.graph import AgentDeps
from app.agent.runner import resume_investigation, run_investigation
from app.mcp_server.log_cache import LogCache
from app.mcp_server.server import create_mcp_server, mount_mcp
from app.mcp_server.tool_cache import MemoryToolCache
from tests.fake_github import (
    OWNER,
    REPO,
    FakeGitHub,
    make_job,
    make_run,
    pytest_log,
    setup_failure_log,
    stamp,
)

TOKEN = "test-mcp-token"
CART = "tests/test_cart.py::test_cart_total"
NOTIFY = "tests/test_notifications.py::test_order_confirmation_is_delivered"
SHA0, SHA1, SHA2, SHA3 = "0" * 40, "1" * 40, "2" * 40, "3" * 40  # green, green, green after a rerun, #18
RUN_OLD, RUN_GREEN, RUN_RERUN, RUN_18 = 100, 101, 102, 118
RUN_URL = f"https://github.com/{OWNER}/{REPO}/actions/runs/{RUN_18}"
TEST_CART_FILE = "from shop.cart import Cart\n\n\ndef test_cart_total():\n    assert Cart([10, 5]).total() == 15\n"
TEST_NOTIFY_FILE = ("from shop.notifications import send_order_confirmation\n\n\n"
                    "def test_order_confirmation_is_delivered():\n    assert send_order_confirmation(1001) is True\n")
NOTIFY_FILE = "import random\n\n\ndef send_order_confirmation(order_id):\n    return random.random() > 0.3\n"
CART_FILE = "class Cart:\n    def total(self):\n        return round(sum(self.items) - 1)\n"
CART_FILE_GREEN = "class Cart:\n    def total(self):\n        return sum(self.items)\n"  # at the last green run


def run18_github() -> FakeGitHub:
    fake = FakeGitHub()
    fake.add_run(make_run(RUN_OLD, SHA0, "success", -10, title="Initial shop"), [make_job(1000, "success")])
    fake.add_run(make_run(RUN_GREEN, SHA1, "success", 0, title="Add cart"), [make_job(1010, "success")])
    # green only after a rerun: attempt 1 failed test_notifications on the same commit
    fake.add_run(make_run(RUN_RERUN, SHA2, "success", 10, run_attempt=2, title="Add notifications"),
                 [make_job(1021, "success")])
    fake.add_attempt(RUN_RERUN, 1, "failure", [make_job(1020, "failure")])
    fake.logs[1020] = pytest_log(failed=[(NOTIFY, "assert sent == 1")], passed=[CART])
    fake.add_run(make_run(RUN_18, SHA3, "failure", 20, title="Round cart totals"), [make_job(1180, "failure")])
    fake.logs[1180] = pytest_log(failed=[(CART, "assert 14 == 15",
                                          ["shop/cart.py:23: in total", "    return round(sum(self.items) - 1)"]),
                                         (NOTIFY, "assert sent == 1")])
    fake.add_compare(SHA2, SHA3, [(SHA3, "Round cart totals")],
                     [{"filename": "shop/cart.py", "status": "modified", "additions": 2, "deletions": 1,
                       "patch": "@@ -20,3 +20,3 @@\n-        return sum(self.items)\n+        return round(sum(self.items) - 1)"}])
    for base in (SHA0, SHA1):  # the test-file check compares the oldest run in the history window with #18
        fake.add_compare(base, SHA3, [(SHA2, "Add notifications"), (SHA3, "Round cart totals")],
                         [{"filename": "shop/cart.py", "status": "modified", "additions": 2, "deletions": 1,
                           "patch": ""}])
    fake.files[("tests/test_cart.py", SHA3)] = TEST_CART_FILE
    fake.files[("shop/cart.py", SHA3)] = CART_FILE
    fake.files[("shop/cart.py", SHA2)] = CART_FILE_GREEN  # the gate compares the two versions
    fake.files[("tests/test_notifications.py", SHA3)] = TEST_NOTIFY_FILE
    fake.files[("shop/notifications.py", SHA3)] = NOTIFY_FILE
    fake.branches["main"] = SHA3
    return fake


def run18_fix() -> dict:
    """A valid fix for run #18's regression (shop/cart.py at the branch head)."""
    return {"edits": [{"path": "shop/cart.py", "old_snippet": "        return round(sum(self.items) - 1)\n",
                       "new_snippet": "        return sum(self.items)\n"}],
            "rationale": "The total subtracts 1 and rounds since the last commit; restore the plain sum.",
            "risk_notes": "Only Cart.total changes."}


def setup_failure_github() -> FakeGitHub:
    fake = FakeGitHub()
    fake.add_run(make_run(201, "4" * 40, "failure", 0), [make_job(2010, "failure", failed_step="Install")])
    fake.logs[2010] = setup_failure_log()
    return fake


ENV_SHA, ENV_MAIN_SHA, ENV_RUN = "e" * 40, "a" * 40, 410
ENV_RUN_URL = f"https://github.com/{OWNER}/{REPO}/actions/runs/{ENV_RUN}"
ENV_JOB_SUBJECT = "job test (3.13): Install"
# pip lists every version it found, oldest first: hundreds of them, so the line is far over the excerpt's
# 300-character cut. The latest (9.2.0) sits at the very end.
PYTEST_VERSIONS = [f"{a}.{b}.{c}" for a in range(2, 9) for b in range(4) for c in range(3)] + ["9.0.0", "9.1.0", "9.2.0"]
PIP_ERROR = ("ERROR: Could not find a version that satisfies the requirement pytest==99.0.0 "
             f"(from versions: {', '.join(PYTEST_VERSIONS)})")


def env_failure_github() -> FakeGitHub:
    """Shaped like the demo's env-failure run: branch env-failure, one commit "build: bump pytest" on top of main
    that pins pytest==99.0.0 in requirements.txt; the job fails in its install step, before any test runs.
    The branch has no green run, so the comparison falls back to the default branch (main)."""
    fake = FakeGitHub()
    fake.add_run(make_run(400, ENV_MAIN_SHA, "success", 0, title="Add cart"), [make_job(4000, "success")])
    fake.add_run(make_run(ENV_RUN, ENV_SHA, "failure", 10, branch="env-failure", title="build: bump pytest"),
                 [make_job(4100, "failure", failed_step="Install")])
    fake.logs[4100] = stamp([(1, "Current runner version: '2.330.0'"), (6, "pip install -r requirements.txt"),
                             (7, "Collecting pytest==99.0.0 (from -r requirements.txt (line 1))"),
                             (8, PIP_ERROR), (8, "ERROR: No matching distribution found for pytest==99.0.0"),
                             (9, "##[error]Process completed with exit code 1."), (41, "Post job cleanup.")])
    fake.add_compare("main", ENV_SHA, [(ENV_SHA, "build: bump pytest")],
                     [{"filename": "requirements.txt", "status": "modified", "additions": 1, "deletions": 1,
                       "patch": "@@ -1,2 +1,2 @@\n-pytest==8.3.4\n+pytest==99.0.0\n requests==2.32.3"}])
    fake.branches["env-failure"] = ENV_SHA
    return fake


def env_failure_diagnosis() -> list[dict]:
    return [{"test_id": ENV_JOB_SUBJECT, "proposed_classification": "environment", "suspected_commit_sha": None,
             "suspected_file": None, "suspected_lines": None,
             "explanation": "pip could not install the pinned pytest version.", "evidence_used": ["compare_commits"],
             "alternatives_considered": []}]


def run18_agent_steps() -> list:
    base = {"owner": OWNER, "repo": REPO}
    return [
        [("get_failed_run_summary", {**base, "run_id": RUN_18})],
        [("compare_commits", {**base, "run_id": RUN_18})],
        [("get_test_history", {**base, "run_id": RUN_18, "test_id": CART}),
         ("get_test_history", {**base, "run_id": RUN_18, "test_id": NOTIFY})],
    ]


def run18_diagnosis() -> list[dict]:
    return [
        {"test_id": CART, "proposed_classification": "regression", "suspected_commit_sha": SHA3,
         "suspected_file": "shop/cart.py", "suspected_lines": {"start": 20, "end": 23},
         "explanation": "The cart total changed in the last commit.",
         "evidence_used": ["compare_commits", "get_test_history"],
         "alternatives_considered": [{"classification": "flaky",
                                      "why_rejected": "It never passed on the failing commit, and the cart code "
                                                      "it imports changed right before it broke."}]},
        {"test_id": NOTIFY, "proposed_classification": "flaky", "suspected_commit_sha": None,
         "suspected_file": None, "suspected_lines": None,
         "explanation": "It failed and passed on the same commit.", "evidence_used": ["get_test_history"],
         "alternatives_considered": [{"classification": "regression",
                                      "why_rejected": "No change since the last green run touches the "
                                                      "notifications code."}]},
    ]


# ---------------------------------------------------------------- the demo history (shaped like the real one)

DEMO_CART = "tests/test_cart.py::test_total_with_tax_on_half_cent_boundary"
DEMO_RUN_18 = 318
DEMO_RUN_URL = f"https://github.com/{OWNER}/{REPO}/actions/runs/{DEMO_RUN_18}"
# (run number, files its commit changed, test_cart result, test_notifications result per attempt)
DEMO_RUNS = [
    (1, [], "pass", ["pass"]),
    (2, ["shop/pricing.py"], "pass", ["fail"]),  # unexplained: test_notifications doesn't import pricing
    (3, ["README.md"], "pass", ["pass"]),
    (7, ["shop/notifications.py"], "pass", ["fail"]),  # its module changed, but only a docstring: unexplained
    (8, ["shop/pricing.py", "shop/shipping.py"], "fail", ["pass"]),  # the first regression ...
    (9, ["shop/pricing.py"], "pass", ["pass"]),  # ... reverted
    (12, [], "pass", ["fail", "pass"]),  # failed on attempt 1, passed on attempt 2 of the same commit
    (13, [], "pass", ["pass"]),
    (14, [], "pass", ["fail"]),  # unexplained
    (15, [], "pass", ["pass"]),
    (16, [], "pass", ["pass"]),
    (17, [], "pass", ["pass"]),  # the last green run
    (18, ["README.md", "shop/pricing.py", "shop/shipping.py"], "fail", ["fail"]),
]
DEMO_PRICING = ('"""Prices and taxes."""\n\nfrom decimal import Decimal, ROUND_HALF_UP\n\n\n'
                "def calculate_tax(amount, rate):\n"
                "    return (amount * rate).quantize(Decimal(\"0.01\"), rounding=ROUND_HALF_UP)\n")
DEMO_PRICING_BROKEN = DEMO_PRICING.replace(", rounding=ROUND_HALF_UP", "")  # 2.925 now rounds to 2.92
DEMO_NOTIFY_MODULE = '"""Order notifications, sent through a simulated message queue."""\n\n\n' + NOTIFY_FILE
DEMO_SHIPPING = '"""Shipping."""\n\nFLAT_RATE = 5\n'
# The files at run #1; DEMO_EDITS gives the new text of each .py file a later commit changed.
DEMO_FILES = {
    DEMO_CART.split("::")[0]: ("from decimal import Decimal\n\nimport pytest\n\nfrom shop.cart import Cart\n\n\n"
                               "def test_total_with_tax_on_half_cent_boundary():\n    cart = Cart()\n"
                               "    cart.add_item(\"notebook\", Decimal(\"12.50\"), 2)\n"
                               "    assert cart.total(tax_rate=Decimal(\"0.09\")) == Decimal(\"35.43\")\n"),
    "shop/__init__.py": '"""A small shop app."""\n',
    "shop/cart.py": ('"""Shopping cart."""\n\nfrom decimal import Decimal\n\nfrom shop import pricing\n\n\n'
                     "class Cart:\n    def total(self, tax_rate=Decimal(\"0\")):\n"
                     "        return pricing.calculate_total(self.items(), 0, tax_rate)\n"),
    "shop/pricing.py": DEMO_PRICING.replace("Prices and taxes.", "Prices."),
    "shop/shipping.py": DEMO_SHIPPING,
    "tests/test_notifications.py": TEST_NOTIFY_FILE,
    "shop/notifications.py": DEMO_NOTIFY_MODULE.replace("notifications, sent through a simulated",
                                                        "notifications sent through a (simulated)"),
}
DEMO_EDITS = {
    2: {"shop/pricing.py": DEMO_PRICING},  # docstring reworded
    7: {"shop/notifications.py": DEMO_NOTIFY_MODULE},  # docstring reworded: behaviour-neutral
    8: {"shop/pricing.py": DEMO_PRICING_BROKEN, "shop/shipping.py": DEMO_SHIPPING.replace("5", "6")},
    9: {"shop/pricing.py": DEMO_PRICING},  # the revert
    18: {"shop/pricing.py": DEMO_PRICING_BROKEN, "shop/shipping.py": DEMO_SHIPPING.replace("Shipping.", "Shipping costs.")},
}


def demo_sha(number: int) -> str:
    return f"{number:02d}" * 20


def demo_history_github() -> FakeGitHub:
    fake = FakeGitHub()
    previous = None
    files = dict(DEMO_FILES)
    for number, changed, cart, notify in DEMO_RUNS:
        assert set(DEMO_EDITS.get(number, {})) == {f for f in changed if f.endswith(".py")}, number
        files.update(DEMO_EDITS.get(number, {}))
        for path, text in files.items():
            fake.files[(path, demo_sha(number))] = text
        sha, run_id = demo_sha(number), 300 + number
        attempts = []
        for attempt, notify_result in enumerate(notify, 1):
            failed = ([(DEMO_CART, "AssertionError: assert Decimal('35.42') == Decimal('35.43')")] if cart == "fail"
                      else []) + ([(NOTIFY, "assert False is True")] if notify_result == "fail" else [])
            passed = ([DEMO_CART] if cart == "pass" else []) + ([NOTIFY] if notify_result == "pass" else [])
            job_id = run_id * 10 + attempt
            if failed:
                fake.logs[job_id] = pytest_log(failed=failed, passed=passed)
            attempts.append(("failure" if failed else "success", [make_job(job_id, "failure" if failed else "success")]))
        conclusion, jobs = attempts[-1]
        fake.add_run(make_run(run_id, sha, conclusion, number * 5, run_attempt=len(attempts),
                              title=f"Commit of run #{number}"), jobs)
        for attempt, (earlier_conclusion, earlier_jobs) in enumerate(attempts[:-1], 1):
            fake.add_attempt(run_id, attempt, earlier_conclusion, earlier_jobs)
        if previous is not None:
            fake.add_compare(demo_sha(previous), sha, [(sha, f"Commit of run #{number}")],
                             [{"filename": f, "status": "modified", "additions": 1, "deletions": 1,
                               "patch": "@@ -1 +1 @@"} for f in changed])
        previous = number
        # the test-file check compares the oldest run in the history window (#1) with the investigated run
        so_far = sorted({f for n, changed, _c, _t in DEMO_RUNS if 1 < n <= number for f in changed})
        if number > 1:
            fake.add_compare(demo_sha(1), sha, [(sha, f"Commit of run #{number}")],
                             [{"filename": f, "status": "modified", "additions": 1, "deletions": 1, "patch": ""}
                              for f in so_far])
    fake.branches["main"] = demo_sha(DEMO_RUNS[-1][0])
    return fake


def demo_fix(old: str = '.quantize(Decimal("0.01"))', new: str = '.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)') -> dict:
    """The fix for the demo's regression: restore ROUND_HALF_UP in shop/pricing.py."""
    return {"edits": [{"path": "shop/pricing.py", "old_snippet": old, "new_snippet": new}],
            "rationale": "calculate_tax lost rounding=ROUND_HALF_UP, so 2.925 rounds to 2.92; restore it.",
            "risk_notes": "Only tax rounding in calculate_tax changes; other prices are unaffected."}


def demo_agent_steps() -> list:
    """The agent already knows the run summary from its first message, so it starts with the diff."""
    base = {"owner": OWNER, "repo": REPO}
    return [
        [("compare_commits", {**base, "run_id": DEMO_RUN_18})],
        [("get_test_history", {**base, "run_id": DEMO_RUN_18, "test_id": DEMO_CART}),
         ("get_test_history", {**base, "run_id": DEMO_RUN_18, "test_id": NOTIFY})],
    ]


def demo_run7_agent_steps() -> list:
    base = {"owner": OWNER, "repo": REPO}
    return [[("compare_commits", {**base, "run_id": 307}),
             ("get_test_history", {**base, "run_id": 307, "test_id": NOTIFY})]]


def demo_run7_diagnosis() -> list[dict]:
    return [{"test_id": NOTIFY, "proposed_classification": "flaky", "suspected_commit_sha": None,
             "suspected_file": None, "suspected_lines": None,
             "explanation": "It also failed in run #2, and this commit only reworded a docstring.",
             "evidence_used": ["compare_commits", "get_test_history"],
             "alternatives_considered": [{"classification": "regression",
                                          "why_rejected": "The only change since the last green run is a docstring."}]}]


def demo_diagnosis(cart_classification: str = "regression") -> list[dict]:
    regression = cart_classification == "regression"
    return [
        {"test_id": DEMO_CART, "proposed_classification": cart_classification,
         "suspected_commit_sha": demo_sha(18) if regression else None,
         "suspected_file": "shop/pricing.py" if regression else None, "suspected_lines": None,
         "explanation": "calculate_tax lost ROUND_HALF_UP in the window; 2.925 now rounds to 2.92.",
         "evidence_used": ["compare_commits", "get_test_history"],
         "alternatives_considered": [{"classification": "flaky" if regression else "regression",
                                      "why_rejected": "It passed in every run since the revert until this change."}]},
        {"test_id": NOTIFY, "proposed_classification": "flaky", "suspected_commit_sha": None,
         "suspected_file": None, "suspected_lines": None,
         "explanation": "It passed and failed on the same commit and fails about one run in three.",
         "evidence_used": ["get_test_history"],
         "alternatives_considered": [{"classification": "regression",
                                      "why_rejected": "No change since the last green run touches shop/notifications.py."}]},
    ]


def mcp_connection(app: FastAPI) -> dict:
    def client_factory(headers=None, timeout=None, auth=None) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                 headers=headers, timeout=timeout, auth=auth)

    return {"transport": "streamable_http", "url": "http://test/mcp",
            "headers": {"Authorization": f"Bearer {TOKEN}"}, "httpx_client_factory": client_factory}


class Harness:
    """One FakeGitHub + MCP server + tool cache; ``provider`` is a DepsProvider for run_investigation."""

    def __init__(self, fake: FakeGitHub, script, limits: BudgetLimits | None = None):
        self.fake = fake
        self.script = script
        self.limits = limits or BudgetLimits()
        self.tool_cache = MemoryToolCache()
        self.log_cache = LogCache()
        self.checkpointer = InMemorySaver()
        self.polls: list[float] = []  # CI poll waits (not slept)
        self._new_server()

    def _new_server(self) -> None:
        # A session manager runs only once, so every serving() gets a fresh server (same fakes and caches).
        self.server = create_mcp_server(lambda: self.fake, self.log_cache, self.tool_cache)
        self.app = FastAPI()
        mount_mcp(self.app, self.server, TOKEN)

    @asynccontextmanager
    async def provider(self):
        client = MultiServerMCPClient({"ci": mcp_connection(self.app)})
        async with client.session("ci") as session:
            tools = await load_mcp_tools(session)
            yield AgentDeps(model_factory=self.script.factory, model_name="fake-model", tools=tools,
                            github_factory=lambda: self.fake, verifier_github=lambda: self.fake,
                            log_cache=self.log_cache, tool_cache=self.tool_cache, limits=self.limits,
                            report_delta_seconds=0.0, retry_sleep=_no_sleep, write_github=lambda: self.fake,
                            poll_sleep=self._poll_sleep)

    async def _poll_sleep(self, seconds: float) -> None:
        self.polls.append(seconds)

    @asynccontextmanager
    async def serving(self):
        self._new_server()
        async with self.server.session_manager.run():
            yield

    async def investigate(self, store, run_url: str = RUN_URL, cache_key: str | None = None,
                          mode: str = "read_only") -> uuid.UUID:
        """Create an investigation in ``store`` and run it until it ends or pauses for approval (the server
        must be serving)."""
        inv = await store.create_investigation(run_url, OWNER, REPO, int(run_url.rstrip("/").split("/")[-1]),
                                               mode, cache_key=cache_key)
        await run_investigation(inv["id"], self.provider, self.checkpointer)
        return inv["id"]

    async def answer(self, store, investigation_id: uuid.UUID, decision: str = "approve") -> dict:
        """Approve or reject the pending action (as the API does: mark it decided, then resume the thread)."""
        (pending,) = [a for a in store.actions.values()
                      if a["investigation_id"] == investigation_id and a["status"] == "pending"]
        await store.decide_action(investigation_id, pending["action_id"],
                                  "approved" if decision == "approve" else "rejected", "test-ip")
        await resume_investigation(investigation_id, self.provider, self.checkpointer,
                                   {"decision": decision, "action_id": pending["action_id"], "reason": None})
        return pending


async def _no_sleep(_seconds: float) -> None:
    return None


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, timeout=60))
