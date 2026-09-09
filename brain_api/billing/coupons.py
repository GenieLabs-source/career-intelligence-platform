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

# How long a pre-order hold may reserve a code. Once Razorpay creates an order,
# `razorpay_order_id` makes the reservation permanent: Razorpay orders have no
# matching expiry guarantee, so releasing that row on this timer could leave two
# payable discounted orders for one single-use code.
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
    # Present when checkout is retrying a previously bound order. The caller
    # must fetch and validate that order instead of creating another one.
    order_id: str | None = None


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
                AND (
                    razorpay_order_id IS NOT NULL
                    OR reserved_plan IS NULL
                    OR reserved_at > now() - make_interval(mins => $2)
                )) AS held
        FROM coupons
        WHERE code = $1
        FOR UPDATE
        """,
        normalized,
        RESERVATION_MINUTES,
    )
    if row is None or row["state"] == "revoked":
        raise CouponError("That coupon code is not valid.")
    if row["state"] == "redeemed":
        raise CouponError("That coupon code has already been used.")
    if row["expired"]:
        raise CouponError("That coupon code has expired.")
    # A checkout has already been started with this code and has not finished.
    # This includes the same person: allowing them to re-hold the row would
    # overwrite the price (and, once created, the Razorpay order) underneath the
    # first checkout. A new-release unbound hold lapses after the timer; bound
    # orders and legacy NULL-plan holds remain immutable because either may
    # already correspond to a payable order.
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

    An active reservation cannot be replaced, even by the same person. Once the
    Razorpay order is created, `bind_order` gives every later price and
    redemption lookup an exact order identity.
    """
    async with conn.transaction():
        person_hash = _person_hash(person_id)
        normalized = normalize(code)
        # Two different coupon rows do not block one another. Serialize by
        # customer as well so concurrent checkouts cannot reserve two codes and
        # receive the discount twice before either one redeems.
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext($1))",
            f"coupon:person:{person_hash}",
        )
        # Only new-release pre-order holds expire. A bound Razorpay order may
        # still be paid, and a legacy-shaped NULL-plan hold may already have had
        # its order returned by an old rolling-deploy task. Both remain reserved
        # until redemption or support reconciliation.
        await conn.execute(
            """
            UPDATE coupons
               SET state = 'available',
                   reserved_person_hash = NULL,
                   reserved_at = NULL,
                   reserved_plan = NULL,
                   list_paise = NULL,
                   discount_paise = NULL,
                   paid_paise = NULL
             WHERE reserved_person_hash = $1
               AND state='reserved'
               AND razorpay_order_id IS NULL
               AND reserved_plan IS NOT NULL
               AND reserved_at <= now() - make_interval(mins => $2)
            """,
            person_hash,
            RESERVATION_MINUTES,
        )
        # The target code may instead be a stale, recognisably new-release
        # pre-order hold owned by a different person. Normalize it through
        # available before claiming it; legacy NULL-plan holds may already have
        # a payable order, so they deliberately never take this cleanup path.
        await conn.execute(
            """
            UPDATE coupons
               SET state = 'available',
                   reserved_person_hash = NULL,
                   reserved_at = NULL,
                   reserved_plan = NULL,
                   razorpay_payment_id = NULL,
                   list_paise = NULL,
                   discount_paise = NULL,
                   paid_paise = NULL
             WHERE code = $1
               AND state='reserved'
               AND razorpay_order_id IS NULL
               AND reserved_plan IS NOT NULL
               AND reserved_at <= now() - make_interval(mins => $2)
            """,
            normalized,
            RESERVATION_MINUTES,
        )
        bound = await conn.fetchrow(
            """
            SELECT code, reserved_person_hash, reserved_plan,
                   razorpay_order_id, list_paise, discount_paise, paid_paise
              FROM coupons
             WHERE code = $1
               AND state = 'reserved'
               AND razorpay_order_id IS NOT NULL
             FOR UPDATE
            """,
            normalized,
        )
        if bound is not None and bound["reserved_person_hash"] != person_hash:
            raise CouponError("That coupon code is being used right now.")

        # This check is person-scoped rather than code-scoped: otherwise two
        # simultaneous requests with different codes can both reserve a
        # discount before either payment redeems.
        other_reservation = await conn.fetchrow(
            """
            SELECT 1
              FROM coupons
             WHERE reserved_person_hash = $1
               AND code <> $2
               AND state = 'reserved'
               AND (
                    razorpay_order_id IS NOT NULL
                    OR reserved_plan IS NULL
                    OR reserved_at > now() - make_interval(mins => $3)
               )
             LIMIT 1
            """,
            person_hash,
            normalized,
            RESERVATION_MINUTES,
        )
        if other_reservation is not None:
            raise CouponError("Another coupon checkout is already in progress.")

        if bound is not None:
            exact_retry = (
                bound["reserved_plan"] == plan
                and bound["list_paise"] is not None
                and bound["paid_paise"] is not None
                and bound["discount_paise"] is not None
                and int(bound["list_paise"])
                == int(bound["paid_paise"]) + int(bound["discount_paise"])
            )
            if not exact_retry:
                raise CouponError(
                    "That coupon is already bound to another checkout."
                )
            return Claim(
                code=bound["code"],
                list_paise=int(bound["list_paise"]),
                discount_paise=int(bound["discount_paise"]),
                paid_paise=int(bound["paid_paise"]),
                order_id=str(bound["razorpay_order_id"]),
            )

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
                   reserved_plan = $6,
                   razorpay_order_id = NULL,
                   razorpay_payment_id = NULL,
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
            plan,
        )
        return Claim(
            code=coupon.code,
            list_paise=list_paise,
            discount_paise=list_paise - paid_paise,
            paid_paise=paid_paise,
        )


async def bind_order(
    conn, *, code: str, person_id: str, order_id: str
) -> None:
    """Bind a live reservation to the one Razorpay order it priced.

    Checkout does this immediately after Razorpay creates the order and before
    returning that order to the browser. A missing row is an error: exposing an
    unbound discounted order would leave a captured payment impossible to
    reconcile safely. If the client never receives a successfully bound order,
    the code deliberately remains reserved for operator replacement; silently
    releasing a still-payable Razorpay order would permit two discounts.
    """
    row = await conn.fetchrow(
        """
        UPDATE coupons
           SET razorpay_order_id = $3
         WHERE code = $1
           AND reserved_person_hash = $2
           AND state = 'reserved'
           AND reserved_at > now() - make_interval(mins => $4)
           AND razorpay_order_id IS NULL
        RETURNING code
        """,
        normalize(code),
        _person_hash(person_id),
        order_id,
        RESERVATION_MINUTES,
    )
    if row is None:
        raise CouponError("That coupon checkout could not be finalized.")


async def release(conn, *, code: str, person_id: str) -> None:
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
               reserved_plan = NULL,
               razorpay_order_id = NULL,
               razorpay_payment_id = NULL,
               list_paise = NULL,
               discount_paise = NULL,
               paid_paise = NULL
         WHERE code = $1
           AND reserved_person_hash = $2
           AND razorpay_order_id IS NULL
           AND state = 'reserved'
        """,
        normalize(code),
        _person_hash(person_id),
    )


async def charged_amount(
    conn,
    *,
    code: str,
    person_id: str,
    order_id: str,
    legacy_plan: str | None = None,
    legacy_list_paise: int | None = None,
    trusted_order_amount_paise: int | None = None,
) -> int | None:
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
    normalized = normalize(code)
    person_hash = _person_hash(person_id)
    async with conn.transaction():
        # Serialize with checkout holds. This also makes the one-release
        # compatibility bind below stable against a new checkout reassigning an
        # old unbound reservation while its captured payment is being checked.
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext($1))",
            f"coupon:person:{person_hash}",
        )
        row = await conn.fetchrow(
            """
            SELECT paid_paise
              FROM coupons
             WHERE code = $1
               AND reserved_person_hash = $2
               AND razorpay_order_id = $3
               AND state IN ('reserved', 'redeemed')
             FOR UPDATE
            """,
            normalized,
            person_hash,
            order_id,
        )
        if row is not None and row["paid_paise"] is not None:
            return int(row["paid_paise"])

        # Rolling-deploy bridge: an old task can reserve and return a Razorpay
        # order after migration 016 but before every task runs `bind_order`.
        # Only those recognisably old rows (`reserved_plan IS NULL`) may be
        # repaired, and only from an already fetched, trusted Razorpay order
        # whose notes the caller checked exactly. Every stored identity and
        # amount must agree. Once bound, the ordinary strict lookup above is
        # the only path on all later deliveries.
        legacy_inputs = (
            legacy_plan is not None
            and legacy_list_paise is not None
            and trusted_order_amount_paise is not None
            and bool(order_id)
        )
        if not legacy_inputs:
            return None
        bound = await conn.fetchrow(
            """
            UPDATE coupons
               SET razorpay_order_id = $3,
                   reserved_plan = $4
             WHERE code = $1
               AND reserved_person_hash = $2
               AND state = 'reserved'
               AND razorpay_order_id IS NULL
               AND reserved_plan IS NULL
               AND paid_paise = $5
               AND list_paise = $6
            RETURNING paid_paise
            """,
            normalized,
            person_hash,
            order_id,
            legacy_plan,
            int(trusted_order_amount_paise),
            int(legacy_list_paise),
        )
        if bound is None or bound["paid_paise"] is None:
            return None
        return int(bound["paid_paise"])


async def redeem(
    conn, *, code: str, person_id: str, order_id: str, payment_id: str
) -> bool:
    """Mark a held code as redeemed.

    Runs inside the caller's transaction so a coupon and the plan it paid for
    activate together or not at all.

    Returns True for the first redemption and False only for an exact replay.
    Any mismatch raises instead of silently activating a discounted payment
    without attributing it to the partner whose code funded the discount.
    """
    normalized = normalize(code)
    person_hash = _person_hash(person_id)
    redeemed = await conn.fetchrow(
        """
        UPDATE coupons
           SET state = 'redeemed',
               redeemed_person_hash = $2,
               redeemed_at = now(),
               razorpay_payment_id = $4
         WHERE code = $1
           AND reserved_person_hash = $2
           AND razorpay_order_id = $3
           AND state = 'reserved'
           AND NOT EXISTS (
                 SELECT 1 FROM coupons AS held
                  WHERE held.redeemed_person_hash = $2
               )
        RETURNING code
        """,
        normalized,
        person_hash,
        order_id,
        payment_id,
    )
    if redeemed is not None:
        return True

    existing = await conn.fetchrow(
        """
        SELECT state, reserved_person_hash, redeemed_person_hash,
               razorpay_order_id, razorpay_payment_id
          FROM coupons
         WHERE code = $1
         FOR UPDATE
        """,
        normalized,
    )
    exact_replay = (
        existing is not None
        and existing["state"] == "redeemed"
        and existing["redeemed_person_hash"] == person_hash
        and existing["razorpay_order_id"] == order_id
        and existing["razorpay_payment_id"] == payment_id
    )
    if exact_replay:
        return False
    raise CouponError("Coupon reservation does not match this payment.")
