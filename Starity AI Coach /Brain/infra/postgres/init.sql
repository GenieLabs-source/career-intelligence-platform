-- ── EXTENSIONS ────────────────────────────────────────────────────────────
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
CREATE EXTENSION IF NOT EXISTS timescaledb CASCADE;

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

SELECT create_hypertable('event_log', 'occurred_at', if_not_exists => TRUE);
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
    PRIMARY KEY (id, occurred_at)
);

SELECT create_hypertable('episodic_memory', 'occurred_at', if_not_exists => TRUE);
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

-- ── COACHING PLANS (action plan + timeline the coach builds with the user) ─────
CREATE TABLE IF NOT EXISTS coaching_plans (
    id             UUID         DEFAULT uuid_generate_v4() PRIMARY KEY,
    person_id      TEXT         NOT NULL,
    title          TEXT,
    horizon        TEXT,                       -- e.g. "30 days" | "1 week sprint"
    plan           JSONB        NOT NULL,       -- {summary, action_points:[{title,why,due_date,status}]}
    status         TEXT         NOT NULL DEFAULT 'active',  -- active|completed|archived
    created_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    updated_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS coaching_plans_person_idx ON coaching_plans (person_id, status, updated_at DESC);

-- ── FOLLOW-UP PREFERENCES (consented cadence + channel) ────────────────────────
CREATE TABLE IF NOT EXISTS followup_preferences (
    person_id      TEXT         PRIMARY KEY,
    consent        BOOLEAN      NOT NULL DEFAULT FALSE,
    channel        TEXT         NOT NULL DEFAULT 'webapp',  -- webapp|whatsapp
    frequency      TEXT         NOT NULL DEFAULT 'weekly',  -- daily|every_2_days|weekly|biweekly
    whatsapp_number TEXT,
    next_due_at    TIMESTAMPTZ,
    created_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    updated_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

-- ── FOLLOW-UP OUTBOX (queued check-ins the scheduler sends) ────────────────────
CREATE TABLE IF NOT EXISTS followup_outbox (
    id             UUID         DEFAULT uuid_generate_v4() PRIMARY KEY,
    person_id      TEXT         NOT NULL,
    channel        TEXT         NOT NULL,
    body           TEXT         NOT NULL,
    status         TEXT         NOT NULL DEFAULT 'pending',  -- pending|sent|failed
    scheduled_for  TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    sent_at        TIMESTAMPTZ,
    error          TEXT,
    created_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS followup_outbox_due_idx ON followup_outbox (status, scheduled_for);

-- ── SUBSCRIPTIONS (plan purchases via Razorpay) ────────────────────────────────
CREATE TABLE IF NOT EXISTS subscriptions (
    person_id            TEXT         PRIMARY KEY,
    plan                 TEXT         NOT NULL,           -- premium | pro
    status               TEXT         NOT NULL DEFAULT 'active',  -- active | expired | cancelled
    razorpay_order_id    TEXT,
    razorpay_payment_id  TEXT,
    amount_paise         INTEGER,
    currency             TEXT         DEFAULT 'INR',
    started_at           TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    expires_at           TIMESTAMPTZ,
    updated_at           TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS subscriptions_status_idx ON subscriptions (status, expires_at);

-- ── DOCUMENTS (pointers to files in object storage / R2) ───────────────────────
CREATE TABLE IF NOT EXISTS documents (
    id            UUID         DEFAULT uuid_generate_v4() PRIMARY KEY,
    person_id     TEXT         NOT NULL,
    kind          TEXT         NOT NULL,            -- resume | evidence | audio
    filename      TEXT,
    content_type  TEXT,
    storage_key   TEXT         NOT NULL,
    size          BIGINT,
    status        TEXT         NOT NULL DEFAULT 'pending',  -- pending | stored
    created_at    TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    updated_at    TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS documents_person_idx ON documents (person_id, kind, created_at DESC);

-- ── PROFILES (single source of truth for user profile data) ───────────────────
-- All UI screens and the Career Coach read from this table.
-- semantic_memory is for coach-learned facts only, never base profile data.
CREATE TABLE IF NOT EXISTS profiles (
    person_id       TEXT         PRIMARY KEY,
    identity        JSONB        NOT NULL DEFAULT '{}',
    career_history  JSONB        NOT NULL DEFAULT '[]',
    skills          JSONB        NOT NULL DEFAULT '[]',
    development_gaps JSONB       NOT NULL DEFAULT '[]',
    career_map      JSONB        NOT NULL DEFAULT '{}',
    scores          JSONB        NOT NULL DEFAULT '{}',
    behavioral      JSONB        NOT NULL DEFAULT '{}',
    education       JSONB        NOT NULL DEFAULT '[]',
    evidence        JSONB        NOT NULL DEFAULT '{}',
    created_at      TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

-- ── USAGE EVENTS (durable audit of metered actions) ────────────────────────────
CREATE TABLE IF NOT EXISTS usage_events (
    id            UUID         DEFAULT uuid_generate_v4() PRIMARY KEY,
    person_id     TEXT         NOT NULL,
    metric        TEXT         NOT NULL,
    amount        INTEGER      NOT NULL DEFAULT 1,
    occurred_at   TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS usage_events_person_idx ON usage_events (person_id, metric, occurred_at DESC);
