-- Add session_id to coaching_plans so roadmaps link to conversations.
-- Migration 001's coaching_plans_person_idx already covers person_id/status lookups.
ALTER TABLE coaching_plans ADD COLUMN IF NOT EXISTS session_id TEXT;
