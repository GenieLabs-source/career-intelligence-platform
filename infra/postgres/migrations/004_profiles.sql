-- 004_profiles.sql — Canonical profiles table (single source of truth)
-- All UI screens (Professional Profile, Resume Optimizer, Career Analytics)
-- and the Career Coach (chat + voice) read from this table.
-- semantic_memory is reserved for coach-learned facts only.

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
