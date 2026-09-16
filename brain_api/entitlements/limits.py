from __future__ import annotations

from settings import settings as app_settings


PLAN_LIMITS: dict[str, dict[str, object]] = {
    "free": {
        "chat_daily": 10,
        "roadmaps_total": 1,
        "voice_minutes_monthly": 15,
        "whatsapp": False,
        "coaching_model": "haiku",
        "live_research": False,
        "full_profile": True,
        "evidence_vault": False,
        "skills_intelligence": False,
        "resume_optimizer": True,
        "career_forecast": False,
        "future_career": False,
        "recruiter_view": False,
        "development_areas": False,
        "career_map": False,
        "work_style": False,
        "career_analytics": False,
        "market_intel": False,
    },
    "starter": {
        "chat_daily": 30,
        "roadmaps_total": 1,
        "voice_minutes_monthly": 60,
        "whatsapp": False,
        "coaching_model": "sonnet",
        "live_research": False,
        "full_profile": True,
        "evidence_vault": True,
        "skills_intelligence": True,
        "resume_optimizer": True,
        "career_forecast": True,
        "future_career": False,
        "recruiter_view": False,
        "development_areas": False,
        "career_map": False,
        "work_style": False,
        "career_analytics": False,
        "market_intel": False,
    },
    "premium": {
        "chat_daily": None,
        "roadmaps_total": None,
        "voice_minutes_monthly": 180,
        "whatsapp": True,
        "coaching_model": "opus",
        "live_research": True,
        "full_profile": True,
        "evidence_vault": True,
        "skills_intelligence": True,
        "resume_optimizer": True,
        "career_forecast": True,
        "future_career": True,
        "recruiter_view": True,
        "development_areas": False,
        "career_map": False,
        "work_style": False,
        "career_analytics": True,
        "market_intel": False,
    },
    "pro": {
        "chat_daily": None,
        "roadmaps_total": None,
        "voice_minutes_monthly": None,
        "whatsapp": True,
        "coaching_model": "opus",
        "live_research": True,
        "full_profile": True,
        "evidence_vault": True,
        "skills_intelligence": True,
        "resume_optimizer": True,
        "career_forecast": True,
        "future_career": True,
        "recruiter_view": True,
        "development_areas": True,
        "career_map": True,
        "work_style": True,
        "career_analytics": True,
        "market_intel": True,
    },
}

METERED = ("chat_daily", "roadmaps_total", "voice_minutes_monthly")

# Cheapest first. The table is cumulative - every boolean flips False -> True
# exactly once as you move up - so "a higher plan includes everything lower"
# needs no rank comparison anywhere: reading the flag for someone's own plan is
# always right. test_plan_entitlements.py pins that property, because the day
# it stops holding is the day rank-free logic would quietly grant the wrong
# things.
PLAN_ORDER = ("free", "starter", "premium", "pro")

# The gateable capabilities, as opposed to the metered allowances in METERED
# and settings like coaching_model.
FEATURE_FLAGS = tuple(sorted(
    name for name, value in PLAN_LIMITS["free"].items()
    if isinstance(value, bool)
))

ANNUAL_PLAN_TIERS = {
    "starter_annual": "starter",
    "premium_annual": "premium",
    "pro_annual": "pro",
}


def normalize_plan(plan: object) -> str:
    """Resolve stored plan IDs to a known entitlement tier, failing closed."""
    if not isinstance(plan, str):
        return "free"
    annual_tier = ANNUAL_PLAN_TIERS.get(plan)
    if annual_tier is not None:
        return annual_tier
    if plan in PLAN_LIMITS:
        return plan
    return "free"


def features_for(plan: object) -> dict[str, bool]:
    """Every capability flag resolved for one plan."""
    limits = PLAN_LIMITS.get(normalize_plan(plan), PLAN_LIMITS["free"])
    return {name: bool(limits.get(name)) for name in FEATURE_FLAGS}


def unlocks_at(feature: str) -> str | None:
    """The cheapest plan that includes a capability, or None if none does.

    Derived rather than written down, so upgrade prompts cannot drift from what
    is actually enforced.
    """
    for plan in PLAN_ORDER:
        if PLAN_LIMITS[plan].get(feature):
            return plan
    return None


def limit_for(plan: object, metric: str):
    return PLAN_LIMITS.get(normalize_plan(plan), PLAN_LIMITS["free"]).get(metric)


# ── Ported from Updated-Starity-Merged ──

def model_for_plan(plan: object) -> str:
    tier = PLAN_LIMITS.get(normalize_plan(plan), PLAN_LIMITS["free"]).get(
        "coaching_model", "haiku"
    )
    task_for_tier = {
        "haiku": "triage",
        "sonnet": "reasoning",
        "opus": "frontier",
    }
    return app_settings.model_for(task_for_tier.get(str(tier), "triage"))
