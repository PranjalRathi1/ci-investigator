"""Run one investigation: open the agent's dependencies, run the graph, record how it ended.

Production wiring: the agent's tools are OUR OWN /mcp tools, loaded with langchain-mcp-adapters
over streamable HTTP with "Authorization: Bearer <MCP_INTERNAL_TOKEN>"; the checkpointer is an
AsyncPostgresSaver on DATABASE_URL (its own small pool: it needs autocommit, prepare_threshold=0
and dict_row connections; setup() runs once at startup).
"""

import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any

from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_mcp_adapters.tools import load_mcp_tools
from langgraph.types import Command
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from app.agent import lease
from app.agent.budget import BudgetLimits, Prices, empty_usage
from app.agent.graph import AgentDeps, build_graph
from app.agent.llm import make_chat_model, openai_model_name
from app.agent.tracing import trace_config
from app.agent.version import AGENT_VERSION
from app.config import frontend_origins, get_settings, mcp_internal_token, mcp_url
from app.db import repo
from app.github.client import GitHubClient
from app.mcp_server.server import LOG_CACHE, read_only_github
from app.mcp_server.tool_cache import DbToolCache
from app.pipeline.ingest import default_github, run_guarded

MCP_TIMEOUT_SECONDS = 180  # get_test_history may download many logs
RECURSION_LIMIT = 80

DepsProvider = Callable[[], AbstractAsyncContextManager[AgentDeps]]


@asynccontextmanager
async def production_deps() -> AsyncIterator[AgentDeps]:
    """AgentDeps with live MCP tools for the length of one investigation (one MCP session)."""
    settings = get_settings()
    client = MultiServerMCPClient({"ci": {
        "transport": "streamable_http",
        "url": mcp_url(settings),
        "headers": {"Authorization": f"Bearer {mcp_internal_token(settings)}"},
        "timeout": MCP_TIMEOUT_SECONDS,
        "sse_read_timeout": MCP_TIMEOUT_SECONDS,
    }})
    async with client.session("ci") as session:
        tools = await load_mcp_tools(session)  # tool errors come back to the model as results
        yield AgentDeps(
            model_factory=make_chat_model, model_name=openai_model_name(), tools=tools,
            github_factory=default_github, verifier_github=read_only_github, log_cache=LOG_CACHE,
            tool_cache=DbToolCache(), limits=BudgetLimits.from_settings(settings),
            prices=Prices.from_settings(settings), write_github=write_github,
            app_url=frontend_origins(settings)[0],
        )


def write_github() -> GitHubClient:
    """The client that executes approved actions. Its write guard refuses any repo but DEMO_REPO."""
    return GitHubClient(get_settings("GITHUB_READ_TOKEN", "GITHUB_WRITE_TOKEN", "DEMO_REPO"))


async def run_investigation(investigation_id: uuid.UUID, deps_provider: DepsProvider, checkpointer: Any,
                            cached: dict | None = None) -> None:
    """The background task of POST /investigations. Never leaves the status on 'running'.

    ``cached`` (a cache hit) is the snapshot of a gated diagnosis: then only the action stage runs, fresh."""
    start: dict = {"investigation_id": str(investigation_id)}
    if cached is not None:
        inv = await repo.get_investigation(investigation_id) or {}
        diagnosis = cached["diagnosis"]
        start |= {**diagnosis, "facts": {**diagnosis["facts"], "mode": inv.get("mode", diagnosis["facts"]["mode"])},
                  "from_cache": True, "cached_from": str(cached["investigation_id"]), "usage": empty_usage(),
                  "agent_stop": None, "tool_limit_reached": False, "diagnosis": None}
    await _run_graph(investigation_id, deps_provider, checkpointer, start)


async def resume_investigation(investigation_id: uuid.UUID, deps_provider: DepsProvider, checkpointer: Any,
                               answer: dict | None = None) -> None:
    """Continue the investigation's LangGraph thread: with ``answer`` (an approval decision) at its pending
    interrupt, or without one from its last checkpoint (recovery). A thread with no checkpoint starts over."""
    command: Any = Command(resume=answer) if answer is not None else None
    await _run_graph(investigation_id, deps_provider, checkpointer, command, resume=True)


async def _run_graph(investigation_id: uuid.UUID, deps_provider: DepsProvider, checkpointer: Any, graph_input: Any,
                     resume: bool = False) -> None:
    async def work() -> None:
        async with deps_provider() as deps:
            graph = build_graph(deps, checkpointer)
            inv_id = str(investigation_id)
            facts_hint = await _hint(investigation_id)
            config = {
                "configurable": {"thread_id": inv_id},
                "recursion_limit": RECURSION_LIMIT,
                **trace_config(inv_id, facts_hint["repo"], facts_hint["run_id"], AGENT_VERSION, deps.model_name),
            }
            payload = graph_input
            if resume and graph_input is None and not (await graph.aget_state(config)).next:
                payload = {"investigation_id": inv_id}  # nothing checkpointed yet: start over
            # "sync": each step's checkpoint is written before the next step starts, so a restart resumes after
            # the last finished step (an executed action is never forgotten).
            await graph.ainvoke(payload, config, durability="sync")

    # The lease is held (heartbeat every 10 s) for exactly as long as the graph runs here, CI polling included.
    async with lease.hold(investigation_id) as held:
        if held:
            await run_guarded(investigation_id, work)


async def _hint(investigation_id: uuid.UUID) -> dict:
    inv = await repo.get_investigation(investigation_id) or {}
    return {"repo": f"{inv.get('owner')}/{inv.get('repo')}", "run_id": inv.get("run_id")}


# ---------------------------------------------------------------- checkpointer

async def open_checkpointer(database_url: str):
    """(saver, pool). The pool's connections are set up the way AsyncPostgresSaver requires."""
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

    pool = AsyncConnectionPool(
        database_url, min_size=1, max_size=3, open=False, name="langgraph-checkpoints",
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        check=AsyncConnectionPool.check_connection,
    )
    await pool.open(wait=True, timeout=30.0)
    saver = AsyncPostgresSaver(pool)
    await saver.setup()  # creates/migrates the checkpoint tables; idempotent
    return saver, pool
