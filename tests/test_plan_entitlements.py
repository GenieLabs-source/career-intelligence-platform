"""What each plan buys, and the one property the gating depends on.

The pricing page and the enforcement drifted apart once already: the plan cards
offered Career Analytics on Premium while PLAN_LIMITS reserved it for Pro, and
the Free card promised an evidence library the code granted but the comparison
matrix denied. A customer could have paid 1,499 for two features that would
have refused to open. So the matrix is checked against the table here, by
label, rather than trusted.

The gating itself rests on one property: the table is cumulative. Every
capability flips False -> True exactly once as plans get more expensive, so
"a higher plan includes everything lower" needs no rank comparison - reading
the flag for someone's own plan is always right. The day that stops holding,
rank-free logic would quietly grant the wrong things, so it is pinned.
"""

from __future__ import annotations

import pathlib
import re

import pytest

from brain_api.entitlements.limits import (
    FEATURE_FLAGS,
    METERED,
    PLAN_LIMITS,
    PLAN_ORDER,
    features_for,
    limit_for,
    model_for_plan,
    normalize_plan,
    unlocks_at,
)


ROOT = pathlib.Path(__file__).resolve().parents[1]


# -- The property the design depends on ---------------------------------------


@pytest.mark.parametrize("feature", FEATURE_FLAGS)
def test_every_capability_is_cumulative(feature):
    """Once a plan includes something, no dearer plan may take it away."""
    values = [bool(PLAN_LIMITS[plan][feature]) for plan in PLAN_ORDER]
    assert values == sorted(values), (
        f"{feature} is not cumulative across {PLAN_ORDER}: {values}"
    )


def test_every_plan_declares_every_capability():
    """A missing key reads as False, which would silently lock a paid feature."""
    for plan in PLAN_ORDER:
        missing = [f for f in FEATURE_FLAGS if f not in PLAN_LIMITS[plan]]
        assert not missing, f"{plan} is missing {missing}"


# -- The approved matrix ------------------------------------------------------


@pytest.mark.parametrize(("feature", "plan"), [
    ("full_profile", "free"),
    ("resume_optimizer", "free"),
    ("evidence_vault", "starter"),
    ("skills_intelligence", "starter"),
    ("career_forecast", "starter"),
    ("future_career", "premium"),
    ("recruiter_view", "premium"),
    ("career_analytics", "premium"),
    ("development_areas", "pro"),
    ("career_map", "pro"),
    ("work_style", "pro"),
])
def test_the_feature_unlocks_where_the_matrix_says(feature, plan):
    assert unlocks_at(feature) == plan


def test_a_higher_plan_includes_everything_lower():
    for cheaper, dearer in zip(PLAN_ORDER, PLAN_ORDER[1:]):
        lower = {f for f, on in features_for(cheaper).items() if on}
        higher = {f for f, on in features_for(dearer).items() if on}
        assert lower <= higher, f"{dearer} lost {lower - higher} relative to {cheaper}"


@pytest.mark.parametrize("plan", ["starter", "premium", "pro"])
def test_annual_plans_have_the_same_entitlements_as_their_base_tier(plan):
    annual_plan = f"{plan}_annual"

    assert normalize_plan(annual_plan) == plan
    assert features_for(annual_plan) == features_for(plan)
    for metric in METERED:
        assert limit_for(annual_plan, metric) == limit_for(plan, metric)
    assert model_for_plan(annual_plan) == model_for_plan(plan)


def test_free_includes_one_roadmap():
    assert limit_for("free", "roadmaps_total") == 1


@pytest.mark.parametrize(
    "plan",
    [
        None,
        "",
        "unknown",
        "not-a-plan_annual",
        "premium_annual_annual",
        " premium_annual",
        "premium_annual ",
        "PREMIUM_ANNUAL",
    ],
)
def test_invalid_plan_values_fail_closed_to_free(plan):
    assert normalize_plan(plan) == "free"
    assert features_for(plan) == features_for("free")
    for metric in METERED:
        assert limit_for(plan, metric) == limit_for("free", metric)
    assert model_for_plan(plan) == model_for_plan("free")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("plan", "whatsapp"),
    [
        ("starter_annual", False),
        ("premium_annual", True),
        ("pro_annual", True),
    ],
)
async def test_usage_reports_annual_plan_whatsapp_entitlement(
    monkeypatch, plan, whatsapp
):
    from brain_api.entitlements import usage

    async def annual_plan(_person_id):
        return plan

    monkeypatch.setenv("BRAIN_ENV", "development")
    monkeypatch.setattr(usage, "current_plan", annual_plan)
    monkeypatch.setattr(usage, "_redis", lambda: None)

    result = await usage.get_usage("person-1")

    assert result["plan"] == plan
    assert result["whatsapp"] is whatsapp


# -- The pricing page must say what the code enforces -------------------------


MATRIX_ROWS = {
    "Professional Profile": "full_profile",
    "Skills Intelligence": "skills_intelligence",
    "Evidence Vault": "evidence_vault",
    "Career forecast + metrics": "career_forecast",
    "Future Career Intelligence": "future_career",
    "How Recruiters See You": "recruiter_view",
    "Career Map": "career_map",
    "Work Style &amp; Personality": "work_style",
    "Resume Optimizer": "resume_optimizer",
    "Career Analytics report": "career_analytics",
    "Market Intelligence": "market_intel",
}


@pytest.mark.parametrize("page", ["ui/product/pricing.html", "ui/pricing.html"])
def test_the_comparison_matrix_matches_the_enforcement(page):
    source = (ROOT / page).read_text(encoding="utf-8")
    body = source[source.index("<tbody>"):source.index("</tbody>")]

    checked = 0
    for row in re.findall(r"<tr>(.*?)</tr>", body, re.S):
        cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)
        if len(cells) != 5:
            continue
        label = re.sub(r"<[^>]*>", "", cells[0]).strip()
        feature = MATRIX_ROWS.get(label)
        if feature is None:
            continue
        shown = [
            bool("&#10003;" in cell or "✓" in cell) for cell in cells[1:]
        ]
        enforced = [bool(PLAN_LIMITS[plan][feature]) for plan in PLAN_ORDER]
        assert shown == enforced, f"{label}: page says {shown}, code enforces {enforced}"
        checked += 1

    assert checked >= 10, f"only {checked} rows were checked - did the table change shape?"


# -- Withholding --------------------------------------------------------------


def test_the_profile_withholds_what_was_not_paid_for():
    from career_dna_service.entitlements import apply_to_profile

    profile = {
        "roles": [{"title": "QA"}],
        "skills": [{"name": "Selenium"}],
        "proof_of_work": [{"title": "deck"}],
        "work_style": [{"pace": "fast"}],
        "goals": [{"next_move": "Lead"}],
        "career_stage": "Growth",
    }
    result = apply_to_profile(profile, features_for("free"))

    assert result["skills"] == []
    assert result["proof_of_work"] == []
    assert result["work_style"] == []
    assert result["goals"] == []
    # Roles are not gated - the profile itself is free.
    assert result["roles"] == [{"title": "QA"}]
    assert set(result["withheld_features"]) >= {
        "skills_intelligence", "evidence_vault", "work_style", "future_career",
    }


def test_a_pro_profile_keeps_everything():
    from career_dna_service.entitlements import apply_to_profile, GATED_FIELDS

    profile = {field: [{"x": 1}] for fields in GATED_FIELDS.values() for field in fields}
    result = apply_to_profile(dict(profile), features_for("pro"))

    assert result["withheld_features"] == []
    for field in profile:
        assert result[field] == [{"x": 1}], field


def test_the_page_is_told_what_was_withheld():
    """A locked section must know it is locked rather than merely empty, or a
    paying customer with no data yet gets an upgrade prompt."""
    from career_dna_service.entitlements import apply_to_profile

    result = apply_to_profile({"skills": []}, features_for("free"))

    assert "skills_intelligence" in result["withheld_features"]


def test_the_lookup_fails_closed():
    """A billing outage must not become a free-content giveaway."""
    from career_dna_service.entitlements import apply_to_profile

    result = apply_to_profile({"skills": [{"name": "x"}]}, {})

    assert result["skills"] == []


def test_derived_locks_are_documented_as_presentation_only():
    """career_map and development_areas are drawn from the skills list, which a
    Starter customer legitimately holds - so those two cannot be withheld
    server-side without taking away skills that were paid for."""
    from career_dna_service.entitlements import GATED_FIELDS

    assert "career_map" not in GATED_FIELDS
    assert "development_areas" not in GATED_FIELDS


# -- The visible half ----------------------------------------------------------


def test_the_shared_client_owns_the_gate():
    """One implementation, so the pages cannot drift in how they lock."""
    source = (ROOT / "ui" / "starity-api.js").read_text(encoding="utf-8")

    assert "applyPlanGate" in source
    assert "planStatus" in source
    # Locked content is decorative: out of the accessibility tree.
    assert "aria-hidden" in source
    # A failed lookup must never read as "you have not paid".
    assert "We could not confirm your plan" in source


@pytest.mark.parametrize(("page", "feature"), [
    ("ui/product/profile.html", "skills_intelligence"),
    ("ui/product/profile.html", "evidence_vault"),
    ("ui/product/profile.html", "development_areas"),
    ("ui/product/profile.html", "career_map"),
    ("ui/product/profile.html", "work_style"),
    ("ui/product/profile.html", "future_career"),
    ("ui/product/profile.html", "recruiter_view"),
    ("ui/product/profile.html", "career_forecast"),
    ("ui/product/analytics.html", "career_analytics"),
])
def test_the_section_is_marked_for_gating(page, feature):
    source = (ROOT / page).read_text(encoding="utf-8")

    assert f'data-feature="{feature}"' in source


@pytest.mark.parametrize("page", ["ui/product/profile.html", "ui/product/analytics.html"])
def test_the_heading_stays_readable_while_the_body_blurs(page):
    """The gate's CSS is one shared sheet, not a copy per page.

    It was pasted into both pages byte for byte, so the phone fixes to the
    overlay would have had to be made twice and a third page calling
    applyPlanGate would have rendered an unstyled, statically positioned lock.
    The rules now live beside the script that builds the markup, so this checks
    the page marks a body to blur and pulls in the sheet that blurs it.
    """
    source = (ROOT / page).read_text(encoding="utf-8")
    sheet = (ROOT / "ui" / "starity-plan-gate.css").read_text(encoding="utf-8")

    assert "data-feature-body" in source
    assert 'href="/starity-plan-gate.css"' in source
    assert ".plan-locked-body {" in sheet
    assert "filter: blur(" in sheet
    assert ".plan-lock {" in sheet
    # The heading is outside the blurred body by construction; the lock must
    # not land back on top of it.
    assert "inset: auto 0 0 0;" in sheet


# -- A plan change has to reach the service that gates on it -------------------
#
# The profile payload is gated in career_dna_service, which caches the plan it
# gates on and cannot see a payment land. Until the cache was pushed to, a
# customer who had just paid kept seeing the locks they had paid to remove
# until the TTL ran out - the worst minute in the product, on the one screen
# that had to convince them the purchase was real.


def test_every_plan_change_clears_the_cached_plan():
    """Activation and refund both change what may be served, so both push."""
    source = (ROOT / "brain_api" / "main.py").read_text(encoding="utf-8")

    activations = source.count("await activate_plan(")
    assert activations == 2, "checkout and webhook - a new one needs a push too"
    assert source.count("await _publish_plan_change(") == activations + 2, (
        "every activation, plus refund revocation and legacy-failure restoration"
    )


def test_the_cached_plan_can_actually_be_dropped():
    """The push is only worth making if the far end honours it."""
    from career_dna_service import cache

    assert hasattr(cache, "forget_entitlements")
    service = (ROOT / "career_dna_service" / "main.py").read_text(encoding="utf-8")
    assert "/internal/entitlements/{person_id}/invalidate" in service
    assert "forget_entitlements" in (
        ROOT / "brain_api" / "career_dna_client.py"
    ).read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_a_cache_that_will_not_clear_never_fails_a_payment():
    """We have already taken the money. The TTL is the backstop."""
    import brain_api.career_dna_client as client
    from brain_api.main import _publish_plan_change

    async def refuse(person_id):
        raise RuntimeError("redis is down")

    original = client.forget_entitlements
    client.forget_entitlements = refuse
    try:
        await _publish_plan_change("person-1")  # must not raise
    finally:
        client.forget_entitlements = original


# -- A plan changes what you are shown, not what your career is worth ----------


def test_a_trusted_service_reads_the_whole_record():
    """The scores must not move with the plan.

    brain_api computes Growth Health, Market Value and the rest from these
    records and returns only the numbers. Gating the read meant the same person
    scored 36% on free and 82% on starter off identical history, because the
    skills were stripped before anything counted them.
    """
    import inspect
    import career_dna_service.main as career_main

    source = inspect.getsource(career_main.get_full_profile_endpoint)

    assert 'getattr(principal, "internal", False)' in source
    # The trusted-service return comes before the gate runs.
    assert source.index('getattr(principal, "internal", False)') < source.index(
        "apply_to_profile(profile, {})"
    )


def test_a_browser_still_gets_only_what_it_paid_for():
    """The lock is still real where it was always real."""
    import inspect
    import career_dna_service.main as career_main

    source = inspect.getsource(career_main.get_full_profile_endpoint)

    assert "apply_to_profile(profile, entitlements.get" in source
    assert "apply_to_profile(profile, {})" in source
