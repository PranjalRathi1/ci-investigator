"""Record real tool outputs for failed runs into tests/fixtures/*.json, for the evidence-gate test.

Uses GitHub only (GITHUB_READ_TOKEN from backend/.env), never an LLM. Run from backend/:

    .venv\\Scripts\\python -m scripts.record_fixtures <run URL> [<run URL> ...] [--expect TEST_ID=CLASS[@FILE]] ...

--expect states what the gate should decide for a test when the LLM proposes CLASS (and, for a
regression, the suspected FILE), e.g.
    --expect "tests/test_cart.py::test_cart_total=regression@shop/cart.py"
    --expect "tests/test_notifications.py::test_order_confirmation_is_delivered=flaky"
tests/test_fixture_gate.py then replays the gate on every fixture (skipped when there are none).
After the agent-like calls, the gate's own fact gathering is replayed against GitHub and every call it
makes is recorded too (e.g. the files on the test's import chain), so a fixture holds all it needs.
"""

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

from app.agent.graph import build_subjects
from app.agent.version import AGENT_VERSION
from app.config import ConfigError
from app.github.client import parse_run_url
from app.mcp_server.log_cache import LogCache
from app.mcp_server.registry import run_tool
from app.mcp_server.server import read_only_github
from app.rules.evidence import EvidenceSource, gather_facts

FIXTURES = Path(__file__).resolve().parent.parent / "tests" / "fixtures"


async def call(results: list, cache: LogCache, tool: str, args: dict) -> dict:
    text, is_error = await run_tool(tool, args, read_only_github, cache)
    payload = json.loads(text)
    results.append({"tool": tool, "args": args, "payload": payload, "ok": not is_error})
    status = "error: " + payload["error"]["message"][:80] if is_error else "ok"
    print(f"  {tool}({', '.join(f'{k}={v}' for k, v in args.items() if k not in ('owner', 'repo'))}) {status}")
    return payload


async def record(url: str, expected: dict[str, dict]) -> Path:
    owner, repo, run_id, _job = parse_run_url(url)
    base = {"owner": owner, "repo": repo}
    results: list[dict] = []
    cache = LogCache()
    print(f"{owner}/{repo} run {run_id}")
    summary = await call(results, cache, "get_failed_run_summary", {**base, "run_id": run_id})
    if "error" in summary:
        raise SystemExit(f"Cannot record {url}: {summary['error']['message']}")
    data = summary["data"]
    head_sha = data["run"]["head_sha"]
    await call(results, cache, "compare_commits", {**base, "run_id": run_id})
    jobs = []
    for job in data["failed_jobs"]:
        excerpt = await call(results, cache, "get_log_excerpt", {**base, "job_id": job["job_id"]})
        lines = ((excerpt.get("untrusted_content") or {}).get("log_excerpt") or "").splitlines()
        step = job.get("failed_step") or {}
        jobs.append({"job_id": job["job_id"], "job_name": job["job_name"], "step_name": step.get("name"),
                     "tests_ran": job.get("tests_ran"), "failed_before_tests": job.get("failed_before_tests"),
                     "failing_tests": job.get("failing_tests") or [], "excerpt_lines": lines})
        for test_id in job.get("failing_tests") or []:
            await call(results, cache, "get_test_history", {**base, "run_id": run_id, "test_id": test_id})
            await call(results, cache, "get_log_excerpt", {**base, "job_id": job["job_id"], "test_id": test_id})
            await call(results, cache, "get_file_snippet", {**base, "path": test_id.split("::")[0], "ref": head_sha})

    async def fetch(tool: str, args: dict) -> dict | None:
        payload = await call(results, cache, tool, args)
        return None if "error" in payload else payload

    source = EvidenceSource(owner, repo, results, fetch)  # finds what is recorded, records what is not
    by_id = {j["job_id"]: j for j in jobs}
    for subject in build_subjects({"jobs": jobs}):
        await gather_facts(subject, by_id[subject["job_id"]], data["run"], None, source, run_id)
    tests = {t for j in jobs for t in j["failing_tests"]}
    fixture = {
        "run_url": url, "owner": owner, "repo": repo, "run_id": run_id,
        "recorded_at": datetime.now(UTC).isoformat(), "agent_version": AGENT_VERSION,
        "run": data["run"], "jobs": jobs, "tool_results": results,
        "expected": {t: e for t, e in expected.items() if t in tests},
    }
    FIXTURES.mkdir(parents=True, exist_ok=True)
    path = FIXTURES / f"{owner}_{repo}_{run_id}.json".replace("/", "_")
    path.write_text(json.dumps(fixture, indent=1, ensure_ascii=False), encoding="utf-8")
    print(f"  -> {path}")
    return path


def parse_expect(values: list[str]) -> dict[str, dict]:
    expected = {}
    for value in values:
        test_id, _, rest = value.partition("=")
        cls, _, file = rest.partition("@")
        if not test_id or not cls:
            raise SystemExit(f"--expect needs TEST_ID=CLASS[@FILE], got {value!r}")
        expected[test_id] = {"classification": cls, "suspected_file": file or None}
    return expected


async def main(urls: list[str], expect: list[str]) -> int:
    expected = parse_expect(expect)
    try:
        for url in urls:
            await record(url, expected)
    except ConfigError as exc:
        print(f"Config error: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("urls", nargs="+", help="GitHub Actions run URLs")
    parser.add_argument("--expect", action="append", default=[], help="TEST_ID=CLASS[@FILE]")
    args = parser.parse_args()
    sys.exit(asyncio.run(main(args.urls, args.expect)))
