-- Migration 002 — subscriptions (Razorpay plan purchases).
-- Apply:  docker compose exec -T postgres psql -U brain -d brain < infra/postgres/migrations/002_billing.sql

CREATE TABLE IF NOT EXISTS subscriptions (
    person_id            TEXT         PRIMARY KEY,
    plan                 TEXT         NOT NULL,
    status               TEXT         NOT NULL DEFAULT 'active',
    razorpay_order_id    TEXT,
    razorpay_payment_id  TEXT,
    amount_paise         INTEGER,
    currency             TEXT         DEFAULT 'INR',
    started_at           TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    expires_at           TIMESTAMPTZ,
    updated_at           TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS subscriptions_status_idx ON subscriptions (status, expires_at);
