"""Checkout offers an optional coupon, and never silently ignores one.

Coupon generation is not designed yet, so the catalogue is empty. What matters
at this stage is the behaviour at the boundary: the field is optional, and a
code that cannot be applied stops checkout with a message rather than quietly
charging the list price. Someone who types a coupon and is billed in full
without being told is the failure this guards against.
"""

from __future__ import annotations

import pathlib

import pytest

from brain_api.billing import coupons
from brain_api.billing.store import PLANS


PRICING_PAGES = ("ui/pricing.html", "ui/product/pricing.html")
ROOT = pathlib.Path(__file__).resolve().parents[1]


# -- Resolution --------------------------------------------------------------


@pytest.mark.parametrize("empty", [None, "", "   ", "\t"])
def test_no_coupon_is_the_normal_path(empty):
    """The field is optional: absence must never look like a bad code."""
    assert coupons.resolve(empty, plan="premium") is None


@pytest.mark.parametrize("code", ["SAVE10", "  save10 ", "sAvE10", "s a v e 1 0"])
def test_lookup_is_case_and_space_insensitive(code):
    """A code copied off a poster must not fail on capitals or a stray space."""
    assert coupons.normalize(code) == "SAVE10"


def test_an_unknown_code_is_rejected_not_ignored():
    with pytest.raises(coupons.CouponError) as failure:
        coupons.resolve("NOTACOUPON", plan="premium")

    assert "not valid" in str(failure.value)


def test_a_coupon_restricted_to_other_plans_is_rejected(monkeypatch):
    monkeypatch.setitem(
        coupons.CATALOGUE,
        "PROONLY",
        coupons.Coupon(code="PROONLY", percent_off=10, plans=frozenset({"pro"})),
    )

    assert coupons.resolve("proonly", plan="pro").code == "PROONLY"
    with pytest.raises(coupons.CouponError) as failure:
        coupons.resolve("proonly", plan="starter")
    assert "does not apply" in str(failure.value)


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


def test_the_catalogue_ships_empty():
    """Until generation is designed, no code should be redeemable in production."""
    assert coupons.CATALOGUE == {}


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
