-- Brain durability hardening for legacy installations.
-- Conflicting payment identities are quarantined before unique indexes are added.

CREATE EXTENSION IF NOT EXISTS pgcrypto;

ALTER TABLE followup_outbox
    ADD COLUMN IF NOT EXISTS delivery_key TEXT,
    ADD COLUMN IF NOT EXISTS claimed_at TIMESTAMPTZ;

UPDATE followup_outbox
SET delivery_key = 'legacy:' || id::text
WHERE delivery_key IS NULL OR BTRIM(delivery_key) = '';

ALTER TABLE followup_outbox
    ALTER COLUMN delivery_key SET NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS followup_outbox_delivery_uidx
    ON followup_outbox (delivery_key);

CREATE TABLE IF NOT EXISTS subscription_payment_conflicts (
    person_id TEXT NOT NULL,
    conflict_type TEXT NOT NULL,
    conflict_value TEXT NOT NULL,
    subscription_snapshot JSONB NOT NULL,
    quarantined_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (person_id, conflict_type, conflict_value)
);

UPDATE subscriptions
SET
    razorpay_order_id = NULLIF(BTRIM(razorpay_order_id), ''),
    razorpay_payment_id = NULLIF(BTRIM(razorpay_payment_id), '')
WHERE
    razorpay_order_id IS DISTINCT FROM NULLIF(BTRIM(razorpay_order_id), '')
    OR razorpay_payment_id IS DISTINCT FROM NULLIF(BTRIM(razorpay_payment_id), '');

WITH duplicate_values AS (
    SELECT 'razorpay_order_id'::TEXT AS conflict_type,
           razorpay_order_id AS conflict_value
    FROM subscriptions
    WHERE razorpay_order_id IS NOT NULL
    GROUP BY razorpay_order_id
    HAVING COUNT(*) > 1

    UNION ALL

    SELECT 'razorpay_payment_id'::TEXT AS conflict_type,
           razorpay_payment_id AS conflict_value
    FROM subscriptions
    WHERE razorpay_payment_id IS NOT NULL
    GROUP BY razorpay_payment_id
    HAVING COUNT(*) > 1
)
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
    to_jsonb(subscription)
FROM subscriptions AS subscription
JOIN duplicate_values AS duplicate
  ON (
    duplicate.conflict_type = 'razorpay_order_id'
    AND subscription.razorpay_order_id = duplicate.conflict_value
  ) OR (
    duplicate.conflict_type = 'razorpay_payment_id'
    AND subscription.razorpay_payment_id = duplicate.conflict_value
  )
ON CONFLICT DO NOTHING;

WITH duplicate_orders AS (
    SELECT razorpay_order_id
    FROM subscriptions
    WHERE razorpay_order_id IS NOT NULL
    GROUP BY razorpay_order_id
    HAVING COUNT(*) > 1
),
duplicate_payments AS (
    SELECT razorpay_payment_id
    FROM subscriptions
    WHERE razorpay_payment_id IS NOT NULL
    GROUP BY razorpay_payment_id
    HAVING COUNT(*) > 1
)
UPDATE subscriptions
SET
    status = 'payment_review',
    razorpay_order_id = NULL,
    razorpay_payment_id = NULL,
    updated_at = NOW()
WHERE
    razorpay_order_id IN (SELECT razorpay_order_id FROM duplicate_orders)
    OR razorpay_payment_id IN (
        SELECT razorpay_payment_id FROM duplicate_payments
    );

CREATE UNIQUE INDEX IF NOT EXISTS subscriptions_razorpay_order_uidx
    ON subscriptions (razorpay_order_id)
    WHERE razorpay_order_id IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS subscriptions_razorpay_payment_uidx
    ON subscriptions (razorpay_payment_id)
    WHERE razorpay_payment_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS payment_activation_conflicts (
    id BIGSERIAL PRIMARY KEY,
    conflict_type TEXT NOT NULL,
    conflict_value TEXT NOT NULL,
    activation_snapshot JSONB NOT NULL,
    quarantined_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

WITH duplicate_values AS (
    SELECT 'razorpay_order_id'::TEXT AS conflict_type,
           razorpay_order_id AS conflict_value
    FROM payment_activations
    WHERE razorpay_order_id IS NOT NULL
    GROUP BY razorpay_order_id
    HAVING COUNT(*) > 1

    UNION ALL

    SELECT 'razorpay_payment_id'::TEXT AS conflict_type,
           razorpay_payment_id AS conflict_value
    FROM payment_activations
    WHERE razorpay_payment_id IS NOT NULL
    GROUP BY razorpay_payment_id
    HAVING COUNT(*) > 1
)
INSERT INTO payment_activation_conflicts (
    conflict_type,
    conflict_value,
    activation_snapshot
)
SELECT
    duplicate.conflict_type,
    duplicate.conflict_value,
    to_jsonb(activation)
FROM payment_activations AS activation
JOIN duplicate_values AS duplicate
  ON (
    duplicate.conflict_type = 'razorpay_order_id'
    AND activation.razorpay_order_id = duplicate.conflict_value
  ) OR (
    duplicate.conflict_type = 'razorpay_payment_id'
    AND activation.razorpay_payment_id = duplicate.conflict_value
  );

WITH duplicate_orders AS (
    SELECT razorpay_order_id
    FROM payment_activations
    WHERE razorpay_order_id IS NOT NULL
    GROUP BY razorpay_order_id
    HAVING COUNT(*) > 1
),
duplicate_payments AS (
    SELECT razorpay_payment_id
    FROM payment_activations
    WHERE razorpay_payment_id IS NOT NULL
    GROUP BY razorpay_payment_id
    HAVING COUNT(*) > 1
)
DELETE FROM payment_activations
WHERE
    razorpay_order_id IN (SELECT razorpay_order_id FROM duplicate_orders)
    OR razorpay_payment_id IN (
        SELECT razorpay_payment_id FROM duplicate_payments
    );

CREATE UNIQUE INDEX IF NOT EXISTS payment_activations_order_uidx
    ON payment_activations (razorpay_order_id)
    WHERE razorpay_order_id IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS payment_activations_payment_uidx
    ON payment_activations (razorpay_payment_id)
    WHERE razorpay_payment_id IS NOT NULL;
