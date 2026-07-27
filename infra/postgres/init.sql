-- ── EXTENSIONS ────────────────────────────────────────────────────────────
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
DO $$
BEGIN
    CREATE EXTENSION IF NOT EXISTS timescaledb CASCADE;
EXCEPTION
    WHEN OTHERS THEN
        RAISE NOTICE 'timescaledb extension is not installed; continuing with regular tables';
END
$$;

-- ── AUTHENTICATED GOOGLE ACCOUNTS ─────────────────────────────────────────
CREATE TABLE IF NOT EXISTS auth_accounts (
    provider          TEXT        NOT NULL,
    provider_subject  TEXT        NOT NULL,
    person_id         TEXT        NOT NULL UNIQUE,
    email             TEXT        NOT NULL,
    display_name      TEXT        NOT NULL,
    picture_url       TEXT,
    hosted_domain     TEXT,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_login_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (provider, provider_subject)
);

CREATE INDEX IF NOT EXISTS auth_accounts_email_idx ON auth_accounts (email);

-- ── EVENT LOG (immutable audit trail, 7-year retention) ────────────────────
CREATE TABLE IF NOT EXISTS event_log (
    id             UUID         DEFAULT uuid_generate_v4(),
    occurred_at    TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    person_id      TEXT         NOT NULL,
    operation      TEXT         NOT NULL,  -- node_create|edge_create|property_update|tombstone
    target_type    TEXT         NOT NULL,  -- Person|Role|Skill|etc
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
CREATE INDEX IF NOT EXISTS event_log_trace_idx  ON event_log (trace_id);

-- ── EPISODIC MEMORY (conversation turns, append-only) ──────────────────────
CREATE TABLE IF NOT EXISTS episodic_memory (
    id             UUID         DEFAULT uuid_generate_v4(),
    occurred_at    TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    person_id      TEXT         NOT NULL,
    session_id     TEXT,
    surface        TEXT,
    turn_type      TEXT         NOT NULL,  -- invoke_start|invoke_complete|conversation_turn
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

-- ── SEMANTIC MEMORY (structured facts, mutable) ────────────────────────────
CREATE TABLE IF NOT EXISTS semantic_memory (
    id             UUID         DEFAULT uuid_generate_v4() PRIMARY KEY,
    person_id      TEXT         NOT NULL,
    fact_type      TEXT         NOT NULL,  -- goal|constraint|salary|preference
    fact_key       TEXT         NOT NULL,
    fact_value     JSONB        NOT NULL,
    confidence     FLOAT        NOT NULL DEFAULT 1.0,
    source         TEXT,
    created_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    updated_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    UNIQUE (person_id, fact_type, fact_key)
);

CREATE INDEX IF NOT EXISTS semantic_person_idx ON semantic_memory (person_id, fact_type);

-- ── BEHAVIORAL MEMORY (inferred psychology, consent-gated) ─────────────────
CREATE TABLE IF NOT EXISTS behavioral_memory (
    id              UUID         DEFAULT uuid_generate_v4() PRIMARY KEY,
    person_id       TEXT         NOT NULL,
    attribute_key   TEXT         NOT NULL,  -- risk_tolerance|work_style|motivators|etc
    attribute_value JSONB        NOT NULL,
    confidence      FLOAT        NOT NULL,
    source          TEXT,
    observed_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    UNIQUE (person_id, attribute_key)
);

CREATE INDEX IF NOT EXISTS behavioral_person_idx ON behavioral_memory (person_id);

-- ── CONSENT RECORDS ────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS consent_records (
    id             UUID         DEFAULT uuid_generate_v4() PRIMARY KEY,
    person_id      TEXT         NOT NULL,
    purpose        TEXT         NOT NULL,   -- behavioral_profile|retention_predict|mentor_session
    granted        BOOLEAN      NOT NULL DEFAULT FALSE,
    scope          JSONB,                   -- list of data categories consented to
    granted_at     TIMESTAMPTZ,
    expires_at     TIMESTAMPTZ,
    revoked_at     TIMESTAMPTZ,
    source         TEXT,
    created_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    UNIQUE (person_id, purpose)
);

CREATE INDEX IF NOT EXISTS consent_person_idx ON consent_records (person_id);
