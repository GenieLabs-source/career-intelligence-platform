"""Checkout offers an optional coupon, and never silently ignores one.

Codes are single-use and belong to a partner. The field is optional, and a code
that cannot be applied stops checkout with a message rather than quietly
charging the list price. Someone who types a coupon and is billed in full
without being told is the failure this guards against.

The database stands in as a small fake here. These tests are about the decisions
`coupons.py` makes - which codes are refused and why, what a hold reserves, when
a partner is credited - not about asyncpg.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
import pathlib

import pytest

from brain_api.billing import coupons
from brain_api.billing.store import PLANS


class _Connection:
    """Stands in for the coupons table.

    Dispatches on the distinctive fragment of each statement rather than parsing
    SQL - enough to drive the branches in coupons.py and record what was written.
    """

    def __init__(self, row=None, already_redeemed_hash=None, paid_paise=None):
        self.row = row
        self.already_redeemed_hash = already_redeemed_hash
        self.paid_paise = paid_paise
        self.executions: list[tuple[str, tuple]] = []

    @asynccontextmanager
    async def transaction(self):
        yield

    async def fetchrow(self, sql, *args):
        if "FOR UPDATE" in sql:
            return self.row
        if "SELECT 1 FROM coupons" in sql:
            return {"one": 1} if args[0] == self.already_redeemed_hash else None
        if "SELECT paid_paise" in sql:
            return None if self.paid_paise is None else {"paid_paise": self.paid_paise}
        raise AssertionError(f"unexpected query: {sql}")

    async def execute(self, sql, *args):
        self.executions.append((sql, args))

    def written(self, fragment):
        return next(
            (args for sql, args in self.executions if fragment in sql), None
        )


def _row(**overrides):
    row = {
        "code": "STAR7K2MQX4P",
        "percent_off": 20,
        "flat_paise_off": 0,
        "plans": None,
        "state": "available",
        "expired": False,
        "held": False,
    }
    row.update(overrides)
    return row


PRICING_PAGES = ("ui/pricing.html", "ui/product/pricing.html")
ROOT = pathlib.Path(__file__).resolve().parents[1]


# -- Resolution --------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("empty", [None, "", "   ", "\t"])
async def test_no_coupon_is_the_normal_path(empty):
    """The field is optional: absence must never look like a bad code."""
    claimed = await coupons.claim(
        _Connection(), code=empty, plan="premium", person_id="person-1",
    )

    assert claimed is None


@pytest.mark.parametrize("code", ["SAVE10", "  save10 ", "sAvE10", "s a v e 1 0"])
def test_lookup_is_case_and_space_insensitive(code):
    """A code copied off a poster must not fail on capitals or a stray space."""
    assert coupons.normalize(code) == "SAVE10"


@pytest.mark.asyncio
async def test_an_unknown_code_is_rejected_not_ignored():
    with pytest.raises(coupons.CouponError) as failure:
        await coupons.claim(
            _Connection(row=None), code="NOTACOUPON", plan="premium",
            person_id="person-1",
        )

    assert "not valid" in str(failure.value)


@pytest.mark.asyncio
async def test_a_coupon_restricted_to_other_plans_is_rejected():
    connection = _Connection(row=_row(plans=["pro"]))

    coupon, _ = await coupons.claim(
        connection, code="star-7k2mqx4p", plan="pro", person_id="person-1",
    )
    assert coupon.code == "STAR7K2MQX4P"

    with pytest.raises(coupons.CouponError) as failure:
        await coupons.claim(
            connection, code="star-7k2mqx4p", plan="starter",
            person_id="person-1",
        )
    assert "does not apply" in str(failure.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "row,expected",
    [
        (_row(state="redeemed"), "already been used"),
        (_row(state="revoked"), "not valid"),
        (_row(expired=True), "expired"),
        (_row(state="reserved", held=True), "being used right now"),
    ],
)
async def test_a_code_that_cannot_be_used_says_why(row, expected):
    """Each refusal is distinguishable, so the customer is told something true."""
    with pytest.raises(coupons.CouponError) as failure:
        await coupons.claim(
            _Connection(row=row), code="STAR7K2MQX4P", plan="premium",
            person_id="person-1",
        )

    assert expected in str(failure.value)


@pytest.mark.asyncio
async def test_a_customer_may_only_ever_redeem_one_coupon():
    """Otherwise one customer can be claimed by two partners."""
    connection = _Connection(
        row=_row(), already_redeemed_hash=coupons._person_hash("person-1"),
    )

    with pytest.raises(coupons.CouponError) as failure:
        await coupons.claim(
            connection, code="STAR7K2MQX4P", plan="premium", person_id="person-1",
        )

    assert "already been used on this account" in str(failure.value)


@pytest.mark.asyncio
async def test_holding_reserves_the_code_and_prices_it():
    connection = _Connection(row=_row(percent_off=20))

    claim = await coupons.hold(
        connection, code="STAR-7K2MQX4P", plan="premium",
        person_id="person-1", list_paise=149900,
    )

    assert (claim.list_paise, claim.discount_paise, claim.paid_paise) == (
        149900, 29980, 119920,
    )
    reserved = connection.written("state = 'reserved'")
    assert reserved is not None
    assert reserved[0] == "STAR7K2MQX4P"
    assert reserved[1] == coupons._person_hash("person-1")
    assert reserved[-1] == 119920


@pytest.mark.asyncio
async def test_a_code_is_never_stored_with_its_printed_hyphen():
    """The hyphen is presentation. Storing it would split lookups in two."""
    generated = coupons.generate_code()
    assert "-" not in generated
    assert "-" in coupons.format_code(generated)
    assert coupons.normalize(coupons.format_code(generated)) == generated

    connection = _Connection(row=_row())
    await coupons.hold(
        connection, code="star 7k2m-qx4p", plan="premium",
        person_id="person-1", list_paise=149900,
    )
    assert "-" not in connection.written("state = 'reserved'")[0]


# -- Amounts -----------------------------------------------------------------


def test_no_coupon_leaves_the_price_untouched():
    assert coupons.apply(149900, None) == 149900


def test_a_percentage_discount_reduces_the_charge():
    coupon = coupons.Coupon(code="TEN", percent_off=10)

    assert coupons.apply(149900, coupon) == 134910


def test_a_flat_discount_reduces_the_charge():
    coupon = coupons.Coupon(code="FLAT", flat_paise_off=50000)

    assert coupons.apply(149900, coupon) == 99900


def test_a_coupon_cannot_drive_the_charge_to_zero_or_below():
    """Razorpay rejects a tiny order, so this must fail before we call it."""
    for coupon in (
        coupons.Coupon(code="ALL", percent_off=100),
        coupons.Coupon(code="TOOBIG", flat_paise_off=10_000_00),
    ):
        with pytest.raises(coupons.CouponError):
            coupons.apply(PLANS["starter"]["amount_paise"], coupon)


def test_a_generated_code_discloses_nothing_about_its_partner():
    """Every code carries the same prefix, so one reveals no partner and no
    sibling code becomes guessable from it."""
    codes = {coupons.generate_code() for _ in range(200)}

    assert len(codes) == 200, "generated codes must not repeat"
    for code in codes:
        assert code.startswith(coupons.CODE_PREFIX)
        body = code[len(coupons.CODE_PREFIX):]
        assert len(body) == coupons.CODE_LENGTH
        assert set(body) <= set(coupons.CODE_ALPHABET)
    # Nothing an eye could mistake for another character.
    assert not set("O0I1L") & set(coupons.CODE_ALPHABET)


def test_no_code_is_redeemable_without_a_row():
    """The table is the only source of codes; nothing ships hardcoded."""
    assert not hasattr(coupons, "CATALOGUE")


# -- The checkout page -------------------------------------------------------


@pytest.mark.parametrize("page", PRICING_PAGES)
def test_the_page_offers_the_field_as_optional(page):
    source = (ROOT / page).read_text(encoding="utf-8")
    if "reviewDialog" not in source:
        pytest.skip(f"{page} does not host the checkout review step")

    assert 'id="couponInput"' in source
    assert "optional" in source.lower()
    # Selecting a plan must reach the review, not Razorpay directly.
    assert "openReview(b.dataset.plan)" in source


def test_the_review_step_shows_what_will_be_charged():
    source = (ROOT / "ui/product/pricing.html").read_text(encoding="utf-8")

    for element in ("reviewPlan", "reviewList", "reviewTotal", "reviewDiscountRow"):
        assert f'id="{element}"' in source, element


def test_a_rejected_coupon_keeps_the_customer_on_the_field():
    source = (ROOT / "ui/product/pricing.html").read_text(encoding="utf-8")

    assert "couponRejected" in source
    assert "$('#couponInput').focus()" in source


# -- Where a paid customer lands ---------------------------------------------


def test_a_verified_payment_redirects_to_the_profile():
    source = (ROOT / "ui/product/pricing.html").read_text(encoding="utf-8")

    assert "location.replace('profile.html?upgraded='" in source
    # replace(), not href: the back button must not return to a half-finished
    # checkout.
    assert "location.href='profile.html" not in source


def test_the_public_pricing_page_lands_in_the_same_place():
    source = (ROOT / "ui/pricing.html").read_text(encoding="utf-8")

    assert "location.replace('product/profile.html?upgraded='" in source


def test_an_unconfirmed_activation_does_not_reach_the_success_screen():
    """Someone who has paid but whose plan did not activate must keep seeing
    that, not be redirected to a page congratulating them."""
    source = (ROOT / "ui/product/pricing.html").read_text(encoding="utf-8")

    handler = source[source.index("handler:async"):]
    handler = handler[:handler.index("modal:{ondismiss")]
    redirect = handler.index("location.replace(")
    failure = handler.index("activation could not be confirmed")
    assert redirect < handler.index("}catch"), "redirect must be in the try"
    assert failure > handler.index("}catch"), "the message must be in the catch"


def test_dismissing_checkout_does_not_redirect():
    source = (ROOT / "ui/product/pricing.html").read_text(encoding="utf-8")

    dismiss = source[source.index("modal:{ondismiss"):]
    dismiss = dismiss[:dismiss.index("}")]
    assert "location" not in dismiss


def test_the_banner_trusts_the_server_not_the_query_parameter():
    """?upgraded= is typeable by anyone. The plan shown must be read back from
    billing status, and nothing is shown for a free plan."""
    source = (ROOT / "ui/product/profile.html").read_text(encoding="utf-8")

    banner = source[source.index("function showUpgradeBanner"):]
    banner = banner[:banner.index("var topAvatar")]
    assert "'/billing/status/'" in banner
    assert "billing.plan" in banner
    assert "=== 'free'" in banner.replace('"', "'")
    # The parameter only decides whether to look it up.
    assert "params.has('upgraded')" in banner
