-- Add session_id to coaching_plans so roadmaps link to conversations
ALTER TABLE coaching_plans ADD COLUMN IF NOT EXISTS session_id TEXT;
CREATE INDEX IF NOT EXISTS idx_coaching_plans_person_status ON coaching_plans (person_id, status);
