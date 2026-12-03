-- Sherlog's first schema: the investigation queue, recorded tool and LLM calls, Slack feedback and an audit log.
-- One deployment is one tenant (ADR 0004), so no table carries a tenant id and there is no RLS.

CREATE TABLE investigations (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    -- namespace|workload (or namespace|alertname): alerts with the same key coalesce into one job.
    dedup_key text NOT NULL,
    -- Redacted Alertmanager alerts, oldest first; coalesced and re-fired alerts are appended.
    alerts jsonb NOT NULL DEFAULT '[]'::jsonb,
    state text NOT NULL DEFAULT 'ready' CHECK (state IN ('ready', 'running', 'done', 'dead')),
    attempts integer NOT NULL DEFAULT 0,
    max_attempts integer NOT NULL DEFAULT 3 CHECK (max_attempts > 0),
    claimed_by text,
    lease_id uuid,
    lease_expires_at timestamptz,
    run_after timestamptz NOT NULL DEFAULT now(),
    last_error text,
    checkpoint jsonb,
    verdict jsonb,
    ledger jsonb,
    stopped_by text,
    provider text,
    tokens integer NOT NULL DEFAULT 0,
    tool_calls integer NOT NULL DEFAULT 0,
    refires integer NOT NULL DEFAULT 0,
    -- The verdict message, so re-fires can be noted in its thread; and the last Slack failure, redacted.
    slack_ts text,
    slack_error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz
);

-- Claiming scans only these two small sets, never the done history.
CREATE INDEX investigations_ready ON investigations (run_after) WHERE state = 'ready';
CREATE INDEX investigations_leased ON investigations (lease_expires_at) WHERE state = 'running';
-- At most one live job per key; the coalescing INSERT ... ON CONFLICT targets this index.
CREATE UNIQUE INDEX investigations_live_dedup ON investigations (dedup_key) WHERE state IN ('ready', 'running');
CREATE INDEX investigations_done_dedup ON investigations (dedup_key, finished_at) WHERE state = 'done';
CREATE INDEX investigations_created ON investigations (created_at DESC);

-- Leases are renewed every 40 s, so live rows churn: leave room for HOT updates and vacuum early, because on
-- a 500 MB free tier bloat is a quota problem before it is a speed problem.
ALTER TABLE investigations SET (
    fillfactor = 70,
    autovacuum_vacuum_scale_factor = 0.01,
    autovacuum_vacuum_threshold = 50,
    autovacuum_analyze_scale_factor = 0.02
);

-- Not a foreign key: MCP sessions record calls under session ids that are not investigations.
CREATE TABLE tool_calls (
    investigation_id text NOT NULL,
    attempt integer NOT NULL,
    step integer NOT NULL,
    tool text NOT NULL,
    args jsonb NOT NULL,
    response jsonb NOT NULL,
    is_error boolean NOT NULL,
    duration_ms integer NOT NULL,
    truncated boolean NOT NULL,
    created_at timestamptz NOT NULL,
    PRIMARY KEY (investigation_id, attempt, step)
);
CREATE INDEX tool_calls_created ON tool_calls (created_at);

-- Insert-only and deleted in bulk by retention: vacuum on deletes, not on a fraction of a large table.
ALTER TABLE tool_calls SET (
    autovacuum_vacuum_scale_factor = 0.05,
    autovacuum_vacuum_insert_scale_factor = 0.1,
    autovacuum_analyze_scale_factor = 0.05
);

CREATE TABLE llm_calls (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    investigation_id text,
    model text NOT NULL,
    provider text NOT NULL,
    prompt_tokens integer NOT NULL CHECK (prompt_tokens >= 0),
    completion_tokens integer NOT NULL CHECK (completion_tokens >= 0),
    at timestamptz NOT NULL DEFAULT now()
);
-- The daily breaker sums one model's last 24 hours.
CREATE INDEX llm_calls_model_at ON llm_calls (model, at);

CREATE TABLE feedback (
    investigation_id uuid NOT NULL REFERENCES investigations (id) ON DELETE CASCADE,
    -- HMAC of the Slack user id with the deployment's salt: one vote per person, no stored identity.
    slack_user_hash text NOT NULL,
    verdict_correct boolean NOT NULL,
    at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (investigation_id, slack_user_hash)
);

CREATE TABLE audit_log (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at timestamptz NOT NULL DEFAULT now(),
    actor text NOT NULL,
    action text NOT NULL,
    details jsonb NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX audit_log_at ON audit_log (at);
