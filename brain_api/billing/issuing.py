"""Creating partners, issuing coupon batches, and reporting what was redeemed.

This is the side of coupons only the operator sees. It never runs from a
browser: the endpoints that reach it sit behind the internal shared secret, and
the command line in scripts/coupons.py is the intended way in.

Issuing is deliberately not idempotent - asking for ten codes twice gives twenty
codes, because that is what was asked. What makes a mistake recoverable is the
batch: every run is stamped with one, so a batch issued in error can be revoked
as a unit instead of code by code.
"""

from __future__ import annotations

from datetime import datetime, timezone
import secrets

from .coupons import (
    CODE_ALPHABET,
    MINIMUM_CHARGE_PAISE,
    RESERVATION_MINUTES,
    Coupon,
    apply,
    format_code,
    generate_code,
)
from .store import PLANS


class IssuingError(ValueError):
    """A partner or batch cannot be created as asked."""


MAX_BATCH = 500


def _new_batch_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    suffix = "".join(secrets.choice(CODE_ALPHABET) for _ in range(4))
    return f"{stamp}-{suffix}"


async def create_partner(conn, *, reference: str, name: str, contact: str | None) -> dict:
    """Register a partner. `reference` is the handle used on the command line."""
    handle = "".join(str(reference or "").split()).upper()
    if not handle:
        raise IssuingError("A partner reference is required.")
    if not str(name or "").strip():
        raise IssuingError("A partner name is required.")

    existing = await conn.fetchrow(
        "SELECT reference FROM coupon_partners WHERE reference = $1", handle,
    )
    if existing is not None:
        raise IssuingError(f"Partner {handle} already exists.")

    row = await conn.fetchrow(
        """
        INSERT INTO coupon_partners (reference, name, contact)
        VALUES ($1, $2, $3)
        RETURNING id, reference, name, contact, active, created_at
        """,
        handle, str(name).strip(), (contact or "").strip() or None,
    )
    return dict(row)


async def issue_batch(
    conn,
    *,
    reference: str,
    count: int,
    percent_off: int = 0,
    flat_paise_off: int = 0,
    plans: list[str] | None = None,
    expires_at: datetime,
) -> dict:
    """Create `count` single-use codes for a partner and return them.

    Every code in a batch carries the same terms. The discount is checked
    against the cheapest plan it is valid for before anything is written: a
    coupon that would drive a real purchase below the minimum charge is a coupon
    that fails at checkout, and finding that out then - after it has been handed
    to a partner and passed to a customer - is far worse than failing here.
    """
    handle = "".join(str(reference or "").split()).upper()
    partner = await conn.fetchrow(
        "SELECT id, reference, name FROM coupon_partners WHERE reference = $1",
        handle,
    )
    if partner is None:
        raise IssuingError(f"No partner {handle}. Create the partner first.")

    if not 1 <= int(count) <= MAX_BATCH:
        raise IssuingError(f"Issue between 1 and {MAX_BATCH} codes at a time.")
    if percent_off and not 0 < int(percent_off) <= 100:
        raise IssuingError("A percentage discount must be between 1 and 100.")
    if percent_off and flat_paise_off:
        raise IssuingError("Give a percentage or a flat discount, not both.")
    if not percent_off and not flat_paise_off:
        raise IssuingError("A coupon with no discount would do nothing.")

    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at <= datetime.now(timezone.utc):
        raise IssuingError("The expiry date must be in the future.")

    if plans:
        unknown = sorted(set(plans) - set(PLANS))
        if unknown:
            raise IssuingError(f"Unknown plan(s): {', '.join(unknown)}.")

    # Would this actually work at checkout? Test it against the cheapest plan it
    # covers, which is where a flat discount is most likely to fall through.
    covered = plans or list(PLANS)
    cheapest = min(PLANS[p]["amount_paise"] for p in covered)
    trial = Coupon(
        code="TRIAL", percent_off=int(percent_off), flat_paise_off=int(flat_paise_off),
    )
    try:
        apply(cheapest, trial)
    except Exception as exc:  # noqa: BLE001 - CouponError, re-raised in our terms
        raise IssuingError(
            f"That discount leaves less than the {MINIMUM_CHARGE_PAISE} paise "
            f"minimum on the cheapest plan it covers (₹{cheapest // 100:,})."
        ) from exc

    batch_id = _new_batch_id()
    issued: list[str] = []
    # Collisions are vanishingly unlikely but the unique index, not chance, is
    # what decides: keep going until the requested number of rows actually land.
    attempts = 0
    while len(issued) < int(count):
        attempts += 1
        if attempts > int(count) * 10 + 50:  # pragma: no cover - defensive
            raise IssuingError("Could not generate unique codes; try again.")
        code = generate_code()
        written = await conn.fetchrow(
            """
            INSERT INTO coupons
              (code, partner_id, batch_id, percent_off, flat_paise_off, plans,
               expires_at)
            VALUES ($1,$2,$3,$4,$5,$6,$7)
            ON CONFLICT (code) DO NOTHING
            RETURNING code
            """,
            code, partner["id"], batch_id, int(percent_off), int(flat_paise_off),
            list(plans) if plans else None, expires_at,
        )
        if written is not None:
            issued.append(written["code"])

    return {
        "partner": {"reference": partner["reference"], "name": partner["name"]},
        "batch_id": batch_id,
        "expires_at": expires_at,
        "percent_off": int(percent_off),
        "flat_paise_off": int(flat_paise_off),
        "plans": list(plans) if plans else None,
        "codes": [format_code(code) for code in issued],
    }


async def partner_totals(conn) -> list[dict]:
    """Issued and redeemed counts per partner - what a payout is worked out from.

    A refunded sale is excluded from `redeemed` and from `collected_paise`, and
    counted separately: the money went back, so the partner is not owed for it.
    It stays visible rather than silently vanishing, because a partner whose
    numbers drop between two reports deserves an answer.
    """
    rows = await conn.fetch(
        """
        SELECT p.reference, p.name, p.active,
               COUNT(c.code) AS issued,
               COUNT(*) FILTER (
                   WHERE c.state = 'redeemed' AND c.refunded_at IS NULL
               ) AS redeemed,
               COUNT(*) FILTER (WHERE c.refunded_at IS NOT NULL) AS refunded,
               COUNT(*) FILTER (WHERE c.state = 'available') AS available,
               COUNT(*) FILTER (WHERE c.state = 'revoked') AS revoked,
               COALESCE(SUM(c.paid_paise) FILTER (
                   WHERE c.state = 'redeemed' AND c.refunded_at IS NULL
               ), 0) AS collected_paise
          FROM coupon_partners p
          LEFT JOIN coupons c ON c.partner_id = p.id
         GROUP BY p.reference, p.name, p.active
         ORDER BY p.reference
        """
    )
    return [dict(row) for row in rows]


async def partner_detail(conn, *, reference: str) -> list[dict]:
    """Every code issued to one partner, with what became of it."""
    handle = "".join(str(reference or "").split()).upper()
    rows = await conn.fetch(
        """
        SELECT c.code, c.batch_id, c.state, c.percent_off, c.flat_paise_off,
               c.plans, c.expires_at, c.redeemed_at, c.refunded_at, c.paid_paise,
               c.razorpay_payment_id
          FROM coupons c
          JOIN coupon_partners p ON p.id = c.partner_id
         WHERE p.reference = $1
         ORDER BY c.batch_id, c.code
        """,
        handle,
    )
    return [dict(row, code=format_code(row["code"])) for row in rows]


async def revoke(conn, *, batch_id: str | None = None, code: str | None = None) -> int:
    """Withdraw unredeemed codes. A redeemed code is left alone - it was already
    honoured, and rewriting that would falsify what a partner is owed. An active
    checkout is left alone too: even an older app task may already have created
    a payable order before the operator's request arrives."""
    if bool(batch_id) == bool(code):
        raise IssuingError("Revoke either a batch or a single code.")
    if batch_id:
        rows = await conn.fetch(
            """
            UPDATE coupons SET state = 'revoked'
             WHERE batch_id = $1
               AND (
                    state = 'available'
                    OR (
                        state = 'reserved'
                        AND razorpay_order_id IS NULL
                        AND reserved_plan IS NOT NULL
                        AND reserved_at <= now() - make_interval(mins => $2)
                    )
               )
            RETURNING code
            """,
            batch_id,
            RESERVATION_MINUTES,
        )
    else:
        from .coupons import normalize
        rows = await conn.fetch(
            """
            UPDATE coupons SET state = 'revoked'
             WHERE code = $1
               AND (
                    state = 'available'
                    OR (
                        state = 'reserved'
                        AND razorpay_order_id IS NULL
                        AND reserved_plan IS NOT NULL
                        AND reserved_at <= now() - make_interval(mins => $2)
                    )
               )
            RETURNING code
            """,
            normalize(code),
            RESERVATION_MINUTES,
        )
    return len(rows)
