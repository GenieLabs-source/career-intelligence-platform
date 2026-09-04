from __future__ import annotations

import importlib
from types import SimpleNamespace

import pytest

from brain_api.entitlements import limits, usage


def test_subscription_plans_resolve_through_configured_model_tiers(monkeypatch):
    configured = {
        "triage": "configured-fast-model",
        "reasoning": "configured-reasoning-model",
        "frontier": "configured-frontier-model",
    }
    monkeypatch.setattr(
        limits,
        "app_settings",
        SimpleNamespace(model_for=lambda task: configured[task]),
    )

    assert limits.model_for_plan("free") == "configured-fast-model"
    assert limits.model_for_plan("starter") == "configured-reasoning-model"
    assert limits.model_for_plan("premium") == "configured-frontier-model"
    assert limits.model_for_plan("pro") == "configured-frontier-model"
    assert limits.model_for_plan("unknown") == "configured-fast-model"


@pytest.mark.asyncio
async def test_brain_chat_passes_the_subscribers_configured_model(monkeypatch):
    main = importlib.import_module("brain_api.main")
    reply_module = importlib.import_module("brain_api.coaching.reply")
    captured: dict[str, object] = {}

    async def allow_owner(*args, **kwargs):
        return "person-openrouter"

    async def consume(*args, **kwargs):
        return None

    async def selected_model(person_id: str) -> str:
        assert person_id == "person-openrouter"
        return "configured-plan-model"

    async def coach_reply(**kwargs):
        captured.update(kwargs)
        return "Model-routed response"

    async def active(*args, **kwargs):
        return None

    async def run_once(*, operation, **_kwargs):
        return await operation()

    async def write_turn(*_args, **_kwargs):
        return None

    async def no_replay(*_args, **_kwargs):
        return None

    monkeypatch.setattr(main, "_require_person_owner", allow_owner)
    monkeypatch.setattr(main, "_ensure_person_active", active)
    monkeypatch.setattr(usage, "check_and_consume", consume)
    monkeypatch.setattr(usage, "coaching_model_for", selected_model)
    monkeypatch.setattr(reply_module, "coach_reply_text", coach_reply)
    monkeypatch.setattr("brain_api.coaching.idempotency.run_once", run_once)
    monkeypatch.setattr("brain_api.coaching.memory.write_turn", write_turn)
    monkeypatch.setattr(
        "brain_api.coaching.memory.get_turn_by_idempotency_key",
        no_replay,
    )

    response = await main.brain_chat(
        main.ChatRequest(
            user_id="person-openrouter",
            message="Help me plan my next move",
            session_id="session-openrouter",
            request_id="request-openrouter",
        ),
        SimpleNamespace(),
    )

    assert response == {
        "reply": "Model-routed response",
        "session_id": "session-openrouter",
    }
    assert captured["model"] == "configured-plan-model"
    assert captured["person_id"] == "person-openrouter"
