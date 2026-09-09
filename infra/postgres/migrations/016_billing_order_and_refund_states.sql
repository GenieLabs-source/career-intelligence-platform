-- Bind refund webhook observations to their lifecycle state.
--
-- Migration 015 treated the first event for a Razorpay refund id as final.
-- Razorpay emits refund.created while processing may still be pending, followed
-- by refund.processed or refund.failed. Keep the unique refund id as the
-- idempotency key, but allow that one row to advance to a terminal state.

ALTER TABLE coupons
    ADD COLUMN IF NOT EXISTS reserved_plan TEXT;

-- Existing redeemed rows predate reserved_plan. Their immutable activation
-- ledger provides the exact plan/order/payment/person tuple needed to backfill
-- it without guessing from today's catalogue.
UPDATE coupons AS coupon
   SET reserved_plan = activation.plan
  FROM payment_activations AS activation
 WHERE coupon.reserved_plan IS NULL
   AND coupon.state = 'redeemed'
   AND coupon.razorpay_order_id = activation.razorpay_order_id
   AND coupon.razorpay_payment_id = activation.razorpay_payment_id
   AND coupon.redeemed_person_hash = activation.subject_id_hash
   AND coupon.paid_paise = activation.amount_paise;

COMMENT ON COLUMN coupons.razorpay_order_id IS
    'Immutable once checkout binds a payable order; bound reservations do not expire';

-- A database guard is required during the rolling ECS deployment, not just an
-- application predicate. A task from the previous release treats a reservation
-- held by the same person as reusable and would otherwise rewrite its timestamp
-- and price after a new task bound the first payable order, then return a second
-- unbound order. Let capture redeem the exact reservation and let refunds mark
-- it, but reject every attempt to re-hold, release, revoke, or rebind it.
CREATE OR REPLACE FUNCTION protect_bound_coupon_reservation()
RETURNS TRIGGER AS $$
BEGIN
    -- Previous-release tasks do not take the person-scoped application lock.
    -- Take it in the database whenever an UPDATE creates or refreshes a hold,
    -- then reject another live pre-order hold or any permanently bound order
    -- for that person. A mixed-version transaction can hold the coupon row
    -- before reaching this lock while a new task takes the locks in the other
    -- order; PostgreSQL may resolve that as a deadlock by aborting one checkout,
    -- which is fail-safe and preferable to issuing two discounted orders.
    IF NEW.state = 'reserved'
       AND NEW.reserved_person_hash IS NOT NULL
       AND (
           NEW.state IS DISTINCT FROM OLD.state
           OR NEW.reserved_person_hash IS DISTINCT FROM OLD.reserved_person_hash
           OR NEW.reserved_at IS DISTINCT FROM OLD.reserved_at
           OR NEW.list_paise IS DISTINCT FROM OLD.list_paise
           OR NEW.discount_paise IS DISTINCT FROM OLD.discount_paise
           OR NEW.paid_paise IS DISTINCT FROM OLD.paid_paise
       ) THEN
        PERFORM pg_advisory_xact_lock(
            hashtext('coupon:person:' || NEW.reserved_person_hash)
        );
        IF EXISTS (
            SELECT 1
              FROM coupons AS other
             WHERE other.code <> NEW.code
               AND other.reserved_person_hash = NEW.reserved_person_hash
               AND other.state = 'reserved'
               AND (
                   other.razorpay_order_id IS NOT NULL
                   OR other.reserved_plan IS NULL
                   OR other.reserved_at > now() - INTERVAL '30 minutes'
               )
        ) THEN
            RAISE EXCEPTION 'another coupon checkout is already in progress'
                USING ERRCODE = '23514';
        END IF;
    END IF;

    -- The previous release also refreshed a same-person reservation in place.
    -- That can create two payable orders before either is visible to the lazy
    -- compatibility bind. New code releases a stale unbound row to `available`
    -- first and then performs available -> reserved, so no current write relies
    -- on reserved -> reserved identity/price refreshes. Reject that old UPDATE
    -- at any age: an unrecorded Razorpay order has no matching expiry promise.
    IF OLD.razorpay_order_id IS NULL
       AND OLD.state = 'reserved'
       AND NEW.state = 'reserved'
       AND (
           NEW.reserved_person_hash IS DISTINCT FROM OLD.reserved_person_hash
           OR NEW.reserved_at IS DISTINCT FROM OLD.reserved_at
           OR NEW.list_paise IS DISTINCT FROM OLD.list_paise
           OR NEW.discount_paise IS DISTINCT FROM OLD.discount_paise
           OR NEW.paid_paise IS DISTINCT FROM OLD.paid_paise
       ) THEN
        RAISE EXCEPTION 'active coupon reservation cannot be refreshed in place'
            USING ERRCODE = '23514';
    END IF;

    -- Old operator code can issue reserved -> revoked without the new WHERE
    -- predicate. Preserve an active checkout during the overlap. Once the
    -- pre-order hold is stale it may be withdrawn; active reserved -> available
    -- remains allowed because that is how an old task releases a checkout when
    -- Razorpay order creation itself failed.
    IF OLD.razorpay_order_id IS NULL
       AND OLD.state = 'reserved'
       AND NEW.state = 'revoked'
       AND (
           OLD.reserved_plan IS NULL
           OR OLD.reserved_at > now() - INTERVAL '30 minutes'
       ) THEN
        RAISE EXCEPTION 'active coupon checkout cannot be revoked'
            USING ERRCODE = '23514';
    END IF;

    IF OLD.razorpay_order_id IS NULL THEN
        RETURN NEW;
    END IF;

    IF NEW.razorpay_order_id IS DISTINCT FROM OLD.razorpay_order_id
       OR NEW.reserved_person_hash IS DISTINCT FROM OLD.reserved_person_hash
       OR NEW.reserved_at IS DISTINCT FROM OLD.reserved_at
       OR (
           NEW.reserved_plan IS DISTINCT FROM OLD.reserved_plan
           AND NOT (
               OLD.reserved_plan IS NULL
               AND NEW.state = 'redeemed'
               AND EXISTS (
                   SELECT 1
                     FROM payment_activations AS activation
                    WHERE activation.subject_id_hash = NEW.redeemed_person_hash
                      AND activation.plan = NEW.reserved_plan
                      AND activation.razorpay_order_id = NEW.razorpay_order_id
                      AND activation.razorpay_payment_id = NEW.razorpay_payment_id
                      AND activation.amount_paise = NEW.paid_paise
               )
           )
       )
       OR NEW.list_paise IS DISTINCT FROM OLD.list_paise
       OR NEW.discount_paise IS DISTINCT FROM OLD.discount_paise
       OR NEW.paid_paise IS DISTINCT FROM OLD.paid_paise THEN
        RAISE EXCEPTION 'bound coupon order reservation is immutable'
            USING ERRCODE = '23514';
    END IF;

    IF OLD.state = 'reserved' AND NEW.state NOT IN ('reserved', 'redeemed') THEN
        RAISE EXCEPTION 'bound coupon order cannot be released or revoked'
            USING ERRCODE = '23514';
    END IF;
    IF OLD.state = 'redeemed' AND NEW.state <> 'redeemed' THEN
        RAISE EXCEPTION 'redeemed bound coupon cannot change state'
            USING ERRCODE = '23514';
    END IF;

    IF NEW.razorpay_payment_id IS DISTINCT FROM OLD.razorpay_payment_id
       AND NOT (
           OLD.state = 'reserved'
           AND NEW.state = 'redeemed'
           AND OLD.razorpay_payment_id IS NULL
           AND NEW.razorpay_payment_id IS NOT NULL
           AND NEW.redeemed_person_hash = OLD.reserved_person_hash
       ) THEN
        RAISE EXCEPTION 'bound coupon payment identity is immutable'
            USING ERRCODE = '23514';
    END IF;

    RETURN NEW;
END
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS coupons_bound_order_immutable ON coupons;
CREATE TRIGGER coupons_bound_order_immutable
BEFORE UPDATE ON coupons
FOR EACH ROW EXECUTE FUNCTION protect_bound_coupon_reservation();

ALTER TABLE payment_refunds
    -- `processed` is fail-closed for any legacy/unobserved row read by the
    -- activation guard. The trigger below rejects old-task inserts during the
    -- rolling deployment; new code always supplies the actual state explicitly.
    ADD COLUMN IF NOT EXISTS refund_status TEXT NOT NULL DEFAULT 'processed',
    ADD COLUMN IF NOT EXISTS processed_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS refund_amount_paise INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS lifecycle_observed BOOLEAN NOT NULL DEFAULT FALSE;

-- Migration 015 stored the payment's cumulative refunded total on each refund
-- row. Convert those snapshots into per-refund deltas for an accurate ledger,
-- while retaining the original cumulative snapshots used for access decisions.
-- For example, historical snapshots 400 and 1000 become individual refund
-- amounts 400 and 600, preserving a total of 1000.
WITH historical_amounts AS (
    SELECT id,
           GREATEST(
               amount_refunded_paise - COALESCE(
                   LAG(amount_refunded_paise) OVER (
                       PARTITION BY razorpay_payment_id
                       ORDER BY recorded_at, id
                   ),
                   0
               ),
               0
           ) AS individual_paise
      FROM payment_refunds
)
UPDATE payment_refunds AS refunds
   SET refund_amount_paise = historical_amounts.individual_paise
  FROM historical_amounts
 WHERE refunds.id = historical_amounts.id
   AND refunds.refund_amount_paise = 0;

-- Rows written by migration-015 code do not reveal whether refund.created or
-- refund.processed arrived first. Leave lifecycle_observed false so the first
-- post-upgrade terminal webhook reconciles the row; pending observations leave
-- the marker untouched. Reapplying a genuinely
-- processed legacy refund is safe: subscription and coupon updates are scoped
-- and idempotent. Freezing a pending legacy row would permanently miss access
-- revocation when its processed event arrives after deployment.

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
          FROM pg_constraint
         WHERE conname = 'payment_refunds_status_check'
           AND conrelid = 'payment_refunds'::regclass
    ) THEN
        ALTER TABLE payment_refunds
            ADD CONSTRAINT payment_refunds_status_check
            CHECK (refund_status IN ('pending', 'processed', 'failed'));
    END IF;
END
$$;

-- Refuse webhook writes from a previous app task during the rolling deploy.
-- That version cannot distinguish refund.created from refund.processed and
-- would revoke access while a refund is merely pending. The insert failure is
-- deliberate: Razorpay retries the webhook, and a new task writes the explicit
-- lifecycle_observed=TRUE state before performing any business side effect.
CREATE OR REPLACE FUNCTION require_observed_refund_lifecycle()
RETURNS TRIGGER AS $$
BEGIN
    IF NEW.lifecycle_observed IS NOT TRUE THEN
        RAISE EXCEPTION 'refund lifecycle state must be observed explicitly'
            USING ERRCODE = '23514';
    END IF;

    -- Serialize even an old activation task with the new refund transaction.
    -- Activation acquires these in the same order. Re-acquiring them in the new
    -- refund code is harmless; old refund code is rejected above.
    IF NEW.razorpay_order_id IS NOT NULL THEN
        PERFORM pg_advisory_xact_lock(
            hashtext('subscription:order:' || NEW.razorpay_order_id)
        );
    END IF;
    PERFORM pg_advisory_xact_lock(
        hashtext('subscription:payment:' || NEW.razorpay_payment_id)
    );
    RETURN NEW;
END
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS payment_refunds_require_lifecycle ON payment_refunds;
CREATE TRIGGER payment_refunds_require_lifecycle
BEFORE INSERT ON payment_refunds
FOR EACH ROW EXECUTE FUNCTION require_observed_refund_lifecycle();

-- A processed refund can commit before capture is routed to an old task. The
-- shared locks above make this check stable. New activation code handles this
-- in application logic; the trigger is the mixed-version fail-closed backstop.
CREATE OR REPLACE FUNCTION reject_fully_refunded_subscription_activation()
RETURNS TRIGGER AS $$
BEGIN
    -- Previous-release activation code does not take the application locks.
    -- Acquire the same subscription identities in lexical order before its
    -- full-refund check, so an uncommitted refund and an old activation cannot
    -- both observe the other as absent and commit contradictory state.
    IF NEW.status = 'active' AND NEW.razorpay_payment_id IS NOT NULL THEN
        IF NEW.razorpay_order_id IS NOT NULL THEN
            PERFORM pg_advisory_xact_lock(
                hashtext('subscription:order:' || NEW.razorpay_order_id)
            );
        END IF;
        PERFORM pg_advisory_xact_lock(
            hashtext('subscription:payment:' || NEW.razorpay_payment_id)
        );
        PERFORM pg_advisory_xact_lock(
            hashtext('subscription:person:' || NEW.person_id)
        );
    END IF;

    IF NEW.status = 'active'
       AND NEW.razorpay_payment_id IS NOT NULL
       AND NEW.amount_paise > 0
       AND EXISTS (
           SELECT 1
             FROM payment_refunds AS refund
            WHERE refund.razorpay_payment_id = NEW.razorpay_payment_id
              AND refund.refund_status = 'processed'
              AND refund.amount_refunded_paise >= NEW.amount_paise
       ) THEN
        RAISE EXCEPTION 'fully refunded payment cannot activate a subscription'
            USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS subscriptions_reject_refunded_activation ON subscriptions;
CREATE TRIGGER subscriptions_reject_refunded_activation
BEFORE INSERT OR UPDATE OF status, razorpay_payment_id, amount_paise
ON subscriptions
FOR EACH ROW EXECUTE FUNCTION reject_fully_refunded_subscription_activation();

-- Previous activation code inserts its immutable payment row before redeeming
-- a coupon. Complete the new plan field from that exact ledger tuple, and carry
-- any already-processed refund into the payout exclusion. This protects both
-- full and partial refund-before-capture orderings during the rolling overlap.
CREATE OR REPLACE FUNCTION reconcile_coupon_redemption_compatibility()
RETURNS TRIGGER AS $$
DECLARE
    activation_plan TEXT;
BEGIN
    IF NEW.state <> 'redeemed' THEN
        RETURN NEW;
    END IF;

    IF NEW.reserved_plan IS NULL THEN
        SELECT activation.plan
          INTO activation_plan
          FROM payment_activations AS activation
         WHERE activation.subject_id_hash = NEW.redeemed_person_hash
           AND activation.razorpay_order_id = NEW.razorpay_order_id
           AND activation.razorpay_payment_id = NEW.razorpay_payment_id
           AND activation.amount_paise = NEW.paid_paise
         LIMIT 1;
        NEW.reserved_plan := activation_plan;
    END IF;

    IF NEW.refunded_at IS NULL
       AND EXISTS (
           SELECT 1
             FROM payment_refunds AS refund
            WHERE refund.refund_status = 'processed'
              AND refund.subject_id_hash = NEW.redeemed_person_hash
              AND (
                  refund.razorpay_payment_id = NEW.razorpay_payment_id
                  OR refund.razorpay_order_id = NEW.razorpay_order_id
              )
       ) THEN
        NEW.refunded_at := now();
    END IF;
    RETURN NEW;
END
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS coupons_redemption_compatibility ON coupons;
CREATE TRIGGER coupons_redemption_compatibility
BEFORE UPDATE ON coupons
FOR EACH ROW EXECUTE FUNCTION reconcile_coupon_redemption_compatibility();

-- Once a coupon is bound or redeemed, even an old verifier must not activate a
-- different pre-existing discounted order for the same subject. The old
-- redeem UPDATE would affect zero rows after this insert and otherwise silently
-- extend access without partner attribution.
CREATE OR REPLACE FUNCTION reject_mismatched_coupon_activation()
RETURNS TRIGGER AS $$
BEGIN
    -- Old verification workers do not take the application coupon lock. Hold
    -- it before inspecting reservations so two legacy discounted activations
    -- for one person cannot both observe the other redemption as absent.
    PERFORM pg_advisory_xact_lock(
        hashtext('coupon:person:' || NEW.subject_id_hash)
    );

    IF EXISTS (
        SELECT 1
          FROM coupons AS coupon
         WHERE coupon.redeemed_person_hash = NEW.subject_id_hash
           AND coupon.reserved_plan = NEW.plan
           AND coupon.paid_paise = NEW.amount_paise
           AND coupon.state = 'redeemed'
           AND coupon.razorpay_order_id IS DISTINCT FROM NEW.razorpay_order_id
    ) OR EXISTS (
        SELECT 1
          FROM coupons AS coupon
         WHERE coupon.reserved_person_hash = NEW.subject_id_hash
           AND coupon.reserved_plan = NEW.plan
           AND coupon.paid_paise = NEW.amount_paise
           AND coupon.state = 'reserved'
           AND coupon.razorpay_order_id IS NOT NULL
           AND coupon.razorpay_order_id IS DISTINCT FROM NEW.razorpay_order_id
    ) OR (
        EXISTS (
            SELECT 1
              FROM coupons AS redeemed
             WHERE redeemed.redeemed_person_hash = NEW.subject_id_hash
               AND redeemed.state = 'redeemed'
        )
        AND EXISTS (
            SELECT 1
              FROM coupons AS reserved
             WHERE reserved.reserved_person_hash = NEW.subject_id_hash
               AND reserved.state = 'reserved'
               AND (
                   reserved.razorpay_order_id = NEW.razorpay_order_id
                   OR (
                       reserved.razorpay_order_id IS NULL
                       AND reserved.reserved_plan IS NULL
                       AND reserved.paid_paise = NEW.amount_paise
                   )
               )
        )
    ) THEN
        RAISE EXCEPTION 'payment order does not match bound coupon order'
            USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS payment_activations_coupon_order_guard
ON payment_activations;
CREATE TRIGGER payment_activations_coupon_order_guard
BEFORE INSERT ON payment_activations
FOR EACH ROW EXECUTE FUNCTION reject_mismatched_coupon_activation();
