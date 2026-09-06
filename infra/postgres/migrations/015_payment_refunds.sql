-- Refunds.
--
-- Until this existed, a refunded customer kept their plan: the webhook ignored
-- every event except payment.captured and order.paid, and nothing anywhere ever
-- moved a subscription off 'active'. The money went back and the access stayed.
--
-- A refund is recorded whether or not it revokes anything, because a partial
-- refund is still a fact about the sale worth keeping. `access_revoked` records
-- what was actually decided at the time rather than leaving it to be re-derived
-- from amounts later.

CREATE TABLE IF NOT EXISTS payment_refunds (
    id UUID DEFAULT uuid_generate_v4() PRIMARY KEY,
    -- Razorpay's own refund id. UNIQUE is the idempotency: a retried webhook
    -- inserts nothing the second time, so a refund cannot be applied twice.
    razorpay_refund_id TEXT NOT NULL UNIQUE,
    razorpay_payment_id TEXT NOT NULL,
    razorpay_order_id TEXT,
    -- Hashed for the same reason payment_activations hashes it: this is a
    -- commercial ledger, not a place that needs to name a customer.
    subject_id_hash TEXT NOT NULL,
    plan TEXT NOT NULL,
    amount_paid_paise INTEGER NOT NULL,
    amount_refunded_paise INTEGER NOT NULL,
    full_refund BOOLEAN NOT NULL,
    access_revoked BOOLEAN NOT NULL,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS payment_refunds_payment_idx
    ON payment_refunds (razorpay_payment_id);

CREATE INDEX IF NOT EXISTS payment_refunds_subject_idx
    ON payment_refunds (subject_id_hash, recorded_at DESC);

-- subscriptions.status is plain TEXT with no constraint, so 'refunded' needs no
-- schema change to become a valid value. get_status treats anything that is not
-- 'active' as free, so setting it revokes access on its own; activate_plan sets
-- it back to 'active' if the person buys again.

-- A refunded coupon stays spent - the code was used and cannot go back in the
-- partner's pool - but it must stop counting towards what the partner is owed.
ALTER TABLE coupons
    ADD COLUMN IF NOT EXISTS refunded_at TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS coupons_refunded_idx
    ON coupons (refunded_at) WHERE refunded_at IS NOT NULL;
