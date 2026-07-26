CREATE TABLE IF NOT EXISTS privacy_erasure_tombstones (
    subject_id_hash TEXT PRIMARY KEY,
    erased_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
