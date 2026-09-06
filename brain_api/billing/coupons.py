"""Partner referral coupons.

Codes are issued to partners in batches and are single-use. Because a code
redeems exactly once, a coupon row is its own redemption record: the partner
report is a count over `coupons`, not a join against a ledger that could fall
out of step.

A code that is not recognised is *rejected*, never ignored. Silently charging
full price after someone typed a coupon is the worst available behaviour - the
customer believes they got a discount and only finds out on the statement. An
unknown code stops checkout with a message instead.

The code carries no partner signal. A customer holding one must not be able to
work out which partner it came from, so ownership lives in the database and the
printed code is opaque: a fixed `STAR-` prefix shared by every code, then eight
characters of randomness. Codes are stored without the hyphen - the form
`normalize` produces - and printed with it.

Discounts are computed in paise and clamped so a coupon can never produce a
negative or zero-rupee order, which Razorpay would reject anyway.

Amounts are only ever trusted from this side. `charged_amount` is what
verification uses to learn what an order was supposed to cost; the browser is
never asked.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import secrets


class CouponError(ValueError):
    """A supplied coupon cannot be applied to this purchase."""


@dataclass(frozen=True)
class Coupon:
    """A discount, expressed either as a percentage or a flat amount."""

    code: str
    percent_off: int = 0
    flat_paise_off: int = 0
    plans: frozenset[str] | None = None  # None means every plan

    def applies_to(self, plan: str) -> bool:
        return self.plans is None or plan in self.plans


# Below this a payment is not worth processing; a coupon may not take an order
# under it. Razorpay rejects very small amounts outright.
MINIMUM_CHARGE_PAISE = 100

# Every code starts with this. It identifies Starity, not the partner - sharing
# it across all codes is the point, so a code discloses nothing about where it
# came from.
CODE_PREFIX = "STAR"

# No character anyone confuses reading a code off a phone: no O/0, no I/1/L.
CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
CODE_LENGTH = 8

# How long a started checkout may hold a code. Single-use codes make this
# matter: an abandoned checkout must not retire a code the partner has already
# handed to someone. Razorpay orders do not outlive this, so an expired
# reservation is always genuinely abandoned.
RESERVATION_MINUTES = 30


def normalize(code: str | None) -> str:
    """Fold a user-typed code to its canonical form.

    Spaces and hyphens are dropped, so the printed `STAR-7K2MQX4P` and a
    customer who typed `star 7k2mqx4p` reach the same row.
    """
    return "".join(str(code or "").split()).replace("-", "").upper()


def generate_code() -> str:
    """A fresh opaque code in stored form. Uniqueness is settled by the database.

    Stored form carries no hyphen, because that is what `normalize` produces and
    what lookups compare against. `format_code` adds the hyphen back for anything
    a human reads.
    """
    body = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
    return f"{CODE_PREFIX}{body}"


def format_code(code: str) -> str:
    """The printed form of a stored code: STAR7K2MQX4P -> STAR-7K2MQX4P."""
    normalized = normalize(code)
    if normalized.startswith(CODE_PREFIX):
        return f"{CODE_PREFIX}-{normalized[len(CODE_PREFIX):]}"
    return normalized


def _person_hash(person_id: str) -> str:
    """Match the hashing payment_activations already uses for person ids."""
    return hashlib.sha256(person_id.encode()).hexdigest()


def apply(amount_paise: int, coupon: Coupon | None) -> int:
    """The amount actually charged once the coupon is applied."""
    if coupon is None:
        return amount_paise

    discount = amount_paise * coupon.percent_off // 100 + coupon.flat_paise_off
    reduced = amount_paise - discount
    if reduced < MINIMUM_CHARGE_PAISE:
        raise CouponError(
            "That coupon cannot be applied to this plan's price."
        )
    return reduced


def _coupon_from_row(row) -> Coupon:
    plans = row["plans"]
    return Coupon(
        code=row["code"],
        percent_off=int(row["percent_off"] or 0),
        flat_paise_off=int(row["flat_paise_off"] or 0),
        plans=frozenset(plans) if plans else None,
    )


@dataclass(frozen=True)
class Claim:
    """A coupon held for one checkout, with what it does to the price."""

    code: str
    list_paise: int
    discount_paise: int
    paid_paise: int


async def claim(
    conn, *, code: str | None, plan: str, person_id: str
) -> tuple[Coupon, str] | None:
    """Validate a code and decide whether this person may hold it.

    Returns the coupon and the caller's person hash, or None when no code was
    supplied - the field is optional, and in that case the caller should not
    have reached here at all.

    Every rejection is a CouponError carrying a message meant for the customer.
    The row is locked for the duration so two people racing the same code cannot
    both be told they got it.
    """
    normalized = normalize(code)
    if not normalized:
        return None

    person_hash = _person_hash(person_id)
    row = await conn.fetchrow(
        """
        SELECT code, percent_off, flat_paise_off, plans, state,
               (expires_at <= now()) AS expired,
               (state = 'reserved'
                AND reserved_at > now() - make_interval(mins => $2)
                AND reserved_person_hash IS DISTINCT FROM $3) AS held
        FROM coupons
        WHERE code = $1
        FOR UPDATE
        """,
        normalized,
        RESERVATION_MINUTES,
        person_hash,
    )
    if row is None or row["state"] == "revoked":
        raise CouponError("That coupon code is not valid.")
    if row["state"] == "redeemed":
        raise CouponError("That coupon code has already been used.")
    if row["expired"]:
        raise CouponError("That coupon code has expired.")
    # Someone else started a checkout with this code and has not finished. Their
    # hold lapses after RESERVATION_MINUTES; this person is not told whose it is.
    if row["held"]:
        raise CouponError("That coupon code is being used right now.")

    coupon = _coupon_from_row(row)
    if not coupon.applies_to(plan):
        raise CouponError("That coupon does not apply to the selected plan.")

    # One coupon per customer, ever. The unique index enforces this at
    # redemption; checking here means the customer is told before paying rather
    # than after.
    already = await conn.fetchrow(
        "SELECT 1 FROM coupons WHERE redeemed_person_hash = $1",
        person_hash,
    )
    if already is not None:
        raise CouponError("A coupon has already been used on this account.")

    return coupon, person_hash


async def hold(conn, *, code: str, plan: str, person_id: str, list_paise: int) -> Claim:
    """Validate, price and reserve a code in one transaction.

    The same person may re-hold a code they are already holding, so abandoning a
    Razorpay window and trying again does not lock them out of their own coupon
    for half an hour.
    """
    async with conn.transaction():
        claimed = await claim(conn, code=code, plan=plan, person_id=person_id)
        if claimed is None:  # pragma: no cover - callers check first
            raise CouponError("That coupon code is not valid.")
        coupon, person_hash = claimed
        paid_paise = apply(list_paise, coupon)
        await conn.execute(
            """
            UPDATE coupons
               SET state = 'reserved',
                   reserved_person_hash = $2,
                   reserved_at = now(),
                   list_paise = $3,
                   discount_paise = $4,
                   paid_paise = $5
             WHERE code = $1
            """,
            coupon.code,
            person_hash,
            list_paise,
            list_paise - paid_paise,
            paid_paise,
        )
        return Claim(
            code=coupon.code,
            list_paise=list_paise,
            discount_paise=list_paise - paid_paise,
            paid_paise=paid_paise,
        )


async def release(conn, *, code: str) -> None:
    """Give a held code back, for when the order was never created.

    Best effort: the reservation would lapse on its own, this just returns the
    code to the partner's pool immediately instead of in half an hour.
    """
    await conn.execute(
        """
        UPDATE coupons
           SET state = 'available',
               reserved_person_hash = NULL,
               reserved_at = NULL,
               list_paise = NULL,
               discount_paise = NULL,
               paid_paise = NULL
         WHERE code = $1 AND state = 'reserved'
        """,
        code,
    )


async def charged_amount(conn, *, code: str, person_id: str) -> int | None:
    """What we decided this person's checkout on this code should cost.

    This is the authority verification compares Razorpay against, so a coupon
    edited or revoked after the order was placed cannot change what that order
    was supposed to charge. Scoped to the person who holds it: a code reserved
    by somebody else prices nothing here.

    Returns None when there is no such reservation, which the caller must treat
    as a failure rather than falling back to the list price - a discounted
    payment checked against the list price is rejected, and the customer has
    already paid by then.
    """
    row = await conn.fetchrow(
        """
        SELECT paid_paise
          FROM coupons
         WHERE code = $1
           AND reserved_person_hash = $2
           AND state IN ('reserved', 'redeemed')
        """,
        normalize(code),
        _person_hash(person_id),
    )
    if row is None or row["paid_paise"] is None:
        return None
    return int(row["paid_paise"])


async def redeem(
    conn, *, code: str, person_id: str, order_id: str, payment_id: str
) -> None:
    """Mark a held code as redeemed.

    Runs inside the caller's transaction so a coupon and the plan it paid for
    activate together or not at all.

    Idempotent: a replayed webhook finds the row already redeemed and changes
    nothing, so a partner is never credited twice for one sale.

    Deliberately a no-op rather than an error when this person has already
    redeemed something. Someone can hold two codes at once by starting a second
    checkout before paying for the first, then pay for both; the one-per-person
    index would reject the second redemption and, because this runs inside the
    activation transaction, take the plan activation down with it - the customer
    would have paid and received nothing. Skipping the second redemption instead
    activates the plan, credits nobody for it, and lets the unused code lapse
    back into the partner's pool.
    """
    await conn.execute(
        """
        UPDATE coupons
           SET state = 'redeemed',
               redeemed_person_hash = $2,
               redeemed_at = now(),
               razorpay_order_id = $3,
               razorpay_payment_id = $4
         WHERE code = $1
           AND reserved_person_hash = $2
           AND state = 'reserved'
           AND NOT EXISTS (
                 SELECT 1 FROM coupons AS held
                  WHERE held.redeemed_person_hash = $2
               )
        """,
        normalize(code),
        _person_hash(person_id),
        order_id,
        payment_id,
    )
