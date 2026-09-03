-- Migration 001 — coaching plans, follow-up preferences, follow-up outbox.
-- Apply to an existing DB (init.sql only runs on a fresh volume):
--   docker compose exec -T postgres psql -U brain -d brain -f - < infra/postgres/migrations/001_coaching.sql
-- (or: cat this file | docker compose exec -T postgres psql -U brain -d brain)

CREATE TABLE IF NOT EXISTS coaching_plans (
    id             UUID         DEFAULT uuid_generate_v4() PRIMARY KEY,
    person_id      TEXT         NOT NULL,
    title          TEXT,
    horizon        TEXT,
    plan           JSONB        NOT NULL,
    status         TEXT         NOT NULL DEFAULT 'active',
    created_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    updated_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS coaching_plans_person_idx ON coaching_plans (person_id, status, updated_at DESC);

CREATE TABLE IF NOT EXISTS followup_preferences (
    person_id       TEXT         PRIMARY KEY,
    consent         BOOLEAN      NOT NULL DEFAULT FALSE,
    channel         TEXT         NOT NULL DEFAULT 'webapp',
    frequency       TEXT         NOT NULL DEFAULT 'weekly',
    whatsapp_number TEXT,
    next_due_at     TIMESTAMPTZ,
    created_at      TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS followup_outbox (
    id             UUID         DEFAULT uuid_generate_v4() PRIMARY KEY,
    person_id      TEXT         NOT NULL,
    channel        TEXT         NOT NULL,
    body           TEXT         NOT NULL,
    status         TEXT         NOT NULL DEFAULT 'pending',
    scheduled_for  TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    sent_at        TIMESTAMPTZ,
    error          TEXT,
    created_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS followup_outbox_due_idx ON followup_outbox (status, scheduled_for);
