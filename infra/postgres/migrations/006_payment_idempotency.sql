-- Payment idempotency and privacy-safe activation ledger.
-- Includes the legacy payment_activations upgrade formerly split into migration 008.

CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE IF NOT EXISTS subscription_payment_conflicts (
    person_id TEXT NOT NULL,
    conflict_type TEXT NOT NULL,
    conflict_value TEXT NOT NULL,
    subscription_snapshot JSONB NOT NULL,
    quarantined_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (person_id, conflict_type, conflict_value)
);

CREATE TABLE IF NOT EXISTS payment_activations (
    id UUID DEFAULT uuid_generate_v4() PRIMARY KEY,
    subject_id_hash TEXT NOT NULL,
    plan TEXT NOT NULL,
    razorpay_order_id TEXT NOT NULL UNIQUE,
    razorpay_payment_id TEXT NOT NULL UNIQUE,
    amount_paise INTEGER NOT NULL,
    currency TEXT NOT NULL,
    activated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'payment_activations'
          AND column_name = 'person_id'
    ) THEN
        ALTER TABLE payment_activations
            RENAME COLUMN person_id TO subject_id_hash;
    END IF;
END
$$;

UPDATE payment_activations
SET subject_id_hash = encode(digest(subject_id_hash, 'sha256'), 'hex')
WHERE subject_id_hash !~ '^[0-9a-f]{64}$';

DROP INDEX IF EXISTS payment_activations_person_idx;
CREATE INDEX IF NOT EXISTS payment_activations_subject_idx
    ON payment_activations (subject_id_hash, activated_at DESC);

UPDATE subscriptions
SET
    razorpay_order_id = NULLIF(BTRIM(razorpay_order_id), ''),
    razorpay_payment_id = NULLIF(BTRIM(razorpay_payment_id), '')
WHERE
    razorpay_order_id IS DISTINCT FROM NULLIF(BTRIM(razorpay_order_id), '')
    OR razorpay_payment_id IS DISTINCT FROM NULLIF(BTRIM(razorpay_payment_id), '');

INSERT INTO subscription_payment_conflicts (
    person_id,
    conflict_type,
    conflict_value,
    subscription_snapshot
)
SELECT
    subscription.person_id,
    duplicate.conflict_type,
    duplicate.conflict_value,
    jsonb_build_object(
        'plan', subscription.plan,
        'status', subscription.status,
        'razorpay_order_id', subscription.razorpay_order_id,
        'razorpay_payment_id', subscription.razorpay_payment_id,
        'amount_paise', subscription.amount_paise,
        'currency', subscription.currency,
        'started_at', subscription.started_at,
        'expires_at', subscription.expires_at,
        'updated_at', subscription.updated_at
    )
FROM subscriptions AS subscription
JOIN (
    SELECT
        'razorpay_order_id' AS conflict_type,
        razorpay_order_id AS conflict_value
    FROM subscriptions
    WHERE razorpay_order_id IS NOT NULL
    GROUP BY razorpay_order_id
    HAVING COUNT(*) > 1

    UNION ALL

    SELECT
        'razorpay_payment_id' AS conflict_type,
        razorpay_payment_id AS conflict_value
    FROM subscriptions
    WHERE razorpay_payment_id IS NOT NULL
    GROUP BY razorpay_payment_id
    HAVING COUNT(*) > 1
) AS duplicate
  ON (
    duplicate.conflict_type = 'razorpay_order_id'
    AND subscription.razorpay_order_id = duplicate.conflict_value
  ) OR (
    duplicate.conflict_type = 'razorpay_payment_id'
    AND subscription.razorpay_payment_id = duplicate.conflict_value
  )
ON CONFLICT DO NOTHING;

WITH affected_people AS (
    SELECT DISTINCT subscription.person_id
    FROM subscriptions AS subscription
    JOIN subscription_payment_conflicts AS conflict
      ON (
       conflict.conflict_value = subscription.razorpay_order_id
       OR conflict.conflict_value = subscription.razorpay_payment_id
     )
)
UPDATE subscriptions AS subscription
SET
    status = 'payment_review',
    razorpay_order_id = NULL,
    razorpay_payment_id = NULL,
    updated_at = NOW()
FROM affected_people
WHERE subscription.person_id = affected_people.person_id;

CREATE UNIQUE INDEX IF NOT EXISTS subscriptions_razorpay_order_uidx
    ON subscriptions (razorpay_order_id) WHERE razorpay_order_id IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS subscriptions_razorpay_payment_uidx
    ON subscriptions (razorpay_payment_id) WHERE razorpay_payment_id IS NOT NULL;

INSERT INTO payment_activations (
    subject_id_hash,
    plan,
    razorpay_order_id,
    razorpay_payment_id,
    amount_paise,
    currency,
    activated_at
)
SELECT
    encode(digest(person_id, 'sha256'), 'hex'),
    plan,
    razorpay_order_id,
    razorpay_payment_id,
    amount_paise,
    UPPER(currency),
    COALESCE(started_at, updated_at, NOW())
FROM subscriptions
WHERE
    razorpay_order_id IS NOT NULL
    AND razorpay_payment_id IS NOT NULL
    AND amount_paise IS NOT NULL
    AND currency IS NOT NULL
ON CONFLICT DO NOTHING;
