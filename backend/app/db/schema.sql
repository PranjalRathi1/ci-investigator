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
-- Hidden reasoning tokens of the call (already counted in output_tokens).
ALTER TABLE llm_usage ADD COLUMN IF NOT EXISTS reasoning_tokens integer NOT NULL DEFAULT 0;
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

-- Step 8: actions (fix PR / re-run) ---------------------------------------------------------

-- One row per proposed action. action_id is a hash of its exact payload (kind + diff, or kind + run id +
-- attempt), so approving checks that the payload is still the one shown. pending -> approved | rejected,
-- approved -> executed | failed. decided_at + approver_ip_hash count approvals for the action caps.
CREATE TABLE IF NOT EXISTS actions (
    investigation_id  uuid        NOT NULL REFERENCES investigations (id) ON DELETE CASCADE,
    action_id         text        NOT NULL,
    kind              text        NOT NULL CHECK (kind IN ('fix_pr', 'rerun_failed_jobs')),
    payload           jsonb       NOT NULL,
    status            text        NOT NULL DEFAULT 'pending' CHECK (status IN (
                          'pending', 'approved', 'rejected', 'executed', 'failed')),
    approver_ip_hash  text,
    decided_at        timestamptz,
    result            jsonb,
    created_at        timestamptz NOT NULL DEFAULT now(),
    updated_at        timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (investigation_id, action_id)
);
CREATE INDEX IF NOT EXISTS actions_decided_idx ON actions (decided_at) WHERE decided_at IS NOT NULL;

-- The gated diagnosis (facts, subjects, findings, summary) of a cached investigation: a cache hit replays the
-- diagnosis events and starts the action stage fresh from this snapshot.
ALTER TABLE investigation_cache ADD COLUMN IF NOT EXISTS diagnosis jsonb;

-- Lease: the process running an investigation (owner_id, random per process) refreshes heartbeat_at every 10 s
-- while it runs it, including CI polling waits. Another process may take an investigation over only when its
-- heartbeat is older than 60 s (or NULL: released, or never held), with one atomic UPDATE ... RETURNING.
-- Investigations waiting for approval have no running task and hold no lease.
ALTER TABLE investigations ADD COLUMN IF NOT EXISTS owner_id     text;
ALTER TABLE investigations ADD COLUMN IF NOT EXISTS heartbeat_at timestamptz;
