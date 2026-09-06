-- Partner referral coupons.
--
-- Codes are issued individually and single-use: a partner is handed a batch of
-- distinct codes, and how many of that batch were redeemed is what decides what
-- the partner is owed. Because each code redeems exactly once, a coupon row IS
-- its own redemption record - there is no separate redemptions table and no use
-- counter to keep in step with reality.
--
-- The code itself carries no partner signal. A customer holding one must not be
-- able to tell which partner it came from, or that other partners exist, so
-- ownership lives here and nowhere else.

CREATE TABLE IF NOT EXISTS coupon_partners (
    id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    -- Short internal handle used on the command line ("RAVI"). Never appears in
    -- a coupon code; it exists so batches are addressed by something stable
    -- rather than by a display name someone will eventually retype differently.
    reference TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    contact TEXT,
    active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS coupons (
    code TEXT PRIMARY KEY,
    partner_id UUID NOT NULL REFERENCES coupon_partners(id),
    -- One issuing run. Ten codes handed to a partner in September and five more
    -- in November are otherwise indistinguishable in the report.
    batch_id TEXT NOT NULL,

    percent_off INTEGER NOT NULL DEFAULT 0,
    flat_paise_off INTEGER NOT NULL DEFAULT 0,
    -- NULL means every plan; otherwise the plan ids this code is good for.
    plans TEXT[],
    expires_at TIMESTAMPTZ NOT NULL,

    -- available -> reserved (checkout started) -> redeemed (payment captured).
    -- A reservation that is never paid for stops blocking the code after
    -- COUPON_RESERVATION_MINUTES; see brain_api/billing/coupons.py.
    state TEXT NOT NULL DEFAULT 'available'
        CHECK (state IN ('available', 'reserved', 'redeemed', 'revoked')),

    reserved_person_hash TEXT,
    reserved_at TIMESTAMPTZ,

    -- Person ids are stored hashed here for the same reason they are in
    -- payment_activations: this table is a commercial ledger, not a place that
    -- needs to be able to name a customer.
    redeemed_person_hash TEXT,
    redeemed_at TIMESTAMPTZ,
    razorpay_order_id TEXT,
    razorpay_payment_id TEXT,

    -- All three amounts are kept so a payout can be computed on whichever basis
    -- is agreed later without going back to Razorpay to reconstruct it.
    list_paise INTEGER,
    discount_paise INTEGER,
    paid_paise INTEGER,

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- A person may redeem at most one coupon, ever. Enforced here rather than in
-- application code so a race between two concurrent checkouts cannot let the
-- same customer be claimed by two partners.
CREATE UNIQUE INDEX IF NOT EXISTS coupons_one_per_person_uidx
    ON coupons (redeemed_person_hash)
    WHERE redeemed_person_hash IS NOT NULL;

-- A payment is traced back to the code that discounted it.
CREATE UNIQUE INDEX IF NOT EXISTS coupons_razorpay_order_uidx
    ON coupons (razorpay_order_id)
    WHERE razorpay_order_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS coupons_partner_state_idx
    ON coupons (partner_id, state);

CREATE INDEX IF NOT EXISTS coupons_batch_idx
    ON coupons (batch_id);
