-- Incident memory (§22, ADR 0013): past confirmed verdicts, embedded by their code-built signature, never by
-- prose. Only read when SHERLOG_MEMORY_ENABLED is set; the table exists either way so the flag needs no migration.
-- 001 does not create the `vector` extension; IF NOT EXISTS keeps this safe where an operator already did
-- (Supabase installs extensions into its own `extensions` schema, which is on its default search_path).

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS incident_memory (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    -- sherlog.vocab.Category value; searches filter on it before any vector ordering.
    category text NOT NULL,
    -- The culprit's kind (deployment, configmap, ...), or NULL when the verdict named no culprit.
    mechanism text,
    -- The alerted workload: `sherlog maintain` deletes memories whose workload no longer exists.
    namespace text NOT NULL,
    service text NOT NULL,
    -- Space-separated whitelisted tokens (category, kinds, signals, template ids, alert names).
    signature text NOT NULL,
    embedding vector(768) NOT NULL,
    -- Not a foreign key: retention deletes investigations after 14 days and a memory outlives them.
    investigation_id uuid NOT NULL UNIQUE,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS incident_memory_filter ON incident_memory (category, mechanism);
-- HNSW, not IVFFlat: IVFFlat returns 0-3 rows at low corpus density (§22).
CREATE INDEX IF NOT EXISTS incident_memory_embedding ON incident_memory
    USING hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 64);
