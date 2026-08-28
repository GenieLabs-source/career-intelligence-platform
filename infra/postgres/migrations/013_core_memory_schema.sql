-- Migration 013 — core memory tables for databases created outside init.sql.
--
-- Production Aurora is initialized by ensure_schema(), which applies only the
-- numbered migrations.  The core memory tables previously existed only in
-- init.sql (used by a fresh local Postgres volume), so a healthy database
-- connection could coexist with a completely unavailable conversation store.
-- Keep these definitions aligned with init.sql and make the migration safe for
-- environments where init.sql already created the tables.

CREATE TABLE IF NOT EXISTS event_log (
    id             UUID         DEFAULT uuid_generate_v4(),
    occurred_at    TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    person_id      TEXT         NOT NULL,
    operation      TEXT         NOT NULL,
    target_type    TEXT         NOT NULL,
    target_id      TEXT         NOT NULL,
    old_value      JSONB,
    new_value      JSONB,
    source         TEXT         NOT NULL,
    confidence     FLOAT,
    trace_id       TEXT,
    PRIMARY KEY (id, occurred_at)
);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_proc WHERE proname = 'create_hypertable') THEN
        EXECUTE 'SELECT create_hypertable(''event_log'', ''occurred_at'', if_not_exists => TRUE)';
    END IF;
END
$$;

CREATE INDEX IF NOT EXISTS event_log_person_idx ON event_log (person_id, occurred_at DESC);
CREATE INDEX IF NOT EXISTS event_log_trace_idx ON event_log (trace_id);

CREATE TABLE IF NOT EXISTS episodic_memory (
    id             UUID         DEFAULT uuid_generate_v4(),
    occurred_at    TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    person_id      TEXT         NOT NULL,
    session_id     TEXT,
    surface        TEXT,
    turn_type      TEXT         NOT NULL,
    content        JSONB        NOT NULL,
    trace_id       TEXT,
    source         TEXT,
    PRIMARY KEY (id, occurred_at)
);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_proc WHERE proname = 'create_hypertable') THEN
        EXECUTE 'SELECT create_hypertable(''episodic_memory'', ''occurred_at'', if_not_exists => TRUE)';
    END IF;
END
$$;

CREATE INDEX IF NOT EXISTS episodic_person_idx ON episodic_memory (person_id, occurred_at DESC);
CREATE INDEX IF NOT EXISTS episodic_session_idx ON episodic_memory (session_id, occurred_at DESC);

CREATE TABLE IF NOT EXISTS semantic_memory (
    id             UUID         DEFAULT uuid_generate_v4() PRIMARY KEY,
    person_id      TEXT         NOT NULL,
    fact_type      TEXT         NOT NULL,
    fact_key       TEXT         NOT NULL,
    fact_value     JSONB        NOT NULL,
    confidence     FLOAT        NOT NULL DEFAULT 1.0,
    source         TEXT,
    created_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    updated_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    UNIQUE (person_id, fact_type, fact_key)
);

CREATE INDEX IF NOT EXISTS semantic_person_idx ON semantic_memory (person_id, fact_type);

CREATE TABLE IF NOT EXISTS behavioral_memory (
    id              UUID         DEFAULT uuid_generate_v4() PRIMARY KEY,
    person_id       TEXT         NOT NULL,
    attribute_key   TEXT         NOT NULL,
    attribute_value JSONB        NOT NULL,
    confidence      FLOAT        NOT NULL,
    source          TEXT,
    observed_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    UNIQUE (person_id, attribute_key)
);

CREATE INDEX IF NOT EXISTS behavioral_person_idx ON behavioral_memory (person_id);

CREATE TABLE IF NOT EXISTS consent_records (
    id             UUID         DEFAULT uuid_generate_v4() PRIMARY KEY,
    person_id      TEXT         NOT NULL,
    purpose        TEXT         NOT NULL,
    granted        BOOLEAN      NOT NULL DEFAULT FALSE,
    scope          JSONB,
    granted_at     TIMESTAMPTZ,
    expires_at     TIMESTAMPTZ,
    revoked_at     TIMESTAMPTZ,
    source         TEXT,
    created_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    UNIQUE (person_id, purpose)
);

CREATE INDEX IF NOT EXISTS consent_person_idx ON consent_records (person_id);
