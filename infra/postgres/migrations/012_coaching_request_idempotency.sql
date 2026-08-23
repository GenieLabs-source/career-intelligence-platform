-- Durable replay results for response-loss-safe coaching turns.

CREATE TABLE IF NOT EXISTS coaching_request_results (
    person_id      TEXT        NOT NULL,
    request_type   TEXT        NOT NULL,
    request_id     TEXT        NOT NULL,
    request_hash   TEXT        NOT NULL,
    status         TEXT        NOT NULL DEFAULT 'pending'
                               CHECK (status IN ('pending', 'completed')),
    response       JSONB,
    claim_token    TEXT        NOT NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (person_id, request_type, request_id)
);

CREATE INDEX IF NOT EXISTS coaching_request_results_created_idx
    ON coaching_request_results (created_at);

ALTER TABLE coaching_plans
    ADD COLUMN IF NOT EXISTS request_id TEXT,
    ADD COLUMN IF NOT EXISTS request_hash TEXT;

CREATE UNIQUE INDEX IF NOT EXISTS coaching_plans_request_id_idx
    ON coaching_plans (person_id, request_id)
    WHERE request_id IS NOT NULL;
