from __future__ import annotations

from settings import settings as app_settings


PLAN_LIMITS: dict[str, dict[str, object]] = {
    "free": {
        "chat_daily": 10,
        "roadmaps_total": 0,
        "voice_minutes_monthly": 15,
        "whatsapp": False,
        "coaching_model": "haiku",
        "live_research": False,
        "full_profile": False,
        "evidence_vault": True,
        "skills_intelligence": False,
        "resume_optimizer": False,
        "career_forecast": False,
        "future_career": False,
        "recruiter_view": False,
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
        "recruiter_view": False,
        "career_map": False,
        "work_style": False,
        "career_analytics": False,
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
        "career_map": True,
        "work_style": True,
        "career_analytics": True,
        "market_intel": True,
    },
}

METERED = ("chat_daily", "roadmaps_total", "voice_minutes_monthly")


def limit_for(plan: str, metric: str):
    return PLAN_LIMITS.get(plan, PLAN_LIMITS["free"]).get(metric)


# ── Ported from Updated-Starity-Merged ──

def model_for_plan(plan: str) -> str:
    tier = PLAN_LIMITS.get(plan, PLAN_LIMITS["free"]).get("coaching_model", "haiku")
    task_for_tier = {
        "haiku": "triage",
        "sonnet": "reasoning",
        "opus": "frontier",
    }
    return app_settings.model_for(task_for_tier.get(str(tier), "triage"))
