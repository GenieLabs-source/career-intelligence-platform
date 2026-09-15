-- Email/password sign-in stores its Argon2id hash on the same auth_accounts
-- row shape a Google identity uses. email_verified records whether a provider
-- vouched for the address: Google always has, a typed address never has until
-- a verification flow exists. Only a verified address may join an existing
-- profile, which is what stops a password account registered with somebody
-- else's email from becoming the profile their later Google sign-in lands in.
--
-- deactivated_at is normally added by Brain's startup schema step; it is
-- repeated here so the partial index below can be created on an installation
-- where that step has not run.

ALTER TABLE auth_accounts ADD COLUMN IF NOT EXISTS deactivated_at TIMESTAMPTZ;
ALTER TABLE auth_accounts ADD COLUMN IF NOT EXISTS password_hash TEXT;
ALTER TABLE auth_accounts ADD COLUMN IF NOT EXISTS password_updated_at TIMESTAMPTZ;
ALTER TABLE auth_accounts
    ADD COLUMN IF NOT EXISTS email_verified BOOLEAN NOT NULL DEFAULT FALSE;

-- Every row written before this column existed was a Google sign-in, and
-- Google only issues a credential for a verified address.
UPDATE auth_accounts
   SET email_verified = TRUE
 WHERE provider = 'google'
   AND NOT email_verified;

-- One live password account per address. Partial so a deleted account keeps
-- its retained row and the person can sign up again with the same email.
CREATE UNIQUE INDEX IF NOT EXISTS auth_accounts_password_email_active_idx
    ON auth_accounts (lower(email))
 WHERE provider = 'password' AND deactivated_at IS NULL;
