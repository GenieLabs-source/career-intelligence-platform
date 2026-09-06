"""Recording refunds and, when they are full, taking access back.

Before this existed a refunded customer kept their plan: the webhook ignored
every event but payment.captured and order.paid, and nothing ever moved a
subscription off 'active'.

Two rules decide what happens, and both are deliberate:

A **partial** refund does not revoke anything. Refunding part of a charge is
usually a goodwill gesture, and cutting the customer off in the middle of the
period they have partly paid for turns an apology into a second injury. It is
recorded, and it stops the sale counting towards a partner's payout, but the
plan stays on.

A **full** refund revokes, and only against the subscription that this payment
actually bought. Someone who was refunded in March and bought again in June has
a subscription the March payment did not pay for; matching on the payment id is
what keeps the old refund from cancelling the new plan.
"""

from __future__ import annotations

import hashlib

from ..coaching.db import connect


def _subject_hash(person_id: str) -> str:
    """Match the hashing payment_activations and coupons already use."""
    return hashlib.sha256(person_id.encode()).hexdigest()


async def record_refund(
    *,
    person_id: str,
    plan: str,
    order_id: str | None,
    payment_id: str,
    refund_id: str,
    amount_paid_paise: int,
    amount_refunded_paise: int,
) -> dict:
    """Record one refund and revoke access if it settles the whole payment.

    Idempotent on Razorpay's refund id: a retried webhook inserts nothing the
    second time and returns `applied: False`, so a refund cannot be counted or
    acted on twice.
    """
    full_refund = int(amount_refunded_paise) >= int(amount_paid_paise) > 0
    subject = _subject_hash(person_id)

    conn = await connect()
    try:
        async with conn.transaction():
            # Same discipline as activation: lock every business identity before
            # deciding anything, so a webhook retry racing the first delivery
            # cannot both find no row and both act.
            for lock_key in sorted({
                f"refund:person:{person_id}",
                f"refund:payment:{payment_id}",
                f"refund:refund:{refund_id}",
            }):
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1))", lock_key,
                )

            inserted = await conn.fetchrow(
                """
                INSERT INTO payment_refunds
                  (razorpay_refund_id, razorpay_payment_id, razorpay_order_id,
                   subject_id_hash, plan, amount_paid_paise,
                   amount_refunded_paise, full_refund, access_revoked)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,FALSE)
                ON CONFLICT (razorpay_refund_id) DO NOTHING
                RETURNING id
                """,
                refund_id, payment_id, order_id, subject, plan,
                int(amount_paid_paise), int(amount_refunded_paise), full_refund,
            )
            if inserted is None:
                return {"applied": False, "revoked": False, "full_refund": full_refund}

            revoked = False
            if full_refund:
                # Only the subscription this payment bought. A later purchase
                # carries a different payment id and is left alone.
                revocation = await conn.fetchrow(
                    """
                    UPDATE subscriptions
                       SET status = 'refunded',
                           expires_at = now(),
                           updated_at = now()
                     WHERE person_id = $1
                       AND razorpay_payment_id = $2
                       AND status = 'active'
                    RETURNING person_id
                    """,
                    person_id, payment_id,
                )
                revoked = revocation is not None
                if revoked:
                    # Record what actually happened, not what was intended: a
                    # full refund against an already-inactive subscription
                    # revokes nothing, and the ledger should say so.
                    await conn.execute(
                        "UPDATE payment_refunds SET access_revoked = TRUE "
                        "WHERE id = $1",
                        inserted["id"],
                    )

            # The code stays spent either way - it was used, and it cannot go
            # back into the partner's pool - but a refunded sale must stop
            # counting towards what that partner is owed.
            await conn.execute(
                """
                UPDATE coupons
                   SET refunded_at = now()
                 WHERE razorpay_payment_id = $1
                   AND refunded_at IS NULL
                """,
                payment_id,
            )
            return {
                "applied": True,
                "revoked": revoked,
                "full_refund": full_refund,
            }
    finally:
        try:
            await conn.close()
        except Exception:  # noqa: BLE001
            pass
