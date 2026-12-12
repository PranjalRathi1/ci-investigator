-- Applied at every startup; every statement is idempotent.

CREATE TABLE IF NOT EXISTS investigations (
    id          uuid        PRIMARY KEY,
    run_url     text        NOT NULL,
    owner       text        NOT NULL,
    repo        text        NOT NULL,
    run_id      bigint      NOT NULL,
    mode        text        NOT NULL CHECK (mode IN ('read_only', 'actionable')),
    status      text        NOT NULL DEFAULT 'queued' CHECK (status IN (
                    'queued', 'running', 'awaiting_approval', 'waiting_ci',
                    'completed', 'failed', 'stopped', 'interrupted')),
    error       text,
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now()
);

-- Append-only event log per investigation. seq starts at 1 and is the SSE event id,
-- so a reconnecting client resumes with "seq > Last-Event-ID".
CREATE TABLE IF NOT EXISTS events (
    id                bigserial   PRIMARY KEY,
    investigation_id  uuid        NOT NULL REFERENCES investigations (id) ON DELETE CASCADE,
    seq               integer     NOT NULL CHECK (seq >= 1),
    type              text        NOT NULL,
    payload           jsonb       NOT NULL DEFAULT '{}'::jsonb,
    created_at        timestamptz NOT NULL DEFAULT now(),
    UNIQUE (investigation_id, seq)
);

-- Step 5: agent, budget and caches ------------------------------------------------------

-- Level-1 cache key (see app/agent/cache.py), a hash of the client IP for per-IP limits,
-- and, for an instant replay, the investigation whose events were copied.
ALTER TABLE investigations ADD COLUMN IF NOT EXISTS cache_key      text;
ALTER TABLE investigations ADD COLUMN IF NOT EXISTS client_ip_hash text;
ALTER TABLE investigations ADD COLUMN IF NOT EXISTS cached_from    uuid;
CREATE INDEX IF NOT EXISTS investigations_cache_key_idx ON investigations (cache_key) WHERE cache_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS investigations_ip_idx ON investigations (client_ip_hash, created_at);

-- Real token usage of every LLM call, from the response metadata.
CREATE TABLE IF NOT EXISTS llm_usage (
    id                   bigserial   PRIMARY KEY,
    investigation_id     uuid        NOT NULL REFERENCES investigations (id) ON DELETE CASCADE,
    node                 text        NOT NULL,
    model                text        NOT NULL,
    input_tokens         integer     NOT NULL DEFAULT 0,
    cached_input_tokens  integer     NOT NULL DEFAULT 0,
    output_tokens        integer     NOT NULL DEFAULT 0,
    created_at           timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS llm_usage_created_idx ON llm_usage (created_at);
CREATE INDEX IF NOT EXISTS llm_usage_investigation_idx ON llm_usage (investigation_id);

-- Level 1: a completed, not budget-limited report per cache key (replayed for 24 h).
CREATE TABLE IF NOT EXISTS investigation_cache (
    cache_key         text        PRIMARY KEY,
    investigation_id  uuid        NOT NULL REFERENCES investigations (id) ON DELETE CASCADE,
    created_at        timestamptz NOT NULL DEFAULT now()
);

-- Level 2: tool results (the MCP tools' JSON text). expires_at NULL = never expires.
CREATE TABLE IF NOT EXISTS tool_cache (
    cache_key   text        PRIMARY KEY,
    tool        text        NOT NULL,
    result      text        NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    expires_at  timestamptz
);
