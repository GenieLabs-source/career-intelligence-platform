from __future__ import annotations

from datetime import datetime, timezone
import hashlib

from ..coaching.db import connect
from ..privacy_erasure import person_write_allowed

# Plan catalogue. Amounts in paise (Rs 1 = 100 paise). This is the authority for
# what a customer is charged: ui/pricing.html and ui/product/pricing.html render
# these values and only fall back to their own hardcoded figures if the request
# fails, so a change here must be mirrored there or the page will advertise one
# price and charge another.
#
# Monthly: Starter Rs 599, Premium Rs 1,499, Pro Rs 2,999.
# Annual is twelve monthly payments less 20%, which is the discount both pricing
# pages state. Keep that relationship when changing a monthly price.
#
# An earlier comment here advertised a ~33% annual discount that was never
# implemented; the 20% figure is what the code has always charged.
PLANS = {
    "starter":        {"name": "Starter",        "amount_paise":  59900, "currency": "INR", "period_days":  30,
                       "period": "monthly", "tagline": "Get serious about your career"},
    "starter_annual": {"name": "Starter Annual", "amount_paise": 575000, "currency": "INR", "period_days": 365,
                       "period": "annual", "base_plan": "starter", "tagline": "Get serious about your career"},
    "premium":        {"name": "Premium",        "amount_paise": 149900, "currency": "INR", "period_days":  30,
                       "period": "monthly", "tagline": "For active job seekers"},
    "premium_annual": {"name": "Premium Annual", "amount_paise":1439000, "currency": "INR", "period_days": 365,
                       "period": "annual", "base_plan": "premium", "tagline": "For active job seekers"},
    "pro":            {"name": "Pro",            "amount_paise": 299900, "currency": "INR", "period_days":  30,
                       "period": "monthly", "tagline": "Full career intelligence"},
    "pro_annual":     {"name": "Pro Annual",     "amount_paise":2879000, "currency": "INR", "period_days": 365,
                       "period": "annual", "base_plan": "pro", "tagline": "Full career intelligence"},
}


class SubscriptionStoreUnavailable(RuntimeError):
    """Subscription state could not be read from its authoritative store."""


def _subject_hash(person_id: str) -> str:
    return hashlib.sha256(person_id.encode()).hexdigest()


async def activate_plan(*, person_id: str, plan: str, order_id: str, payment_id: str,
                        amount_paise: int, currency: str,
                        coupon_code: str | None = None) -> bool:
    """Activate a verified payment once; exact replays leave expiry unchanged.

    Returns False both for an exact replay and when a processed full refund won
    the race before capture. In the latter case the immutable payment record is
    still written, but no subscription access is granted.

    `amount_paise` is what was actually charged, which is below the list price
    when a coupon was used - this is the commercial record, so it has to be the
    real figure rather than what the plan costs.

    `coupon_code`, when given, is redeemed in the same transaction as the
    activation: a partner is credited exactly when the plan they sold turns on,
    never separately from it. An exact replay returns before this point, so a
    retried webhook cannot credit the partner twice.
    """
    period = PLANS.get(plan, {}).get("period_days", 30)
    conn = await connect()
    try:
        async with conn.transaction():
            if not await person_write_allowed(conn, person_id):
                raise ValueError("account has been erased")

            # Verification and Razorpay webhooks can arrive concurrently. Lock
            # every business identity before checking for an existing claim so a
            # no-row race cannot activate the same payment twice.
            lock_keys = sorted({
                f"subscription:person:{person_id}",
                f"subscription:order:{order_id}",
                f"subscription:payment:{payment_id}",
            })
            for lock_key in lock_keys:
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1))",
                    lock_key,
                )

            existing = await conn.fetchrow(
                """
                SELECT subject_id_hash, plan, razorpay_order_id, razorpay_payment_id,
                       amount_paise, currency
                FROM payment_activations
                WHERE razorpay_payment_id=$1 OR razorpay_order_id=$2
                FOR UPDATE
                """,
                payment_id,
                order_id,
            )
            if existing:
                exact_replay = (
                    existing["subject_id_hash"] == _subject_hash(person_id)
                    and existing["plan"] == plan
                    and existing["razorpay_order_id"] == order_id
                    and existing["razorpay_payment_id"] == payment_id
                    and int(existing["amount_paise"] or 0) == int(amount_paise)
                    and str(existing["currency"] or "").upper() == str(currency).upper()
                )
                if exact_replay:
                    return False
                raise ValueError("payment or order has already been used")

            # A processed full refund can race ahead of payment.captured. Both
            # paths hold the same subscription identity locks, so this check is
            # stable until commit. Claim the payment ids below, but never turn
            # on access for money Razorpay has already returned.
            processed_refund = await conn.fetchrow(
                """
                SELECT amount_refunded_paise
                  FROM payment_refunds
                 WHERE razorpay_payment_id = $1
                   AND refund_status = 'processed'
                 ORDER BY amount_refunded_paise DESC
                 LIMIT 1
                """,
                payment_id,
            )
            already_fully_refunded = (
                processed_refund is not None
                and int(processed_refund["amount_refunded_paise"] or 0)
                >= int(amount_paise)
                and int(amount_paise) > 0
            )

            await conn.execute(
                """
                INSERT INTO payment_activations
                  (subject_id_hash, plan, razorpay_order_id, razorpay_payment_id,
                   amount_paise, currency)
                VALUES ($1,$2,$3,$4,$5,$6)
                """,
                _subject_hash(person_id),
                plan,
                order_id,
                payment_id,
                amount_paise,
                currency,
            )
            if already_fully_refunded:
                if coupon_code:
                    from .coupons import redeem
                    await redeem(
                        conn,
                        code=coupon_code,
                        person_id=person_id,
                        order_id=order_id,
                        payment_id=payment_id,
                    )
                    await conn.execute(
                        """
                        UPDATE coupons
                           SET refunded_at = now()
                         WHERE razorpay_payment_id = $1
                           AND refunded_at IS NULL
                        """,
                        payment_id,
                    )
                return False
            await conn.execute(
                """
                INSERT INTO subscriptions
                  (person_id, plan, status, razorpay_order_id, razorpay_payment_id,
                   amount_paise, currency, started_at, expires_at, updated_at)
                VALUES (
                  $1,$2,'active',$3,$4,$5,$6, now(),
                  now() + make_interval(days => $7),
                  now()
                )
                ON CONFLICT (person_id) DO UPDATE SET
                  plan=$2, status='active', razorpay_order_id=$3, razorpay_payment_id=$4,
                  amount_paise=$5, currency=$6, started_at=now(),
                  expires_at=GREATEST(
                    COALESCE(subscriptions.expires_at, now()),
                    now()
                  ) + make_interval(days => $7),
                  updated_at=now()
                """,
                person_id, plan, order_id, payment_id, amount_paise, currency, period,
            )
            if coupon_code:
                from .coupons import redeem
                await redeem(
                    conn,
                    code=coupon_code,
                    person_id=person_id,
                    order_id=order_id,
                    payment_id=payment_id,
                )
                # A processed partial refund may have arrived before capture.
                # It does not block access, but the redeemed sale must still be
                # excluded from partner payout. This also closes the rolling-
                # deploy case where the old task returned an unbound order, so
                # refund handling could not yet locate the coupon by order id.
                if processed_refund is not None:
                    await conn.execute(
                        """
                        UPDATE coupons
                           SET refunded_at = now()
                         WHERE razorpay_payment_id = $1
                           AND refunded_at IS NULL
                        """,
                        payment_id,
                    )
            return True
    finally:
        await conn.close()


async def get_status(person_id: str) -> dict:
    """Current plan for feature-gating; only a genuine missing row is free."""
    try:
        conn = await connect()
    except Exception as exc:
        raise SubscriptionStoreUnavailable(
            "subscription store is unavailable"
        ) from exc
    try:
        try:
            row = await conn.fetchrow(
                "SELECT plan, status, expires_at FROM subscriptions WHERE person_id=$1",
                person_id,
            )
        except Exception as exc:
            raise SubscriptionStoreUnavailable(
                "subscription status could not be loaded"
            ) from exc
        if not row:
            return {"plan": "free", "status": "none"}
        active = row["status"] == "active" and (
            row["expires_at"] is None or row["expires_at"] > datetime.now(timezone.utc)
        )
        return {
            "plan": row["plan"] if active else "free",
            "status": "active" if active else "expired",
            "expires_at": row["expires_at"].isoformat() if row["expires_at"] else None,
        }
    finally:
        try:
            await conn.close()
        except Exception:
            pass
