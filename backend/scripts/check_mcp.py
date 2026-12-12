"""Call every MCP tool once against a real failed run, through the running server.

Start the API first (from backend/):   .venv\\Scripts\\python run_dev.py
Then, in a second terminal:            .venv\\Scripts\\python -m scripts.check_mcp

Uses MCP_INTERNAL_TOKEN from backend/.env (or the local dev default). Read-only.
"""

import argparse
import asyncio
import json
import sys

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from app.config import ConfigError, get_settings, mcp_internal_token

DEFAULT_URL = "http://127.0.0.1:8000/mcp"
OWNER, REPO = "PranjalRathi1", "ci-investigator-demo"
RUN_ID = 48623161495
TEST_ID = "tests/test_notifications.py::test_order_confirmation_is_delivered"
SNIPPET_PATH, SNIPPET_SYMBOL = "shop/pricing.py", "calculate_tax"


def section(title: str) -> None:
    print(f"\n=== {title} ===")


def first_lines(text: str, n: int) -> str:
    lines = text.splitlines()
    more = f"\n    ... ({len(lines) - n} more lines)" if len(lines) > n else ""
    return "\n".join(f"    {line}" for line in lines[:n]) + more


async def call(client: ClientSession, name: str, args: dict) -> dict | None:
    result = await client.call_tool(name, args)
    text = result.content[0].text if result.content else "{}"
    body = json.loads(text)
    flag = " (truncated)" if body.get("truncated") else ""
    print(f"  {len(text)} chars{flag}, is_error={result.isError}")
    if result.isError:
        print(f"  ERROR {body['error']['code']}: {body['error']['message']}")
        for field in body["error"].get("fields", []):
            print(f"    {field['field']}: {field['problem']}")
        return None
    for note in body.get("truncation_notes", []):
        print(f"  note: {note}")
    return body


async def main(url: str) -> int:
    try:
        token = mcp_internal_token(get_settings())
    except ConfigError as exc:
        print(f"Config error: {exc}")
        return 1
    # The httpx client is opened exactly once, here. The SDK's streamable_http_client never enters or
    # closes a client passed as http_client (it only manages one it creates itself), so we own its lifecycle.
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(headers=headers, timeout=httpx.Timeout(120.0)) as http:
        try:  # a clear message instead of a transport error deep inside the MCP client
            await http.get(url.rsplit("/mcp", 1)[0] + "/health")
        except httpx.TransportError as exc:
            print(f"Could not reach the server at {url} ({type(exc).__name__}). Is `python run_dev.py` running?")
            return 1
        async with (streamable_http_client(url, http_client=http) as (read, write, _),
                    ClientSession(read, write) as client):
            await client.initialize()
            return await run_checks(client)


async def run_checks(client: ClientSession) -> int:
    base = {"owner": OWNER, "repo": REPO}
    section("Tools")
    for tool in (await client.list_tools()).tools:
        print(f"  {tool.name}({', '.join(tool.inputSchema.get('properties', {}))})")

    section(f"1. get_failed_run_summary  run {RUN_ID}")
    summary = await call(client, "get_failed_run_summary", {**base, "run_id": RUN_ID})
    if summary is None:
        return 1
    run = summary["data"]["run"]
    print(f"  branch={run['branch']} event={run['event']} sha={run['head_sha'][:12]} "
          f"attempt={run['run_attempt']} workflow_id={run['workflow_id']}")
    print(f"  commit title (untrusted): {summary['untrusted_content']['commit_title']}")
    for job in summary["data"]["failed_jobs"]:
        step = job["failed_step"] or {}
        print(f"  job {job['job_id']} {job['job_name']!r}: step {step.get('name')!r}, "
              f"before_tests={job['failed_before_tests']}, failing={job['failing_tests']}")
    job_id = summary["data"]["failed_jobs"][0]["job_id"] if summary["data"]["failed_jobs"] else None

    section(f"2. get_log_excerpt  job {job_id}, test {TEST_ID}")
    if job_id is None:
        print("  skipped: the run has no failed job")
    else:
        excerpt = await call(client, "get_log_excerpt", {**base, "job_id": job_id, "test_id": TEST_ID})
        if excerpt:
            data = excerpt["data"]
            print(f"  section_found={data['test_section_found']} summary_found={data['summary_line_found']} "
                  f"lines={data['lines_returned']}")
            print(first_lines(excerpt["untrusted_content"]["log_excerpt"], 12))

    section(f"3. compare_commits  run {RUN_ID}")
    cmp = await call(client, "compare_commits", {**base, "run_id": RUN_ID})
    if cmp:
        data = cmp["data"]
        green = data["last_green_run"]
        print(f"  last green: {green['run_id'] if green else None}  red runs skipped: {data['red_runs_skipped']}")
        if "message" in data:
            print(f"  {data['message']}")
        for commit, msg in zip(data.get("commits", []), cmp["untrusted_content"].get("commit_messages", [])):
            print(f"  {commit['sha'][:12]} {commit['author']}: {msg['message'].splitlines()[0][:70]}")
        for f in data.get("files", []):
            print(f"  {f['status']:>9} {f['filename']} +{f['additions']}/-{f['deletions']}"
                  f"{' (patch cut)' if f['patch_truncated'] else ''}")

    section(f"4. get_file_snippet  {SNIPPET_PATH} symbol {SNIPPET_SYMBOL} at {run['head_sha'][:12]}")
    snippet = await call(client, "get_file_snippet", {**base, "path": SNIPPET_PATH, "ref": run["head_sha"],
                                                      "symbol": SNIPPET_SYMBOL})
    if snippet:
        print(f"  symbol: {snippet['data']['symbol']}")
        print(first_lines(snippet["untrusted_content"]["code"], 15))

    section(f"5. get_test_history  {TEST_ID}")
    history = await call(client, "get_test_history", {**base, "run_id": RUN_ID, "test_id": TEST_ID})
    if history:
        data = history["data"]
        print(f"  window: {data['window']}")
        print(f"  outcomes: {data['outcome_counts']}  jobs running it: {data['jobs_known_to_run_test']}")
        print(f"  per commit: {data['per_commit']}")
        print(f"  same sha pass+fail: {data['same_sha_pass_and_fail']}")
        print(f"  test file changed in window: {data['test_file_change_in_window']}")
        for a in data["attempts"][:12]:
            print(f"    run {a['run_id']} #{a['attempt']} {a['sha'][:10]} {str(a['conclusion']):>9} -> {a['outcome']}")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", default=DEFAULT_URL)
    sys.exit(asyncio.run(main(parser.parse_args().url)))
