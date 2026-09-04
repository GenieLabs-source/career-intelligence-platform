from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

import brain_api.main as main
from brain_api.billing import store as billing_store
from brain_api.coaching import followup
from brain_api.entitlements import usage


@pytest.mark.parametrize(
    "field,value",
    [
        ("channel", "email"),
        ("frequency", "hourly"),
    ],
)
def test_followup_request_rejects_unknown_options(field, value):
    payload = {
        "user_id": "person-1",
        "consent": True,
        "channel": "webapp",
        "frequency": "weekly",
    }
    payload[field] = value

    with pytest.raises(ValidationError):
        main.FollowupConsentRequest(**payload)


def test_whatsapp_number_is_required_and_normalized_only_for_active_whatsapp():
    with pytest.raises(ValidationError):
        main.FollowupConsentRequest(
            user_id="person-1",
            consent=True,
            channel="whatsapp",
            frequency="daily",
        )

    with pytest.raises(ValidationError):
        main.FollowupConsentRequest(
            user_id="person-1",
            consent=True,
            channel="whatsapp",
            frequency="daily",
            whatsapp_number="12345",
        )

    active = main.FollowupConsentRequest(
        user_id="person-1",
        consent=True,
        channel="whatsapp",
        frequency="daily",
        whatsapp_number="+91 (98765) 43210",
    )
    assert active.whatsapp_number == "+919876543210"

    inactive = main.FollowupConsentRequest(
        user_id="person-1",
        consent=False,
        channel="whatsapp",
        frequency="daily",
        whatsapp_number="not-a-phone-number",
    )
    webapp = main.FollowupConsentRequest(
        user_id="person-1",
        consent=True,
        channel="webapp",
        frequency="daily",
        whatsapp_number="not-a-phone-number",
    )
    assert inactive.whatsapp_number is None
    assert webapp.whatsapp_number is None


@pytest.mark.asyncio
async def test_followup_options_publish_canonical_defaults():
    result = await main.followup_options()

    assert result == {
        "channels": sorted(followup.VALID_CHANNELS),
        "frequencies": list(followup.FREQUENCY_OPTIONS),
        "defaults": {
            "channel": followup.DEFAULT_CHANNEL,
            "frequency": followup.DEFAULT_FREQUENCY,
        },
    }


@pytest.mark.asyncio
async def test_followup_write_failure_is_retryable_503(monkeypatch):
    async def owner(*_args, **_kwargs):
        return "person-1"

    async def unavailable(**_kwargs):
        raise followup.FollowupPersistenceUnavailable("database offline")

    monkeypatch.setattr(main, "_require_person_owner", owner)
    monkeypatch.setattr(followup, "set_preference", unavailable)

    with pytest.raises(HTTPException) as error:
        await main.followup_consent(
            main.FollowupConsentRequest(
                user_id="person-1",
                consent=True,
                channel="webapp",
                frequency="weekly",
            ),
            SimpleNamespace(),
        )

    assert error.value.status_code == 503
    assert error.value.detail == {
        "error": "followup_store_unavailable",
        "message": "Your follow-up settings could not be saved. Please retry.",
        "retryable": True,
    }


@pytest.mark.asyncio
async def test_followup_service_wraps_transaction_write_failure(monkeypatch):
    class Transaction:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *_args):
            return None

    class Connection:
        closed = False

        def transaction(self):
            return Transaction()

        async def execute(self, *_args):
            raise OSError("database offline")

        async def close(self):
            self.closed = True

    connection = Connection()

    async def connect():
        return connection

    async def active(*_args, **_kwargs):
        return True

    monkeypatch.setattr(followup, "connect", connect)
    monkeypatch.setattr(followup, "person_write_allowed", active)

    with pytest.raises(followup.FollowupPersistenceUnavailable):
        await followup.set_preference(
            person_id="person-1",
            consent=True,
            channel="webapp",
            frequency="weekly",
        )

    assert connection.closed is True


@pytest.mark.asyncio
async def test_whatsapp_entitlement_reports_actual_plan(monkeypatch):
    async def owner(*_args, **_kwargs):
        return "person-1"

    async def starter(_person_id):
        return "starter"

    monkeypatch.setattr(main, "_require_person_owner", owner)
    monkeypatch.setattr(usage, "current_plan", starter)

    response = await main.followup_consent(
        main.FollowupConsentRequest(
            user_id="person-1",
            consent=True,
            channel="whatsapp",
            frequency="weekly",
            whatsapp_number="+919876543210",
        ),
        SimpleNamespace(),
    )

    assert response.status_code == 402
    assert json.loads(response.body)["plan"] == "starter"


@pytest.mark.asyncio
async def test_followup_entitlement_store_failure_is_retryable_503(monkeypatch):
    async def owner(*_args, **_kwargs):
        return "person-1"

    async def unavailable(_person_id):
        raise billing_store.SubscriptionStoreUnavailable("database offline")

    monkeypatch.setattr(main, "_require_person_owner", owner)
    monkeypatch.setattr(usage, "current_plan", unavailable)

    with pytest.raises(HTTPException) as error:
        await main.followup_consent(
            main.FollowupConsentRequest(
                user_id="person-1",
                consent=True,
                channel="whatsapp",
                frequency="weekly",
                whatsapp_number="+919876543210",
            ),
            SimpleNamespace(),
        )

    assert error.value.status_code == 503
    assert error.value.detail["error"] == "subscription_store_unavailable"
    assert error.value.detail["retryable"] is True


@pytest.mark.asyncio
async def test_production_metered_actions_fail_closed_without_redis(monkeypatch):
    async def free_plan(_person_id):
        return "free"

    monkeypatch.setenv("BRAIN_ENV", "production")
    monkeypatch.setattr(usage, "current_plan", free_plan)
    monkeypatch.setattr(usage, "_redis", lambda: None)

    with pytest.raises(usage.UsageStoreUnavailable):
        await usage.check_and_consume("person-1", "chat_daily")
    with pytest.raises(usage.UsageStoreUnavailable):
        await usage.voice_allowance("person-1")
    with pytest.raises(usage.UsageStoreUnavailable):
        await usage.consume_minutes_once("person-1", "session-1", 1.0)
    with pytest.raises(usage.UsageStoreUnavailable):
        await usage.get_usage("person-1")


@pytest.mark.asyncio
async def test_development_without_redis_keeps_local_behavior(monkeypatch):
    async def free_plan(_person_id):
        return "free"

    monkeypatch.setenv("BRAIN_ENV", "development")
    monkeypatch.setattr(usage, "current_plan", free_plan)
    monkeypatch.setattr(usage, "_redis", lambda: None)

    assert await usage.check_and_consume("person-1", "chat_daily") is False
    assert await usage.voice_allowance("person-1") == {
        "allowed": True,
        "remaining": 15,
        "limit": 15,
        "plan": "free",
    }
    assert await usage.consume_minutes_once("person-1", "session-1", 1.0) is False
    assert (await usage.get_usage("person-1"))["usage"]["chat_daily"] == {
        "used": 0,
        "limit": 10,
    }


@pytest.mark.asyncio
async def test_usage_routes_return_structured_retryable_503(monkeypatch):
    async def owner(*_args, **_kwargs):
        return "person-1"

    async def unavailable(*_args, **_kwargs):
        raise usage.UsageStoreUnavailable("Redis offline")

    monkeypatch.setattr(main, "_require_person_owner", owner)
    monkeypatch.setattr(usage, "get_usage", unavailable)
    monkeypatch.setattr(usage, "voice_allowance", unavailable)
    monkeypatch.setattr(usage, "consume_minutes_once", unavailable)

    calls = [
        main.billing_usage("person-1", SimpleNamespace()),
        main.billing_voice_allowance("person-1", SimpleNamespace()),
        main.billing_voice_usage(
            main.VoiceUsageRequest(
                user_id="person-1",
                session_id="session-1",
                minutes=1,
            ),
            SimpleNamespace(),
        ),
    ]
    for call in calls:
        with pytest.raises(HTTPException) as error:
            await call
        assert error.value.status_code == 503
        assert error.value.detail["error"] == "usage_store_unavailable"
        assert error.value.detail["retryable"] is True


@pytest.mark.asyncio
async def test_readiness_is_not_ready_when_redis_is_unavailable(monkeypatch):
    async def dependencies():
        return {"postgres": True, "postgres_schema": True, "redis": False}

    monkeypatch.setenv("BRAIN_ENV", "development")
    monkeypatch.setattr(main, "_runtime_dependency_readiness", dependencies)

    response = await main.readiness()

    assert response.status_code == 503
    payload = json.loads(response.body)
    assert payload["status"] == "not_ready"
    assert payload["dependencies"]["redis"] is False


@pytest.mark.asyncio
async def test_production_readiness_requires_explicit_redis_configuration(
    monkeypatch,
):
    from brain_api.cache import redis_cache

    class Connection:
        async def fetchval(self, query, *_args):
            return 1 if query.strip() == "SELECT 1" else True

        async def close(self):
            return None

    async def connect(_dsn):
        return Connection()

    def unexpected_redis_client():
        raise AssertionError("an unconfigured production Redis must not be used")

    monkeypatch.setenv("BRAIN_ENV", "production")
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setattr(main, "_asyncpg_dsn", lambda: "postgresql://test")
    monkeypatch.setattr(main.asyncpg, "connect", connect)
    monkeypatch.setattr(redis_cache, "_get_redis", unexpected_redis_client)

    dependencies = await main._runtime_dependency_readiness()

    assert dependencies == {
        "postgres": True,
        "postgres_schema": True,
        "redis": False,
    }
