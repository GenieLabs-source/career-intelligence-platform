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


_REFUND_STATES = frozenset({"pending", "processed", "failed"})


def _subject_hash(person_id: str) -> str:
    """Match the hashing payment_activations and coupons already use."""
    return hashlib.sha256(person_id.encode()).hexdigest()


async def _compensate_failed_legacy_refund(
    conn,
    *,
    person_id: str,
    payment_id: str,
    subject_id_hash: str,
    plan: str,
) -> bool:
    """Undo v015's eager effects once its refund is observed to have failed.

    An unobserved migration row initially says ``processed`` because that is the
    safe assumption until Razorpay supplies a terminal event. Other such rows
    therefore continue to preserve their effects; when each is observed failed,
    the last one removes the stale effect. Payout exclusion and access revocation
    are evaluated separately because any processed partial refund requires the
    former, while only a cumulative full refund requires the latter.
    """
    processed_effects = await conn.fetchrow(
        """
        SELECT EXISTS (
                   SELECT 1
                     FROM payment_refunds AS refund
                    WHERE refund.razorpay_payment_id = $1
                      AND refund.subject_id_hash = $2
                      AND refund.refund_status = 'processed'
               ) AS has_processed_refund,
               EXISTS (
                   SELECT 1
                     FROM payment_refunds AS refund
                    WHERE refund.razorpay_payment_id = $1
                      AND refund.subject_id_hash = $2
                      AND refund.refund_status = 'processed'
                      AND refund.amount_paid_paise > 0
                      AND refund.amount_refunded_paise
                          >= refund.amount_paid_paise
               ) AS has_processed_full_refund
        """,
        payment_id,
        subject_id_hash,
    )
    has_processed_refund = bool(processed_effects["has_processed_refund"])
    has_processed_full_refund = bool(
        processed_effects["has_processed_full_refund"]
    )

    if not has_processed_refund:
        await conn.execute(
            """
            UPDATE coupons
               SET refunded_at = NULL
             WHERE razorpay_payment_id = $1
               AND (
                    redeemed_person_hash = $2
                    OR reserved_person_hash = $2
               )
               AND refunded_at IS NOT NULL
            """,
            payment_id,
            subject_id_hash,
        )

    if not has_processed_full_refund:
        # Migration 015 replaced the old expiry with `now()`, so the remaining
        # entitlement cannot be reconstructed exactly. Restore one bounded plan
        # period from reconciliation rather than leaving a paid customer locked
        # out after Razorpay confirms that no full refund settled. Check the
        # payment-wide subscription state instead of the current row's
        # access_revoked flag: with multiple legacy snapshots, an earlier row
        # may have performed the revocation while this last failing row did not.
        from .store import PLANS

        period_days = int(PLANS.get(plan, {}).get("period_days", 30))
        restored = await conn.fetchrow(
            """
            UPDATE subscriptions
               SET status = 'active',
                   expires_at = GREATEST(COALESCE(expires_at, now()), now())
                                + make_interval(days => $3),
                   updated_at = now()
             WHERE person_id = $1
               AND razorpay_payment_id = $2
               AND status = 'refunded'
               AND NOT EXISTS (
                   SELECT 1
                     FROM payment_refunds AS refund
                    WHERE refund.razorpay_payment_id = $2
                      AND refund.refund_status = 'processed'
                      AND refund.amount_paid_paise > 0
                      AND refund.amount_refunded_paise
                          >= refund.amount_paid_paise
               )
            RETURNING person_id
            """,
            person_id,
            payment_id,
            period_days,
        )
        return restored is not None
    return False


async def record_refund(
    *,
    person_id: str,
    plan: str,
    order_id: str | None,
    payment_id: str,
    refund_id: str,
    refund_status: str,
    amount_paid_paise: int,
    refund_amount_paise: int,
    amount_refunded_paise: int,
) -> dict:
    """Record one refund transition and apply it only once it is processed.

    Razorpay can emit `refund.created` before the money has moved. Those pending
    rows are useful commercial history, but they must not revoke access or
    affect partner payout. A later processed transition for the same refund id
    is applied exactly once; duplicates and failed transitions have no business
    side effects. `refund_amount_paise` is this refund's ledger amount;
    `amount_refunded_paise` is the freshly fetched payment-wide cumulative
    amount used to decide whether access should be revoked.
    """
    state = str(refund_status or "").strip().lower()
    if state not in _REFUND_STATES:
        raise ValueError("unknown refund status")

    paid_paise = int(amount_paid_paise)
    refund_paise = int(refund_amount_paise)
    refunded_snapshot_paise = int(amount_refunded_paise)
    full_refund = False
    subject = _subject_hash(person_id)

    conn = await connect()
    try:
        async with conn.transaction():
            # Same discipline as activation: lock every business identity before
            # deciding anything, so a webhook retry racing the first delivery
            # cannot both find no row and both act.
            lock_keys = {
                f"refund:refund:{refund_id}",
                f"subscription:person:{person_id}",
                f"subscription:payment:{payment_id}",
            }
            if order_id:
                lock_keys.add(f"subscription:order:{order_id}")
            for lock_key in sorted(lock_keys):
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1))", lock_key,
                )

            existing = await conn.fetchrow(
                """
                SELECT id, razorpay_payment_id, razorpay_order_id,
                       subject_id_hash, plan, refund_status, processed_at,
                       full_refund, access_revoked, lifecycle_observed
                  FROM payment_refunds
                 WHERE razorpay_refund_id = $1
                 FOR UPDATE
                """,
                refund_id,
            )

            if existing is not None:
                legacy_terminal_failure = (
                    not existing["lifecycle_observed"] and state == "failed"
                )
                same_refund = (
                    existing["razorpay_payment_id"] == payment_id
                    and (existing["razorpay_order_id"] or None)
                    == (order_id or None)
                    and existing["subject_id_hash"] == subject
                    and existing["plan"] == plan
                )
                if not same_refund:
                    raise ValueError("refund id is already bound to another payment")

                # Migration-015 rows have no lifecycle evidence. A delayed
                # created/pending event must neither downgrade their
                # rolling-deploy-safe `processed` default nor consume the one
                # reconciliation opportunity. Wait for a terminal observation.
                if not existing["lifecycle_observed"] and state == "pending":
                    return {
                        "applied": False,
                        "revoked": False,
                        "full_refund": False,
                    }

                # Once processed, this refund is immutable. This is the
                # idempotency boundary for duplicate processed webhooks.
                if (
                    existing["lifecycle_observed"]
                    and (
                        existing["refund_status"] == "processed"
                        or existing["processed_at"] is not None
                    )
                ):
                    return {
                        "applied": False,
                        "revoked": False,
                        "full_refund": bool(existing["full_refund"]),
                    }

                # Do not let a delayed `created` event move a failed refund back
                # to pending. A genuine processed event may still supersede
                # either non-terminal state.
                if state == "pending" and existing["refund_status"] == "failed":
                    return {
                        "applied": False,
                        "revoked": False,
                        "full_refund": full_refund,
                    }
                if (
                    not existing["lifecycle_observed"]
                    or state != existing["refund_status"]
                    or state == "processed"
                ):
                    await conn.execute(
                        """
                        UPDATE payment_refunds
                           SET refund_status = $2,
                               amount_paid_paise = $3,
                               amount_refunded_paise = $4,
                               refund_amount_paise = $5,
                               full_refund = FALSE,
                               access_revoked = CASE WHEN $2 = 'failed'
                                                     THEN FALSE
                                                     ELSE access_revoked END,
                               lifecycle_observed = TRUE,
                               processed_at = CASE WHEN $2 = 'processed'
                                                   THEN now() ELSE NULL END
                         WHERE id = $1
                        """,
                        existing["id"], state, paid_paise,
                        refunded_snapshot_paise, refund_paise,
                    )
                row_id = existing["id"]
            else:
                inserted = await conn.fetchrow(
                    """
                    INSERT INTO payment_refunds
                      (razorpay_refund_id, razorpay_payment_id, razorpay_order_id,
                       subject_id_hash, plan, amount_paid_paise,
                       amount_refunded_paise, refund_amount_paise, full_refund,
                       access_revoked, refund_status, lifecycle_observed,
                       processed_at)
                    VALUES (
                      $1,$2,$3,$4,$5,$6,$7,$8,FALSE,FALSE,$9,TRUE,
                      CASE WHEN $9 = 'processed' THEN now() ELSE NULL END
                    )
                    RETURNING id
                    """,
                    refund_id, payment_id, order_id, subject, plan,
                    paid_paise, refunded_snapshot_paise, refund_paise, state,
                )
                row_id = inserted["id"]

            if state != "processed":
                access_restored = False
                if existing is not None and legacy_terminal_failure:
                    access_restored = await _compensate_failed_legacy_refund(
                        conn,
                        person_id=person_id,
                        payment_id=payment_id,
                        subject_id_hash=subject,
                        plan=plan,
                    )
                result = {
                    "applied": False,
                    "revoked": False,
                    "full_refund": full_refund,
                }
                if access_restored:
                    result["access_restored"] = True
                return result

            # Several processed partial refunds can add up to a full one, and a
            # webhook may be delayed or missed. The freshly fetched payment's
            # cumulative total is Razorpay's authoritative answer; the current
            # refund entity's amount is stored separately for ledger accuracy.
            full_refund = refunded_snapshot_paise >= paid_paise > 0
            await conn.execute(
                "UPDATE payment_refunds SET full_refund = $2 WHERE id = $1",
                row_id,
                full_refund,
            )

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
                        row_id,
                    )

            # The code stays spent either way - it was used, and it cannot go
            # back into the partner's pool - but a refunded sale must stop
            # counting towards what that partner is owed. A processed refund
            # can arrive before capture activates/redeems the coupon, so match
            # the immutable order reservation as a fallback while its payment
            # id is still NULL. The order index is unique and the person hash
            # prevents a mismatched refund from touching another reservation.
            await conn.execute(
                """
                UPDATE coupons
                   SET refunded_at = now()
                 WHERE (
                        razorpay_payment_id = $1
                        OR (
                            razorpay_payment_id IS NULL
                            AND razorpay_order_id = $2
                            AND reserved_person_hash = $3
                        )
                       )
                   AND refunded_at IS NULL
                """,
                payment_id, order_id, subject,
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
