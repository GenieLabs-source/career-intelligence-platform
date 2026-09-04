"""Coupon resolution for checkout.

The catalogue is deliberately empty: coupon generation is not designed yet. What
matters now is that the seam exists and behaves honestly at the boundary.

A code that is not recognised is *rejected*, never ignored. Silently charging
full price after someone typed a coupon is the worst available behaviour - the
customer believes they got a discount and only finds out on the statement. An
unknown code stops checkout with a message instead.

Discounts are computed in paise and clamped so a coupon can never produce a
negative or zero-rupee order, which Razorpay would reject anyway.
"""

from __future__ import annotations

from dataclasses import dataclass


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


# Populated when coupon generation is designed. Keys must be upper-case: lookup
# normalises the customer's input before matching so case and stray spaces in a
# code someone typed off a poster do not cause a false rejection.
CATALOGUE: dict[str, Coupon] = {}

# Below this a payment is not worth processing; a coupon may not take an order
# under it. Razorpay rejects very small amounts outright.
MINIMUM_CHARGE_PAISE = 100


def normalize(code: str | None) -> str:
    """Fold a user-typed code to its canonical form."""
    return "".join(str(code or "").split()).upper()


def resolve(code: str | None, *, plan: str) -> Coupon | None:
    """Look up a coupon, or raise CouponError explaining why it cannot apply.

    Returns None when no code was supplied, which is the normal path: the field
    is optional.
    """
    normalized = normalize(code)
    if not normalized:
        return None

    coupon = CATALOGUE.get(normalized)
    if coupon is None:
        raise CouponError("That coupon code is not valid.")
    if not coupon.applies_to(plan):
        raise CouponError("That coupon does not apply to the selected plan.")
    return coupon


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
