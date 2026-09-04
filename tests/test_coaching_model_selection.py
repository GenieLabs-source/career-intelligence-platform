"""`/brain/chat` must be able to pick a model for the caller's plan.

Production returned 503 "chat_unavailable" for every message. The cause was a
one-line porting mistake: `coaching_model_for` was brought over from
Updated-Starity-Merged without the `model_for_plan` import it needs, so the call
raised `NameError` at runtime. Nothing caught it because no test ever called the
function, and an import-time check would not have found it either - the name is
only resolved when the line executes.

This exercises the call, so the next missing import fails here rather than in
front of a user.
"""

from __future__ import annotations

import pytest

import brain_api.entitlements.usage as usage
from brain_api.entitlements.limits import PLAN_LIMITS, model_for_plan


@pytest.mark.asyncio
@pytest.mark.parametrize("plan", sorted(PLAN_LIMITS))
async def test_every_plan_resolves_to_a_coaching_model(monkeypatch, plan):
    async def plan_for(_person_id):
        return plan

    monkeypatch.setattr(usage, "current_plan", plan_for)

    model = await usage.coaching_model_for("person-1")

    assert isinstance(model, str) and model.strip(), plan


@pytest.mark.asyncio
async def test_an_unknown_plan_falls_back_rather_than_raising(monkeypatch):
    async def plan_for(_person_id):
        return "a-plan-that-does-not-exist"

    monkeypatch.setattr(usage, "current_plan", plan_for)

    assert await usage.coaching_model_for("person-1") == model_for_plan("free")


def test_a_paid_plan_is_not_served_the_free_tier_model():
    """The selection has to actually differentiate, or the plan buys nothing."""
    free_model = model_for_plan("free")
    paid_models = {
        plan: model_for_plan(plan) for plan in PLAN_LIMITS if plan != "free"
    }

    assert any(model != free_model for model in paid_models.values()), paid_models
