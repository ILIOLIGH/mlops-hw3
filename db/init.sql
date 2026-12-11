CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS knowledge_chunks (
    document_id text NOT NULL,
    version integer NOT NULL,
    chunk_id integer NOT NULL,
    scope text NOT NULL,
    tenant_id text,
    status text NOT NULL,
    content text NOT NULL,
    embedding vector(384) NOT NULL,
    PRIMARY KEY (document_id, version, chunk_id)
);

ALTER TABLE knowledge_chunks ADD COLUMN IF NOT EXISTS source_kind text NOT NULL DEFAULT 'documentation';

CREATE TABLE IF NOT EXISTS knowledge_index (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    revision text NOT NULL,
    embedding_model text NOT NULL
);

CREATE TABLE IF NOT EXISTS conversations (
    workspace text NOT NULL, tenant text NOT NULL, owner text NOT NULL, session text NOT NULL,
    created timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace, tenant, owner, session)
);

CREATE TABLE IF NOT EXISTS requests (
    id uuid PRIMARY KEY, workspace text NOT NULL, tenant text NOT NULL, owner text NOT NULL,
    session text NOT NULL, key text NOT NULL, input_digest text NOT NULL, config text NOT NULL,
    state text NOT NULL, output text, error text, created timestamptz NOT NULL DEFAULT now(),
    duration_ms double precision, ttft_ms double precision,
    UNIQUE (workspace, tenant, owner, key),
    FOREIGN KEY (workspace, tenant, owner, session)
        REFERENCES conversations (workspace, tenant, owner, session)
);

CREATE UNIQUE INDEX IF NOT EXISTS one_running_per_conversation
    ON requests (workspace, tenant, owner, session) WHERE state = 'running';

ALTER TABLE requests ADD COLUMN IF NOT EXISTS memory_context jsonb;

CREATE TABLE IF NOT EXISTS messages (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    request_id uuid NOT NULL REFERENCES requests (id), role text NOT NULL, content text NOT NULL,
    UNIQUE (request_id, role)
);

CREATE TABLE IF NOT EXISTS memory_facts (
    workspace text NOT NULL, tenant text NOT NULL, owner text NOT NULL, key text NOT NULL,
    version integer NOT NULL, value text, deleted boolean NOT NULL DEFAULT false,
    PRIMARY KEY (workspace, tenant, owner, key)
);

CREATE TABLE IF NOT EXISTS memory_vectors (
    workspace text NOT NULL, tenant text NOT NULL, owner text NOT NULL, key text NOT NULL,
    version integer NOT NULL, embedding vector(384) NOT NULL,
    PRIMARY KEY (workspace, tenant, owner, key, version),
    FOREIGN KEY (workspace, tenant, owner, key) REFERENCES memory_facts ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS proposals (
    id uuid PRIMARY KEY, request_id uuid UNIQUE NOT NULL REFERENCES requests,
    workspace text NOT NULL, tenant text NOT NULL, owner text NOT NULL, session text NOT NULL,
    payload jsonb NOT NULL, status text NOT NULL, ticket jsonb,
    created timestamptz NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS current_proposal_per_conversation
    ON proposals (workspace, tenant, owner, session) WHERE status = 'pending';

CREATE TABLE IF NOT EXISTS confirmation_keys (
    workspace text NOT NULL, tenant text NOT NULL, owner text NOT NULL, key text NOT NULL,
    proposal_id uuid NOT NULL REFERENCES proposals,
    PRIMARY KEY (workspace, tenant, owner, key)
);

CREATE TABLE IF NOT EXISTS trace_events (
    seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    trace_id uuid NOT NULL, workspace text NOT NULL,
    at timestamptz NOT NULL DEFAULT now(), event text NOT NULL, details jsonb NOT NULL
);
CREATE INDEX IF NOT EXISTS trace_by_id ON trace_events (trace_id, seq);
