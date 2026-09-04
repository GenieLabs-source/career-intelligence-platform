"""What the pricing page advertises must be what the server charges.

Both pricing pages hydrate from `/billing/plans` but ship hardcoded figures as
a fallback for when that request fails. A price change that touches only one
side leaves the page quoting one number while checkout takes another, and the
fallback path is exactly the one a customer sees when the API is having a bad
day. These tests tie the two together.
"""

from __future__ import annotations

import pathlib

import pytest

from brain_api.billing.store import PLANS


ROOT = pathlib.Path(__file__).resolve().parents[1]
PRICING_PAGES = ("ui/pricing.html", "ui/product/pricing.html")

# The prices the business has agreed, in rupees per month.
EXPECTED_MONTHLY = {"starter": 599, "premium": 1499, "pro": 2999}
ANNUAL_DISCOUNT = 0.20


def _rupees(plan_key: str) -> int:
    return PLANS[plan_key]["amount_paise"] // 100


@pytest.mark.parametrize(("plan_key", "rupees"), sorted(EXPECTED_MONTHLY.items()))
def test_the_server_charges_the_agreed_monthly_price(plan_key, rupees):
    assert _rupees(plan_key) == rupees


@pytest.mark.parametrize("plan_key", sorted(EXPECTED_MONTHLY))
def test_annual_is_twelve_months_less_the_advertised_discount(plan_key):
    """Both pages print "save 20%", so the annual amount has to be that.

    Rounded to whole rupees, which is what the catalogue has always done -
    Rs 599 x 12 less 20% is Rs 5,750.40 and nobody is charged forty paise.
    """
    monthly_rupees = PLANS[plan_key]["amount_paise"] // 100
    expected_rupees = round(monthly_rupees * 12 * (1 - ANNUAL_DISCOUNT))

    assert PLANS[f"{plan_key}_annual"]["amount_paise"] == expected_rupees * 100


@pytest.mark.parametrize("page", PRICING_PAGES)
@pytest.mark.parametrize(("element_id", "plan_key"), [
    ("starterPrice", "starter"),
    ("premiumPrice", "premium"),
    ("proPrice", "pro"),
])
def test_the_page_fallback_matches_what_the_server_charges(page, element_id, plan_key):
    source = (ROOT / page).read_text(encoding="utf-8")
    marker = f'id="{element_id}"'
    assert marker in source, f"{page} no longer has {element_id}"

    shown = source[source.index(marker):].split("₹", 1)[1].split("<", 1)[0]
    assert int(shown.replace(",", "")) == _rupees(plan_key)


@pytest.mark.parametrize("page", PRICING_PAGES)
@pytest.mark.parametrize("plan_key", sorted(EXPECTED_MONTHLY))
def test_the_page_annual_line_matches_the_annual_plan(page, plan_key):
    source = (ROOT / page).read_text(encoding="utf-8")
    annual = _rupees(f"{plan_key}_annual")

    assert f"₹{annual:,}/year" in source, (
        f"{page} does not advertise ₹{annual:,}/year for {plan_key}"
    )


@pytest.mark.parametrize("page", PRICING_PAGES)
def test_no_superseded_price_survives_anywhere_on_the_page(page):
    """A stale figure left in one card is the failure mode this guards."""
    source = (ROOT / page).read_text(encoding="utf-8")
    superseded = (
        "₹299<", "₹999<", "₹1,999<",
        "₹2,868/year", "₹9,588/year", "₹19,188/year",
    )
    found = [text for text in superseded if text in source]
    assert not found, f"{page} still shows superseded prices: {found}"


def test_free_is_not_a_paid_plan():
    """Free is the absence of a subscription, so it must not be chargeable."""
    assert "free" not in PLANS
    assert all(plan["amount_paise"] > 0 for plan in PLANS.values())
