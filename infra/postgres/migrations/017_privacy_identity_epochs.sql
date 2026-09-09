-- A deletion tombstone is intentionally removed when a person explicitly
-- creates a fresh account with the same provider identity.  Keep a separate,
-- non-reversible operation watermark so work accepted before the deletion
-- cannot commit into that fresh identity after the tombstone is lifted.
-- This is an operation watermark, not a count of account lifetimes: every
-- deletion/cleanup retry intentionally advances it again.

CREATE TABLE IF NOT EXISTS privacy_identity_epochs (
    subject_id_hash TEXT PRIMARY KEY,
    identity_epoch  BIGINT NOT NULL DEFAULT 0 CHECK (identity_epoch >= 0),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Deployments can already contain permanent tombstones. Seed those identities
-- above the initial epoch so a pre-migration operation cannot be treated as
-- current if that tombstone is later lifted.
INSERT INTO privacy_identity_epochs (subject_id_hash, identity_epoch)
SELECT subject_id_hash, 1
FROM privacy_erasure_tombstones
ON CONFLICT (subject_id_hash) DO UPDATE
SET identity_epoch = GREATEST(privacy_identity_epochs.identity_epoch, 1),
    updated_at = NOW();

-- A previous release could remove the tombstone and then fail while clearing
-- the retained auth-account deactivation flag. Its epoch-less cookie must not
-- become current merely because no tombstone remains. Some installations do
-- not have Google auth enabled, so inspect the optional table/column before
-- using them.
DO $$
BEGIN
    IF to_regclass('auth_accounts') IS NOT NULL
       AND EXISTS (
           SELECT 1
             FROM information_schema.columns
            WHERE table_schema = current_schema()
              AND table_name = 'auth_accounts'
              AND column_name = 'deactivated_at'
       ) THEN
        INSERT INTO privacy_identity_epochs (subject_id_hash, identity_epoch)
        SELECT encode(sha256(convert_to(person_id, 'UTF8')), 'hex'), 1
          FROM auth_accounts
         WHERE deactivated_at IS NOT NULL
        ON CONFLICT (subject_id_hash) DO UPDATE
        SET identity_epoch = GREATEST(
                privacy_identity_epochs.identity_epoch,
                EXCLUDED.identity_epoch
            ),
            updated_at = NOW();
    END IF;
END
$$;

-- Rolling-deploy barrier: an old Career task only knows how to delete the
-- tombstone. Once this migration is applied it cannot lift an identity into a
-- mixed fleet where old background workers do not enforce identity epochs.
-- New Career code sets this transaction-local protocol immediately before the
-- deliberate DELETE. It is intentionally not a database/session default.
CREATE OR REPLACE FUNCTION require_privacy_reactivation_protocol()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
    IF current_setting(
        'starity.privacy_reactivation_protocol',
        TRUE
    ) IS DISTINCT FROM 'identity-epoch-v1' THEN
        RAISE EXCEPTION
            'privacy tombstone removal requires identity-epoch-v1 protocol';
    END IF;
    RETURN OLD;
END;
$$;

DROP TRIGGER IF EXISTS privacy_tombstone_reactivation_protocol
    ON privacy_erasure_tombstones;
CREATE TRIGGER privacy_tombstone_reactivation_protocol
BEFORE DELETE ON privacy_erasure_tombstones
FOR EACH ROW
EXECUTE FUNCTION require_privacy_reactivation_protocol();
