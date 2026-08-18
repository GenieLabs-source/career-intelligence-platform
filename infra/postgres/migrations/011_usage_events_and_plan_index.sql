-- Migration 011 — usage_events table + coaching_plans lookup index.
--
-- These arrived on Updated-Starity-Merged as edits to 003_storage_usage.sql
-- and 005_plans_session.sql. Both are already applied in existing
-- environments, and ensure_schema() rejects any change to an applied
-- migration by SHA-256 checksum, so editing them in place would crash
-- brain_api on startup. They are re-issued here as a new migration instead.
--
-- usage_events is required by brain_api/privacy_consent.py, which lists it
-- among the tables purged on erasure.

CREATE TABLE IF NOT EXISTS usage_events (
    id            UUID         DEFAULT uuid_generate_v4() PRIMARY KEY,
    person_id     TEXT         NOT NULL,
    metric        TEXT         NOT NULL,
    amount        INTEGER      NOT NULL DEFAULT 1,
    occurred_at   TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS usage_events_person_idx ON usage_events (person_id, metric, occurred_at DESC);

CREATE INDEX IF NOT EXISTS idx_coaching_plans_person_status ON coaching_plans (person_id, status);
