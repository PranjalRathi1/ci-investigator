"""Application settings, loaded from backend/.env with python-dotenv.

Secrets are held as pydantic SecretStr, so they show as '**********' in reprs,
logs and tracebacks. Call .get_secret_value() only at the point of use.
"""

import os
import re
from pathlib import Path

from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, SecretStr

BACKEND_DIR = Path(__file__).resolve().parent.parent
ENV_FILE = BACKEND_DIR / ".env"

_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+$")


class ConfigError(RuntimeError):
    """A required setting is missing or malformed."""


class Settings(BaseModel):
    model_config = ConfigDict(frozen=True)

    github_read_token: SecretStr | None = None
    github_write_token: SecretStr | None = None
    demo_repo: str | None = None
    openai_api_key: SecretStr | None = None
    openai_model: str | None = None
    database_url: SecretStr | None = None
    langfuse_public_key: SecretStr | None = None
    langfuse_secret_key: SecretStr | None = None
    langfuse_host: str | None = None
    frontend_origin: str | None = None  # CORS; defaults to http://localhost:3000
    mcp_internal_token: SecretStr | None = None  # bearer token for /mcp; see mcp_internal_token()
    # Agent (step 5). The real OpenAI client is built only when ALLOW_LIVE_LLM is exactly "true".
    allow_live_llm: str | None = None
    mcp_url: str | None = None  # where the agent reaches our own /mcp; default http://127.0.0.1:{PORT}/mcp
    port: str | None = None  # set by Render; 8000 locally (run_dev.py)
    # Token budget and abuse limits (integers; defaults in app/agent/budget.py)
    max_tokens_per_investigation: str | None = None
    max_llm_calls_per_investigation: str | None = None
    max_tool_calls_per_investigation: str | None = None
    daily_token_limit: str | None = None
    max_output_tokens_agent_step: str | None = None
    max_output_tokens_diagnose: str | None = None
    max_output_tokens_summary: str | None = None
    # Reasoning effort per call role (defaults and the accepted values in app/agent/llm.py)
    reasoning_effort_agent: str | None = None
    reasoning_effort_diagnose: str | None = None
    reasoning_effort_summary: str | None = None
    reasoning_effort_fix: str | None = None
    # Action stage (fix PR / re-run): tokens kept back for it during the diagnosis, its output cap, and caps on
    # executed actions
    fix_stage_reserve_tokens: str | None = None
    max_output_tokens_fix: str | None = None
    max_actions_per_day: str | None = None
    max_actions_per_ip_per_day: str | None = None
    rate_limit_per_hour: str | None = None
    rate_limit_per_day: str | None = None
    max_concurrent_investigations: str | None = None
    # USD per 1M tokens, for the estimated cost shown in the report (unset: no cost estimate)
    openai_price_input_per_1m: str | None = None
    openai_price_cached_input_per_1m: str | None = None
    openai_price_output_per_1m: str | None = None


ALL_KEYS = tuple(name.upper() for name in Settings.model_fields)
DEFAULT_FRONTEND_ORIGIN = "http://localhost:3000"


def frontend_origins(settings: Settings) -> list[str]:
    """CORS origins from FRONTEND_ORIGIN, a comma-separated list (trailing slashes dropped)."""
    raw = settings.frontend_origin or DEFAULT_FRONTEND_ORIGIN
    return [origin.strip().rstrip("/") for origin in raw.split(",") if origin.strip()]


# Used only when MCP_INTERNAL_TOKEN is unset outside production. Never valid on Render.
DEV_MCP_INTERNAL_TOKEN = "dev-mcp-token"


def is_production() -> bool:
    """True on Render, which sets RENDER=true in every service's environment."""
    return os.environ.get("RENDER", "").strip().lower() == "true"


def mcp_internal_token(settings: Settings) -> str:
    """The bearer token /mcp requires: MCP_INTERNAL_TOKEN, or a dev default locally.

    In production the variable is required: without it the app refuses to start,
    so the tools can never be served behind a well-known token.
    """
    if settings.mcp_internal_token is not None:
        return settings.mcp_internal_token.get_secret_value()
    if is_production():
        raise ConfigError("Missing required setting(s): MCP_INTERNAL_TOKEN (required in production).")
    return DEV_MCP_INTERNAL_TOKEN


def live_llm_allowed(settings: Settings) -> bool:
    """The kill switch: live OpenAI calls only when ALLOW_LIVE_LLM is exactly "true"."""
    return settings.allow_live_llm == "true"


def mcp_url(settings: Settings) -> str:
    """URL of our own MCP endpoint, as the agent reaches it (same process, loopback)."""
    return settings.mcp_url or f"http://127.0.0.1:{settings.port or 8000}/mcp"


def get_settings(*required: str) -> Settings:
    """Load settings from environment variables, plus backend/.env if it exists.

    Real environment variables win over .env. In production (Render) there is no
    .env file: everything comes from the environment.

    Every key named in ``required`` must be present and non-empty, otherwise a
    ConfigError names the missing keys. Values are never included in messages.
    """
    unknown = [key for key in required if key not in ALL_KEYS]
    if unknown:
        raise ValueError(f"Unknown setting name(s): {', '.join(unknown)}")

    load_dotenv(ENV_FILE, override=False)
    values = {}
    for key in ALL_KEYS:
        value = os.environ.get(key, "").strip()
        if value:
            values[key.lower()] = value

    missing = [key for key in required if key.lower() not in values]
    if missing:
        raise ConfigError(
            f"Missing required setting(s): {', '.join(missing)}. "
            f"Add them to {ENV_FILE} (see .env.example for the full list)."
        )
    if "demo_repo" in values and not _REPO_RE.match(values["demo_repo"]):
        raise ConfigError("DEMO_REPO must look like 'owner/repo'.")
    return Settings(**values)
