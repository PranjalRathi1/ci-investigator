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
