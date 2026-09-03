CREATE TABLE IF NOT EXISTS privacy_object_deletion_jobs (
    job_id TEXT PRIMARY KEY,
    subject_id_hash TEXT NOT NULL,
    prefixes JSONB NOT NULL,
    not_before TIMESTAMPTZ NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'privacy_object_deletion_jobs'
          AND column_name = 'subject_id'
    ) THEN
        ALTER TABLE privacy_object_deletion_jobs
            RENAME COLUMN subject_id TO job_id;
    END IF;
END
$$;

ALTER TABLE privacy_object_deletion_jobs
    ADD COLUMN IF NOT EXISTS subject_id_hash TEXT;

UPDATE privacy_object_deletion_jobs
SET subject_id_hash = job_id
WHERE subject_id_hash IS NULL;

ALTER TABLE privacy_object_deletion_jobs
    ALTER COLUMN subject_id_hash SET NOT NULL;

CREATE INDEX IF NOT EXISTS privacy_object_deletion_jobs_due_idx
    ON privacy_object_deletion_jobs (status, not_before);
