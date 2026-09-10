-- Durable, template-aware WhatsApp reminder claims.
--
-- A provider send cannot participate in the Postgres transaction. Rows therefore
-- move to dispatching in a committed transaction before the external call. A
-- worker crash may require reconciliation, but can never blindly send the same
-- delivery again.

CREATE TABLE IF NOT EXISTS whatsapp_template_outbox (
    id             UUID         DEFAULT uuid_generate_v4() PRIMARY KEY,
    person_id      TEXT         NOT NULL,
    template_name  TEXT         NOT NULL,
    -- NULL until approved Meta metadata resolves the template at dispatch.
    language       TEXT,
    entity_key     TEXT         NOT NULL,
    variables      JSONB        NOT NULL DEFAULT '{}'::jsonb,
    components     JSONB,
    delivery_key   TEXT         NOT NULL UNIQUE,
    status         TEXT         NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'dispatching', 'sent', 'failed', 'cancelled')),
    scheduled_for  TIMESTAMPTZ  NOT NULL,
    next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    attempt_count  INTEGER      NOT NULL DEFAULT 0,
    claimed_at     TIMESTAMPTZ,
    sent_at        TIMESTAMPTZ,
    provider       TEXT,
    error          TEXT,
    created_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    updated_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS whatsapp_template_outbox_due_idx
    ON whatsapp_template_outbox (status, scheduled_for, created_at);

CREATE INDEX IF NOT EXISTS whatsapp_template_outbox_dedupe_idx
    ON whatsapp_template_outbox (
        person_id, template_name, entity_key, created_at DESC
    );
