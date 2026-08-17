-- Migration 003 — documents (file pointers) + usage_events (metered actions).
-- Apply:  docker compose exec -T postgres psql -U brain -d brain < infra/postgres/migrations/003_storage_usage.sql

CREATE TABLE IF NOT EXISTS documents (
    id            UUID         DEFAULT uuid_generate_v4() PRIMARY KEY,
    person_id     TEXT         NOT NULL,
    kind          TEXT         NOT NULL,
    filename      TEXT,
    content_type  TEXT,
    storage_key   TEXT         NOT NULL,
    size          BIGINT,
    status        TEXT         NOT NULL DEFAULT 'pending',
    created_at    TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    updated_at    TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS documents_person_idx ON documents (person_id, kind, created_at DESC);

CREATE TABLE IF NOT EXISTS usage_events (
    id            UUID         DEFAULT uuid_generate_v4() PRIMARY KEY,
    person_id     TEXT         NOT NULL,
    metric        TEXT         NOT NULL,
    amount        INTEGER      NOT NULL DEFAULT 1,
    occurred_at   TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS usage_events_person_idx ON usage_events (person_id, metric, occurred_at DESC);
