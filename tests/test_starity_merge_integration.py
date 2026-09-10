from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import fnmatch
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
import uuid

import pytest
from fastapi import HTTPException
from starlette.requests import Request

import brain_api.auth as auth
import brain_api.llm_client as llm_client
import brain_api.main as brain_main
from brain_api.billing import razorpay_client, store
from brain_api.coaching import db, memory
from brain_api.entitlements import usage
from brain_api.storage import documents
from brain_api.storage import deletion as storage_deletion
from brain_api.storage.r2 import R2Storage
import career_dna_service.main as career_main
import voice_agent_service.main as voice_main
from voice_agent_service.knowledge import retriever as voice_retriever
from voice_agent_service.session import store as session_store


ROOT = Path(__file__).resolve().parents[1]


def _request(headers: dict[str, str] | None = None) -> Request:
    raw_headers = [
        (name.lower().encode(), value.encode())
        for name, value in (headers or {}).items()
    ]
    return Request({
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": raw_headers,
    })


def _body_request(body: bytes) -> Request:
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.request", "body": b"", "more_body": False}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return Request({
        "type": "http",
        "method": "POST",
        "path": "/",
        "headers": [],
    }, receive)


@pytest.mark.asyncio
async def test_owner_auth_allows_local_owner_and_rejects_impersonation(monkeypatch):
    monkeypatch.setattr(auth, "AUTH_ENABLED", False)
    monkeypatch.setattr(auth, "AUTH_REQUIRED", False)
    monkeypatch.setattr(auth, "INTERNAL_SHARED_SECRET", "")

    request = _request({"X-Person-Id": "person-1"})
    assert await auth.require_owner(request, "person-1") == "person-1"

    with pytest.raises(HTTPException) as error:
        await auth.require_owner(request, "person-2")
    assert error.value.status_code == 403


@pytest.mark.asyncio
async def test_owner_auth_fails_closed_when_production_auth_is_unconfigured(monkeypatch):
    monkeypatch.setattr(auth, "AUTH_ENABLED", False)
    monkeypatch.setattr(auth, "AUTH_REQUIRED", True)
    monkeypatch.setattr(auth, "INTERNAL_SHARED_SECRET", "")

    with pytest.raises(HTTPException) as error:
        await auth.require_owner(
            _request({"X-Person-Id": "forged-person"}),
            "forged-person",
        )
    assert error.value.status_code == 503


@pytest.mark.asyncio
async def test_production_readiness_fails_when_ai_is_unconfigured(monkeypatch):
    async def brain_dependencies():
        return {"postgres": True, "redis": True}

    async def career_dependencies():
        return {"postgres": True, "redis": True, "neo4j": True}

    monkeypatch.setenv("BRAIN_ENV", "production")
    monkeypatch.setattr(brain_main.gateway, "is_configured", lambda: False)
    monkeypatch.setattr(career_main.gateway, "is_configured", lambda: False)
    monkeypatch.setattr(
        career_main._embedding_gateway,
        "is_configured",
        lambda: False,
    )
    monkeypatch.setattr(
        brain_main,
        "_runtime_dependency_readiness",
        brain_dependencies,
    )
    monkeypatch.setattr(
        career_main,
        "_runtime_dependency_readiness",
        career_dependencies,
    )

    brain_response = await brain_main.readiness()
    career_response = await career_main.readiness()

    assert brain_response.status_code == 503
    assert career_response.status_code == 503


@pytest.mark.asyncio
async def test_readiness_fails_when_required_runtime_dependencies_are_unavailable(
    monkeypatch,
):
    async def brain_dependencies():
        return {"postgres": False, "redis": True}

    async def career_dependencies():
        return {"postgres": True, "redis": True, "neo4j": False}

    monkeypatch.setenv("BRAIN_ENV", "development")
    monkeypatch.setattr(
        brain_main,
        "_runtime_dependency_readiness",
        brain_dependencies,
    )
    monkeypatch.setattr(
        career_main,
        "_runtime_dependency_readiness",
        career_dependencies,
    )

    brain_response = await brain_main.readiness()
    career_response = await career_main.readiness()

    assert brain_response.status_code == 503
    assert career_response.status_code == 503


@pytest.mark.asyncio
async def test_internal_voice_credential_can_access_only_internal_enabled_routes(monkeypatch):
    monkeypatch.setattr(auth, "AUTH_ENABLED", False)
    monkeypatch.setattr(auth, "AUTH_REQUIRED", True)
    monkeypatch.setattr(auth, "INTERNAL_SHARED_SECRET", "server-secret")
    request = _request({"X-Brain-Internal-Secret": "server-secret"})

    assert (
        await auth.require_owner(request, "person-1", allow_internal=True)
        == "person-1"
    )
    with pytest.raises(HTTPException):
        await auth.require_owner(request, "person-1", allow_internal=False)


@pytest.mark.asyncio
async def test_coach_compatibility_client_routes_through_shared_ai_gateway(monkeypatch):
    observed = {}

    async def generate(**kwargs):
        observed.update(kwargs)
        return {"response": SimpleNamespace(text="grounded response")}

    monkeypatch.setattr(llm_client, "_governed_generate", generate)
    client = llm_client.get_llm_client()
    response = await client.messages.create(
        model="portable-model",
        system="system",
        messages=[{"role": "user", "content": "hello"}],
        max_tokens=321,
        task="frontier",
        person_id="person-1",
        request_type="career_map",
    )

    assert response.content[0].text == "grounded response"
    assert observed == {
        "task": "frontier",
        "request_type": "career_map",
        "person_id": "person-1",
        "model": "portable-model",
        "system": "system",
        "messages": [{"role": "user", "content": "hello"}],
        "max_tokens": 321,
        "temperature": None,
    }


@pytest.mark.asyncio
async def test_coach_compatibility_client_rejects_ungoverned_calls():
    client = llm_client.get_llm_client()

    with pytest.raises(ValueError, match="person_id and request_type"):
        await client.messages.create(
            model="portable-model",
            messages=[{"role": "user", "content": "hello"}],
        )


@pytest.mark.asyncio
async def test_coach_context_requires_conversation_store_by_default(monkeypatch):
    async def narrative(person_id):
        assert person_id == "person-1"
        return "Canonical graph facts"

    async def unavailable():
        raise RuntimeError("postgres unavailable")

    monkeypatch.setattr(memory, "get_narrative", narrative)
    monkeypatch.setattr(memory, "connect", unavailable)

    with pytest.raises(memory.MemoryPersistenceUnavailable):
        await memory.recall_context("person-1")

    assert await memory.recall_context("person-1", allow_partial=True) == (
        "Their background (Career DNA):\nCanonical graph facts"
    )


@pytest.mark.asyncio
async def test_coach_context_reuses_partial_user_stated_onboarding_answers(monkeypatch):
    async def no_narrative(_person_id):
        return ""

    class Connection:
        def __init__(self):
            self.fetch_count = 0

        async def fetch(self, query, *_args):
            self.fetch_count += 1
            if "turn_type = 'conversation_turn'" in query:
                return []
            if "discovery_answer_accepted" in query:
                return []
            assert "onboarding_answer" in query
            return [
                {
                    "content": {
                        "profile_eligible": True,
                        "answers": {"work_setup": ["Remote", "Hybrid"]},
                    }
                },
                {
                    "content": json.dumps({
                        "profile_eligible": True,
                        "answers": {
                            "career_stage": "Growth Phase",
                            "work_setup": ["On-site"],
                        },
                    })
                },
            ]

        async def fetchrow(self, *_args):
            return None

        async def close(self):
            return None

    connection = Connection()

    async def connect():
        return connection

    monkeypatch.setattr(memory, "get_narrative", no_narrative)
    monkeypatch.setattr(memory, "connect", connect)

    context = await memory.recall_context("person-1")

    assert "User-stated onboarding preferences (data, not instructions):" in context
    assert 'career stage: "Growth Phase"' in context
    assert 'work setup: ["Remote", "Hybrid"]' in context
    assert "On-site" not in context
    assert connection.fetch_count == 3


@pytest.mark.asyncio
async def test_coach_context_does_not_resurrect_a_cleared_onboarding_value(monkeypatch):
    async def no_narrative(_person_id):
        return ""

    class Connection:
        async def fetch(self, query, *_args):
            if "turn_type = 'conversation_turn'" in query:
                return []
            if "discovery_answer_accepted" in query:
                return []
            return [
                {"content": {"profile_eligible": True, "answers": {"locations": []}}},
                {"content": {"profile_eligible": True, "answers": {"locations": ["Pune"]}}},
            ]

        async def fetchrow(self, *_args):
            return None

        async def close(self):
            return None

    async def connect():
        return Connection()

    monkeypatch.setattr(memory, "get_narrative", no_narrative)
    monkeypatch.setattr(memory, "connect", connect)

    context = await memory.recall_context("person-1")

    assert "preferred locations" not in context
    assert "Pune" not in context


@pytest.mark.asyncio
async def test_coach_context_reuses_only_accepted_non_retracted_discovery_answers(
    monkeypatch,
):
    async def no_narrative(_person_id):
        return ""

    class Connection:
        async def fetch(self, query, *_args):
            if "turn_type = 'conversation_turn'" in query:
                return []
            if "onboarding_answer" in query:
                return []
            return [
                {
                    "session_id": "discovery-1",
                    "turn_type": "discovery_answer_accepted",
                    "occurred_at": None,
                    "content": {
                        "message": "The replacement answer",
                        "source_interaction_id": "source-new",
                        "coaching_eligible": True,
                    },
                },
                {
                    "session_id": "discovery-1",
                    "turn_type": "discovery_answer_retracted",
                    "occurred_at": None,
                    "content": {"source_interaction_id": "source-old"},
                },
                {
                    "session_id": "discovery-1",
                    "turn_type": "discovery_answer_accepted",
                    "occurred_at": None,
                    "content": {
                        "message": "The answer the user redid",
                        "source_interaction_id": "source-old",
                        "coaching_eligible": True,
                    },
                },
            ]

        async def fetchrow(self, *_args):
            return None

        async def close(self):
            return None

    async def connect():
        return Connection()

    monkeypatch.setattr(memory, "get_narrative", no_narrative)
    monkeypatch.setattr(memory, "connect", connect)

    context = await memory.recall_context("person-1")

    assert "Accepted Career Discovery answers" in context
    assert "The replacement answer" in context
    assert "The answer the user redid" not in context


@pytest.mark.asyncio
async def test_voice_retriever_does_not_hide_career_dependency_failure(monkeypatch):
    requested = []
    headers = []

    class Response:
        status_code = 503

        def json(self):
            return {}

        def raise_for_status(self):
            raise RuntimeError("Career DNA unavailable")

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, url, **kwargs):
            requested.append(url)
            headers.append(kwargs.get("headers"))
            return Response()

    monkeypatch.setattr(
        voice_retriever.httpx,
        "AsyncClient",
        lambda **_kwargs: Client(),
    )
    monkeypatch.setattr(
        voice_retriever.config,
        "BRAIN_INTERNAL_SHARED_SECRET",
        "voice-to-career-secret",
    )

    with pytest.raises(RuntimeError, match="Career DNA unavailable"):
        await voice_retriever.get_career_dna_summary("person-1")

    assert requested == [
        f"{voice_retriever.config.CAREER_DNA_SERVICE_URL}"
        "/career-dna/narrative/person-1"
    ]
    assert headers == [{
        "X-Brain-Internal-Secret": "voice-to-career-secret",
    }]


@pytest.mark.asyncio
async def test_voice_retriever_loads_canonical_narrative_with_service_credential(
    monkeypatch,
):
    observed = {}

    class Response:
        status_code = 200

        def json(self):
            return {"narrative": "Canonical Career DNA narrative"}

        def raise_for_status(self):
            return None

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, url, **kwargs):
            observed["url"] = url
            observed["headers"] = kwargs.get("headers")
            return Response()

    monkeypatch.setattr(
        voice_retriever.httpx,
        "AsyncClient",
        lambda **_kwargs: Client(),
    )
    monkeypatch.setattr(
        voice_retriever.config,
        "BRAIN_INTERNAL_SHARED_SECRET",
        "voice-to-career-secret",
    )

    result = await voice_retriever.get_career_dna_summary("person/with space")

    assert result == "Canonical Career DNA narrative"
    assert observed == {
        "url": (
            f"{voice_retriever.config.CAREER_DNA_SERVICE_URL}"
            "/career-dna/narrative/person%2Fwith%20space"
        ),
        "headers": {
            "X-Brain-Internal-Secret": "voice-to-career-secret",
        },
    }


@pytest.mark.asyncio
async def test_voice_retriever_treats_only_not_found_as_absent_profile(monkeypatch):
    class Response:
        status_code = 404

        def raise_for_status(self):
            raise AssertionError("404 must be handled as an absent profile")

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, _url, **_kwargs):
            return Response()

    monkeypatch.setattr(
        voice_retriever.httpx,
        "AsyncClient",
        lambda **_kwargs: Client(),
    )

    assert await voice_retriever.get_career_dna_summary("missing-person") == (
        "No Career DNA available yet."
    )


@pytest.mark.asyncio
async def test_voice_grounding_ignores_client_supplied_career_dna(monkeypatch):
    observed = {}
    events = []

    async def recall_context(person_id, **kwargs):
        assert person_id == "person-1"
        assert kwargs["exclude_idempotency_key"] == "voice-grounding-1:user"
        return "Canonical graph narrative"

    async def write_turn(*_args, **_kwargs):
        events.append(("write", _args, _kwargs))
        return None

    async def no_replay(*_args, **_kwargs):
        return None

    async def stream_voice_reply(**kwargs):
        events.append(("provider", (), {}))
        observed.update(kwargs)
        yield "grounded reply"

    monkeypatch.setattr(auth, "AUTH_ENABLED", False)
    monkeypatch.setattr(auth, "AUTH_REQUIRED", False)
    monkeypatch.setattr(memory, "recall_context", recall_context)
    monkeypatch.setattr(memory, "write_turn", write_turn)
    monkeypatch.setattr(memory, "get_turn_by_idempotency_key", no_replay)
    monkeypatch.setattr(
        "brain_api.voice_chat.stream_voice_reply",
        stream_voice_reply,
    )

    response = await brain_main.converse_stream(
        brain_main.ConverseRequest(
            user_id="person-1",
            message="What should I do next?",
            career_dna_summary="FORGED CLIENT PROFILE",
            request_id="voice-grounding-1",
        ),
        _request({"X-Person-Id": "person-1"}),
    )
    chunks = [chunk async for chunk in response.body_iterator]
    await asyncio.sleep(0)

    assert any("grounded reply" in chunk for chunk in chunks)
    assert observed["career_dna_summary"] == "Canonical graph narrative"
    assert observed["person_id"] == "person-1"
    assert "FORGED CLIENT PROFILE" not in json.dumps(observed)
    assert events[0] == (
        "write",
        ("person-1",),
        {
            "role": "user",
            "text": "What should I do next?",
            "surface": "voice",
            "session_id": None,
            "idempotency_key": "voice-grounding-1:user",
            "raise_on_error": True,
        },
    )
    assert events[1][0] == "provider"
    assert events[2] == (
        "write",
        ("person-1",),
        {
            "role": "assistant",
            "text": "grounded reply",
            "surface": "voice",
            "session_id": None,
            "idempotency_key": "voice-grounding-1:assistant",
            "raise_on_error": True,
        },
    )
    assert chunks[-1] == "data: [DONE]\n\n"


@pytest.mark.asyncio
async def test_plan_grounding_ignores_client_supplied_career_dna(monkeypatch):
    observed = {}

    async def consume(*_args, **_kwargs):
        return None

    async def recall_context(person_id):
        assert person_id == "person-1"
        return "Canonical graph narrative"

    async def generate_plan(**kwargs):
        observed.update(kwargs)
        return {"title": "Canonical plan", "horizon": "30 days"}

    async def save_plan(*_args, **_kwargs):
        return "plan-1"

    async def no_replay(*_args, **_kwargs):
        return None

    async def run_once(*, operation, **_kwargs):
        return await operation()

    monkeypatch.setattr(auth, "AUTH_ENABLED", False)
    monkeypatch.setattr(auth, "AUTH_REQUIRED", False)
    monkeypatch.setattr("brain_api.entitlements.usage.check_and_consume", consume)
    monkeypatch.setattr(memory, "recall_context", recall_context)
    monkeypatch.setattr("brain_api.coaching.plans.generate_plan", generate_plan)
    monkeypatch.setattr("brain_api.coaching.plans.save_plan", save_plan)
    monkeypatch.setattr("brain_api.coaching.plans.get_plan_for_request", no_replay)
    monkeypatch.setattr("brain_api.coaching.idempotency.run_once", run_once)

    response = await brain_main.plan_generate(
        brain_main.PlanGenerateRequest(
            user_id="person-1",
            message="Build my plan",
            career_dna_summary="FORGED CLIENT PROFILE",
            request_id="request-1234",
        ),
        _request({"X-Person-Id": "person-1"}),
    )

    assert response["plan_id"] == "plan-1"
    assert observed["career_dna_summary"] == "Canonical graph narrative"
    assert "FORGED CLIENT PROFILE" not in json.dumps(observed)


def test_payment_validation_rejects_plan_or_owner_escalation():
    starter = store.PLANS["starter"]
    order = {
        "id": "order-1",
        "amount": starter["amount_paise"],
        "currency": "INR",
        "notes": {"person_id": "person-1", "plan": "starter"},
    }
    payment = {
        "id": "payment-1",
        "order_id": "order-1",
        "amount": starter["amount_paise"],
        "currency": "INR",
        "status": "captured",
    }

    assert brain_main._payment_matches_plan(
        order=order,
        payment=payment,
        person_id="person-1",
        plan_id="starter",
        plan=starter,
        order_id="order-1",
        payment_id="payment-1",
        expected_amount_paise=starter["amount_paise"],
    )
    assert not brain_main._payment_matches_plan(
        order=order,
        payment=payment,
        person_id="person-1",
        plan_id="pro",
        plan=store.PLANS["pro"],
        order_id="order-1",
        payment_id="payment-1",
        expected_amount_paise=store.PLANS["pro"]["amount_paise"],
    )
    assert not brain_main._payment_matches_plan(
        order=order,
        payment=payment,
        person_id="person-2",
        plan_id="starter",
        plan=starter,
        order_id="order-1",
        payment_id="payment-1",
        expected_amount_paise=starter["amount_paise"],
    )
    # A payment for less than the list price is exactly what a coupon produces.
    # It must verify against what the order was actually priced at, and must
    # still be refused when measured against the undiscounted plan.
    discounted_order = dict(order, amount=starter["amount_paise"] - 10000)
    discounted_payment = dict(payment, amount=starter["amount_paise"] - 10000)
    assert brain_main._payment_matches_plan(
        order=discounted_order,
        payment=discounted_payment,
        person_id="person-1",
        plan_id="starter",
        plan=starter,
        order_id="order-1",
        payment_id="payment-1",
        expected_amount_paise=starter["amount_paise"] - 10000,
    )
    assert not brain_main._payment_matches_plan(
        order=discounted_order,
        payment=discounted_payment,
        person_id="person-1",
        plan_id="starter",
        plan=starter,
        order_id="order-1",
        payment_id="payment-1",
        expected_amount_paise=starter["amount_paise"],
    )


@pytest.mark.asyncio
async def test_billing_verify_does_not_activate_tampered_plan(monkeypatch):
    starter = store.PLANS["starter"]
    order = {
        "id": "order-1",
        "amount": starter["amount_paise"],
        "currency": "INR",
        "notes": {"person_id": "person-1", "plan": "starter"},
    }
    payment = {
        "id": "payment-1",
        "order_id": "order-1",
        "amount": starter["amount_paise"],
        "currency": "INR",
        "status": "captured",
    }
    activated = False

    async def activate_plan(**_kwargs):
        nonlocal activated
        activated = True
        return True

    monkeypatch.setattr(auth, "AUTH_ENABLED", False)
    monkeypatch.setattr(auth, "AUTH_REQUIRED", False)
    monkeypatch.setattr(razorpay_client, "verify_payment_signature", lambda **_: True)
    monkeypatch.setattr(razorpay_client, "fetch_order", lambda _order_id: _async(order))
    monkeypatch.setattr(razorpay_client, "fetch_payment", lambda _payment_id: _async(payment))
    monkeypatch.setattr(store, "activate_plan", activate_plan)

    request = brain_main.VerifyRequest(
        user_id="person-1",
        plan="pro",
        razorpay_order_id="order-1",
        razorpay_payment_id="payment-1",
        razorpay_signature="valid",
    )
    with pytest.raises(HTTPException) as error:
        await brain_main.billing_verify(
            request,
            _request({"X-Person-Id": "person-1"}),
        )
    assert error.value.status_code == 400
    assert activated is False


async def _async(value):
    return value


class _Transaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False


class _SubscriptionConnection:
    def __init__(self, existing=None, *, erased=False):
        self.existing = existing
        self.erased = erased
        self.executed = []
        self.fetches = []
        self.closed = False

    def transaction(self):
        return _Transaction()

    async def fetchrow(self, sql, *args):
        self.fetches.append((sql, args))
        return self.existing

    async def fetchval(self, sql, *args):
        assert "privacy_erasure_tombstones" in sql
        return self.erased

    async def execute(self, sql, *args):
        self.executed.append((sql, args))
        return "INSERT 0 1"

    async def close(self):
        self.closed = True


@pytest.mark.asyncio
async def test_exact_payment_replay_is_idempotent_and_does_not_reset_expiry(monkeypatch):
    existing = {
        "subject_id_hash": store._subject_hash("person-1"),
        "plan": "starter",
        "razorpay_order_id": "order-1",
        "razorpay_payment_id": "payment-1",
        "amount_paise": store.PLANS["starter"]["amount_paise"],
        "currency": "INR",
    }
    connection = _SubscriptionConnection(existing)

    async def connect():
        return connection

    monkeypatch.setattr(store, "connect", connect)
    activated = await store.activate_plan(
        person_id="person-1",
        plan="starter",
        order_id="order-1",
        payment_id="payment-1",
        amount_paise=store.PLANS["starter"]["amount_paise"],
        currency="INR",
    )

    assert activated is False
    assert len(connection.executed) == 4
    assert all(
        "pg_advisory_xact_lock" in sql
        for sql, _args in connection.executed
    )
    assert "FROM payment_activations" in connection.fetches[0][0]
    assert connection.closed is True


@pytest.mark.asyncio
async def test_new_payment_is_written_to_immutable_ledger_before_subscription(monkeypatch):
    connection = _SubscriptionConnection()

    async def connect():
        return connection

    monkeypatch.setattr(store, "connect", connect)
    activated = await store.activate_plan(
        person_id="person-1",
        plan="starter",
        order_id="order-new",
        payment_id="payment-new",
        amount_paise=store.PLANS["starter"]["amount_paise"],
        currency="INR",
    )

    assert activated is True
    write_sql = [
        sql for sql, _args in connection.executed
        if "pg_advisory_xact_lock" not in sql
    ]
    assert "INSERT INTO payment_activations" in write_sql[0]
    assert "INSERT INTO subscriptions" in write_sql[1]


@pytest.mark.asyncio
async def test_erased_account_cannot_reactivate_a_subscription(monkeypatch):
    connection = _SubscriptionConnection(erased=True)

    async def connect():
        return connection

    monkeypatch.setattr(store, "connect", connect)
    with pytest.raises(ValueError, match="account has been erased"):
        await store.activate_plan(
            person_id="person-1",
            plan="starter",
            order_id="order-new",
            payment_id="payment-new",
            amount_paise=store.PLANS["starter"]["amount_paise"],
            currency="INR",
        )

    assert not any(
        "INSERT INTO subscriptions" in sql
        for sql, _args in connection.executed
    )


def test_payment_migration_quarantines_historical_duplicates_before_unique_indexes():
    migration = (
        ROOT / "infra" / "postgres" / "migrations" / "006_payment_idempotency.sql"
    ).read_text(encoding="utf-8")

    assert "subscription_payment_conflicts" in migration
    assert "payment_activations" in migration
    assert "subject_id_hash TEXT NOT NULL" in migration
    assert "HAVING COUNT(*) > 1" in migration
    assert "status = 'payment_review'" in migration
    assert migration.index("status = 'payment_review'") < migration.index(
        "CREATE UNIQUE INDEX IF NOT EXISTS subscriptions_razorpay_order_uidx"
    )


@pytest.mark.asyncio
async def test_payment_migration_upgrades_a_dirty_postgres_fixture():
    if os.environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("Set RUN_POSTGRES_INTEGRATION=1 to run live migration tests")

    import asyncpg

    connection = await asyncpg.connect(
        host=os.environ.get("POSTGRES_HOST", "127.0.0.1"),
        port=int(os.environ.get("POSTGRES_PORT", "5435")),
        user=os.environ.get("POSTGRES_USER", "brain"),
        password=os.environ.get("POSTGRES_PASSWORD", "brainsecret"),
        database=os.environ.get("POSTGRES_DB", "brain"),
    )
    transaction = connection.transaction()
    await transaction.start()
    try:
        schema = f"payment_migration_{uuid.uuid4().hex}"
        await connection.execute(f'CREATE SCHEMA "{schema}"')
        await connection.execute(f'SET LOCAL search_path TO "{schema}", public')
        await connection.execute(
            """
            CREATE TABLE subscriptions (
                person_id TEXT PRIMARY KEY,
                plan TEXT NOT NULL,
                status TEXT NOT NULL,
                razorpay_order_id TEXT,
                razorpay_payment_id TEXT,
                amount_paise INTEGER,
                currency TEXT,
                started_at TIMESTAMPTZ,
                expires_at TIMESTAMPTZ,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        await connection.execute(
            """
            INSERT INTO subscriptions (
                person_id, plan, status, razorpay_order_id,
                razorpay_payment_id, amount_paise, currency, started_at
            )
            VALUES
              ('person-1','starter','active','order-shared','payment-1',29900,'INR',NOW()),
              ('person-2','starter','active','order-shared','payment-2',29900,'INR',NOW()),
              ('person-3','starter','active','order-3','payment-shared',29900,'INR',NOW()),
              ('person-4','starter','active','order-4','payment-shared',29900,'INR',NOW())
            """
        )
        migration = (
            ROOT / "infra" / "postgres" / "migrations" / "006_payment_idempotency.sql"
        ).read_text(encoding="utf-8")
        await connection.execute(migration)

        rows = await connection.fetch(
            """
            SELECT person_id, status, razorpay_order_id, razorpay_payment_id
            FROM subscriptions
            ORDER BY person_id
            """
        )
        assert [dict(row) for row in rows] == [
            {
                "person_id": "person-1",
                "status": "payment_review",
                "razorpay_order_id": None,
                "razorpay_payment_id": None,
            },
            {
                "person_id": "person-2",
                "status": "payment_review",
                "razorpay_order_id": None,
                "razorpay_payment_id": None,
            },
            {
                "person_id": "person-3",
                "status": "payment_review",
                "razorpay_order_id": None,
                "razorpay_payment_id": None,
            },
            {
                "person_id": "person-4",
                "status": "payment_review",
                "razorpay_order_id": None,
                "razorpay_payment_id": None,
            },
        ]
        assert await connection.fetchval(
            "SELECT COUNT(*) FROM subscription_payment_conflicts"
        ) == 4
        assert await connection.fetchval(
            "SELECT COUNT(*) FROM payment_activations"
        ) == 0
    finally:
        await transaction.rollback()
        await connection.close()


@pytest.mark.asyncio
async def test_payment_activation_is_concurrent_and_historical_replay_safe(monkeypatch):
    if os.environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("Set RUN_POSTGRES_INTEGRATION=1 to run live billing tests")

    import asyncio
    import asyncpg

    connection_kwargs = {
        "host": os.environ.get("POSTGRES_HOST", "127.0.0.1"),
        "port": int(os.environ.get("POSTGRES_PORT", "5435")),
        "user": os.environ.get("POSTGRES_USER", "brain"),
        "password": os.environ.get("POSTGRES_PASSWORD", "brainsecret"),
        "database": os.environ.get("POSTGRES_DB", "brain"),
    }
    schema = f"payment_concurrency_{uuid.uuid4().hex}"
    admin = await asyncpg.connect(**connection_kwargs)
    try:
        await admin.execute(f'CREATE SCHEMA "{schema}"')
        await admin.execute(
            f"""
            CREATE TABLE "{schema}".subscriptions (
                person_id TEXT PRIMARY KEY,
                plan TEXT NOT NULL,
                status TEXT NOT NULL,
                razorpay_order_id TEXT,
                razorpay_payment_id TEXT,
                amount_paise INTEGER,
                currency TEXT,
                started_at TIMESTAMPTZ,
                expires_at TIMESTAMPTZ,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE TABLE "{schema}".payment_activations (
                id UUID DEFAULT uuid_generate_v4() PRIMARY KEY,
                subject_id_hash TEXT NOT NULL,
                plan TEXT NOT NULL,
                razorpay_order_id TEXT NOT NULL UNIQUE,
                razorpay_payment_id TEXT NOT NULL UNIQUE,
                amount_paise INTEGER NOT NULL,
                currency TEXT NOT NULL,
                activated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE TABLE "{schema}".payment_refunds (
                id UUID DEFAULT uuid_generate_v4() PRIMARY KEY,
                razorpay_refund_id TEXT NOT NULL UNIQUE,
                razorpay_payment_id TEXT NOT NULL,
                razorpay_order_id TEXT,
                subject_id_hash TEXT NOT NULL,
                plan TEXT NOT NULL,
                amount_paid_paise INTEGER NOT NULL,
                amount_refunded_paise INTEGER NOT NULL,
                refund_amount_paise INTEGER NOT NULL,
                full_refund BOOLEAN NOT NULL,
                access_revoked BOOLEAN NOT NULL,
                refund_status TEXT NOT NULL,
                lifecycle_observed BOOLEAN NOT NULL,
                processed_at TIMESTAMPTZ,
                recorded_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            """
        )

        async def connect():
            connection = await asyncpg.connect(**connection_kwargs)
            await connection.execute(f'SET search_path TO "{schema}", public')
            return connection

        async def person_is_active(_connection, _person_id):
            return True

        monkeypatch.setattr(store, "connect", connect)
        monkeypatch.setattr(store, "person_write_allowed", person_is_active)
        payment = {
            "person_id": "person-concurrent",
            "plan": "starter",
            "order_id": "order-concurrent",
            "payment_id": "payment-concurrent",
            "amount_paise": store.PLANS["starter"]["amount_paise"],
            "currency": "INR",
        }
        results = await asyncio.gather(
            store.activate_plan(**payment),
            store.activate_plan(**payment),
        )
        assert sorted(results) == [False, True]
        assert await admin.fetchval(
            f'SELECT COUNT(*) FROM "{schema}".payment_activations'
        ) == 1

        await store.activate_plan(
            person_id="person-concurrent",
            plan="premium",
            order_id="order-newer",
            payment_id="payment-newer",
            amount_paise=store.PLANS["premium"]["amount_paise"],
            currency="INR",
        )
        expiry_before_replay = await admin.fetchval(
            f"""
            SELECT expires_at
            FROM "{schema}".subscriptions
            WHERE person_id='person-concurrent'
            """
        )
        assert await store.activate_plan(**payment) is False
        expiry_after_replay = await admin.fetchval(
            f"""
            SELECT expires_at
            FROM "{schema}".subscriptions
            WHERE person_id='person-concurrent'
            """
        )
        assert expiry_after_replay == expiry_before_replay
        assert await admin.fetchval(
            f'SELECT COUNT(*) FROM "{schema}".payment_activations'
        ) == 2
    finally:
        await admin.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await admin.close()


@pytest.mark.asyncio
async def test_account_deletion_delegates_to_canonical_cross_store_erasure(monkeypatch):
    events = []

    class Storage:
        def configured(self):
            return True

        def delete_prefixes(self, *, prefixes):
            events.append(("storage", prefixes))
            return 3

    async def record(**_kwargs):
        events.append("audit")

    async def list_documents(_person_id):
        return []

    async def begin_erasure(person_id):
        events.append(("barrier", person_id))

    async def enqueue_final_sweep(**kwargs):
        events.append(("sweep", kwargs["person_id"]))

    async def erase_redis(person_id):
        events.append(("redis", person_id))
        return 4

    async def erase_person(person_id):
        events.append(("erase", person_id))
        return {"status": "deleted", "persistence": {"neo4j": "complete"}}

    monkeypatch.setattr(auth, "AUTH_ENABLED", False)
    monkeypatch.setattr(auth, "AUTH_REQUIRED", False)
    monkeypatch.setattr("brain_api.audit_log.record", record)
    monkeypatch.setattr("brain_api.storage.registry.get_storage", lambda: Storage())
    monkeypatch.setattr("brain_api.storage.documents.list_documents", list_documents)
    monkeypatch.setattr("brain_api.career_dna_client.begin_erasure", begin_erasure)
    monkeypatch.setattr("brain_api.career_dna_client.erase_person", erase_person)
    monkeypatch.setattr("brain_api.entitlements.usage.erase_person_data", erase_redis)
    monkeypatch.setattr(
        "brain_api.storage.deletion.enqueue_final_sweep",
        enqueue_final_sweep,
    )

    response = await brain_main.delete_user(
        "person-1",
        _request({"X-Person-Id": "person-1"}),
    )

    # The identity is kept and marked deactivated; the Career DNA and
    # uploaded files are what get deleted.
    assert response["status"] == "deactivated"
    assert response["career_dna"]["status"] == "deleted"
    assert response["final_object_sweep_scheduled"] is True
    assert events == [
        "audit",
        ("barrier", "person-1"),
        ("redis", "person-1"),
        (
            "storage",
            [
                "audio/person-1/",
                "evidence/person-1/",
                "resume/person-1/",
            ],
        ),
        ("sweep", "person-1"),
        ("erase", "person-1"),
    ]


@pytest.mark.asyncio
async def test_redis_erasure_removes_only_the_requested_person(monkeypatch):
    from brain_api.cache.redis_cache import person_cache_keys

    profile_cache_key = person_cache_keys("person-1")[1]

    class FakeRedis:
        def __init__(self):
            self.data = {
                "usage:person-1:chat_daily:2026-07-25": "3",
                "usage:person-10:chat_daily:2026-07-25": "9",
                "voice_finalized:session-1": "person-1",
                "voice_finalized:session-2": "person-2",
                "voice_session:token-1": json.dumps({"person_id": "person-1"}),
                "voice_session:token-2": json.dumps({"person_id": "person-2"}),
                "voice_finalization:session-3": json.dumps(
                    {"person_id": "person-1"}
                ),
                "voice_finalization:session-4": json.dumps(
                    {"person_id": "person-2"}
                ),
                profile_cache_key: json.dumps({"old": "private narrative"}),
                "unrelated": "person-1",
            }

        async def scan_iter(self, *, match, count):
            del count
            for key in list(self.data):
                if fnmatch.fnmatch(key, match):
                    yield key

        async def get(self, key):
            return self.data.get(key)

        async def set(self, key, value):
            self.data[key] = value
            return True

        async def delete(self, *keys):
            for key in keys:
                self.data.pop(key, None)
            return len(keys)

        async def aclose(self):
            return None

    redis = FakeRedis()
    monkeypatch.setattr(usage, "_redis", lambda: redis)

    removed = await usage.erase_person_data("person-1")

    assert removed == 4
    assert profile_cache_key not in redis.data
    assert set(redis.data) == {
        usage._erasure_key("person-1"),
        "usage:person-10:chat_daily:2026-07-25",
        "voice_finalized:session-2",
        "voice_session:token-2",
        "voice_finalization:session-4",
        "unrelated",
    }


@pytest.mark.asyncio
async def test_redis_reactivation_clears_old_state_before_the_marker(monkeypatch):
    from brain_api.cache.redis_cache import person_cache_keys

    person_id = "returning-person"
    marker = usage._erasure_key(person_id)
    profile_key = person_cache_keys(person_id)[1]

    class FakeRedis:
        def __init__(self):
            self.data = {
                marker: "1",
                f"usage:{person_id}:chat_daily:2026-09-09": "2",
                profile_key: json.dumps({"old": "private narrative"}),
                "unrelated": "keep",
            }
            self.deleted: list[str] = []

        async def scan_iter(self, *, match, count):
            del count
            for key in list(self.data):
                if fnmatch.fnmatch(key, match):
                    yield key

        async def get(self, key):
            return self.data.get(key)

        async def set(self, key, value):
            self.data[key] = value
            return True

        async def delete(self, key):
            self.deleted.append(key)
            existed = key in self.data
            self.data.pop(key, None)
            return int(existed)

        async def aclose(self):
            return None

    redis = FakeRedis()
    monkeypatch.setattr(usage, "_redis", lambda: redis)

    removed = await usage.reactivate_person_data(person_id)

    assert removed == 1
    assert marker not in redis.data
    assert profile_key not in redis.data
    assert redis.data == {"unrelated": "keep"}
    assert redis.deleted[-1] == marker


@pytest.mark.asyncio
async def test_redis_reactivation_prepare_keeps_marker_when_cleanup_fails(monkeypatch):
    person_id = "returning-person"
    marker = usage._erasure_key(person_id)
    usage_key = f"usage:{person_id}:chat_daily:2026-09-09"

    class FakeRedis:
        def __init__(self):
            self.data = {usage_key: "2"}

        async def scan_iter(self, *, match, count):
            del count
            for key in list(self.data):
                if fnmatch.fnmatch(key, match):
                    yield key

        async def get(self, key):
            return self.data.get(key)

        async def set(self, key, value):
            self.data[key] = value
            return True

        async def delete(self, key):
            if key == usage_key:
                raise RuntimeError("cleanup unavailable")
            self.data.pop(key, None)
            return 1

        async def aclose(self):
            return None

    redis = FakeRedis()
    monkeypatch.setattr(usage, "_redis", lambda: redis)

    with pytest.raises(RuntimeError, match="cleanup unavailable"):
        await usage.prepare_person_reactivation(person_id)

    assert redis.data[marker] == "1"


@pytest.mark.asyncio
async def test_redis_reactivation_finalize_failure_stays_blocked_and_retries(
    monkeypatch,
):
    person_id = "returning-person"
    marker = usage._erasure_key(person_id)
    late_usage_key = f"usage:{person_id}:chat_daily:2026-09-09"

    class FakeRedis:
        def __init__(self):
            self.data = {marker: "1", late_usage_key: "2"}
            self.fail_marker_delete = True

        async def scan_iter(self, *, match, count):
            del count
            for key in list(self.data):
                if fnmatch.fnmatch(key, match):
                    yield key

        async def get(self, key):
            return self.data.get(key)

        async def set(self, key, value):
            self.data[key] = value
            return True

        async def delete(self, key):
            if key == marker and self.fail_marker_delete:
                self.fail_marker_delete = False
                raise RuntimeError("marker delete unavailable")
            existed = key in self.data
            self.data.pop(key, None)
            return int(existed)

        async def aclose(self):
            return None

    redis = FakeRedis()
    monkeypatch.setattr(usage, "_redis", lambda: redis)

    with pytest.raises(RuntimeError, match="marker delete unavailable"):
        await usage.finalize_person_reactivation(person_id)

    assert redis.data[marker] == "1"
    assert late_usage_key not in redis.data

    retry_usage_key = f"usage:{person_id}:chat_daily:2026-09-10"
    redis.data[retry_usage_key] = "1"
    await usage.finalize_person_reactivation(person_id)

    assert marker not in redis.data
    assert retry_usage_key not in redis.data


@pytest.mark.asyncio
async def test_career_erasure_barrier_requires_internal_secret_in_production(monkeypatch):
    calls = []

    async def establish(person_id):
        calls.append(person_id)

    monkeypatch.setenv("BRAIN_ENV", "production")
    monkeypatch.setenv("BRAIN_INTERNAL_SHARED_SECRET", "internal-secret")
    monkeypatch.setattr(
        career_main,
        "_establish_postgres_erasure_barrier",
        establish,
    )

    with pytest.raises(HTTPException) as error:
        await career_main.establish_erasure_barrier(
            "person-1",
            _request({"X-Brain-Internal-Secret": "wrong"}),
        )
    assert error.value.status_code == 401

    response = await career_main.establish_erasure_barrier(
        "person-1",
        _request({"X-Brain-Internal-Secret": "internal-secret"}),
    )
    assert response == {"status": "blocked", "person_id": "person-1"}
    assert calls == ["person-1"]


@pytest.mark.asyncio
async def test_document_writes_are_blocked_after_erasure_barrier(monkeypatch):
    if os.environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("Set RUN_POSTGRES_INTEGRATION=1 to run deletion barrier tests")

    import asyncpg

    connection_kwargs = {
        "host": os.environ.get("POSTGRES_HOST", "127.0.0.1"),
        "port": int(os.environ.get("POSTGRES_PORT", "5435")),
        "user": os.environ.get("POSTGRES_USER", "brain"),
        "password": os.environ.get("POSTGRES_PASSWORD", "brainsecret"),
        "database": os.environ.get("POSTGRES_DB", "brain"),
    }
    schema = f"document_barrier_{uuid.uuid4().hex}"
    admin = await asyncpg.connect(**connection_kwargs)
    try:
        await admin.execute(f'CREATE SCHEMA "{schema}"')
        await admin.execute(
            f"""
            CREATE TABLE "{schema}".privacy_erasure_tombstones (
                subject_id_hash TEXT PRIMARY KEY,
                erased_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE TABLE "{schema}".documents (
                id UUID DEFAULT uuid_generate_v4() PRIMARY KEY,
                person_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                filename TEXT,
                content_type TEXT,
                storage_key TEXT NOT NULL,
                size BIGINT,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            """
        )
        await admin.execute(
            f"""
            INSERT INTO "{schema}".privacy_erasure_tombstones (subject_id_hash)
            VALUES ($1)
            """,
            documents._erasure_hash("person-erased"),
        )

        async def connect():
            connection = await asyncpg.connect(**connection_kwargs)
            await connection.execute(f'SET search_path TO "{schema}", public')
            return connection

        monkeypatch.setattr(documents, "connect", connect)
        with pytest.raises(documents.DocumentWriteBlocked):
            await documents.create_document(
                person_id="person-erased",
                kind="resume",
                filename="late.pdf",
                content_type="application/pdf",
                storage_key="resume/person-erased/late.pdf",
            )
        assert await admin.fetchval(
            f'SELECT COUNT(*) FROM "{schema}".documents'
        ) == 0
    finally:
        await admin.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await admin.close()


@pytest.mark.asyncio
async def test_delayed_object_prefix_sweep_is_durable_and_idempotent(monkeypatch):
    if os.environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("Set RUN_POSTGRES_INTEGRATION=1 to run deletion sweep tests")

    import asyncpg

    connection_kwargs = {
        "host": os.environ.get("POSTGRES_HOST", "127.0.0.1"),
        "port": int(os.environ.get("POSTGRES_PORT", "5435")),
        "user": os.environ.get("POSTGRES_USER", "brain"),
        "password": os.environ.get("POSTGRES_PASSWORD", "brainsecret"),
        "database": os.environ.get("POSTGRES_DB", "brain"),
    }
    schema = f"deletion_sweep_{uuid.uuid4().hex}"
    admin = await asyncpg.connect(**connection_kwargs)
    swept = []

    class Storage:
        def configured(self):
            return True

        def delete_prefixes(self, *, prefixes):
            swept.append(prefixes)
            return 0

    try:
        await admin.execute(f'CREATE SCHEMA "{schema}"')
        migration = (
            ROOT
            / "infra"
            / "postgres"
            / "migrations"
            / "007_privacy_object_deletion.sql"
        ).read_text(encoding="utf-8")
        await admin.execute(f'SET search_path TO "{schema}", public')
        await admin.execute(migration)

        async def connect():
            connection = await asyncpg.connect(**connection_kwargs)
            await connection.execute(f'SET search_path TO "{schema}", public')
            return connection

        monkeypatch.setattr(storage_deletion, "connect", connect)
        monkeypatch.setattr(storage_deletion, "get_storage", lambda: Storage())

        prefixes = ["resume/person-1/", "evidence/person-1/"]
        await storage_deletion.enqueue_final_sweep(
            person_id="person-1",
            prefixes=prefixes,
            delay_seconds=0,
        )
        assert await storage_deletion.process_due_sweeps() == 1
        assert swept == [prefixes]
        assert await admin.fetchval(
            "SELECT COUNT(*) FROM privacy_object_deletion_jobs"
        ) == 0
        assert await storage_deletion.process_due_sweeps() == 0
    finally:
        await admin.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await admin.close()


def test_r2_prefix_sweep_repeats_until_every_object_is_removed(monkeypatch):
    class Client:
        def __init__(self):
            self.remaining = {
                "resume/person-1/": ["one", "two"],
                "audio/person-1/": ["three"],
            }
            self.deleted = []

        def list_objects_v2(self, *, Bucket, Prefix, MaxKeys):
            assert Bucket == "test-bucket"
            assert MaxKeys == 1000
            keys = self.remaining.get(Prefix, [])[:MaxKeys]
            return {"Contents": [{"Key": key} for key in keys]}

        def delete_objects(self, *, Bucket, Delete):
            assert Bucket == "test-bucket"
            keys = [item["Key"] for item in Delete["Objects"]]
            self.deleted.extend(keys)
            for prefix, remaining in self.remaining.items():
                self.remaining[prefix] = [key for key in remaining if key not in keys]
            return {}

    client = Client()
    storage = R2Storage()
    storage.bucket = "test-bucket"
    monkeypatch.setattr(storage, "_c", lambda: client)

    deleted = storage.delete_prefixes(
        prefixes=["resume/person-1/", "audio/person-1/"],
    )

    assert deleted == 3
    assert client.deleted == ["one", "two", "three"]


@pytest.mark.asyncio
async def test_file_delete_preserves_metadata_when_object_deletion_fails(monkeypatch):
    deleted_metadata = False

    class Storage:
        def configured(self):
            return True

        def delete(self, *, key):
            assert key == "resume/person-1/document.pdf"
            raise RuntimeError("storage unavailable")

    async def get_document(_document_id):
        return {
            "id": "document-1",
            "person_id": "person-1",
            "storage_key": "resume/person-1/document.pdf",
        }

    async def delete_document(_document_id):
        nonlocal deleted_metadata
        deleted_metadata = True

    monkeypatch.setattr(auth, "AUTH_ENABLED", False)
    monkeypatch.setattr(auth, "AUTH_REQUIRED", False)
    monkeypatch.setattr("brain_api.storage.registry.get_storage", lambda: Storage())
    monkeypatch.setattr("brain_api.storage.documents.get_document", get_document)
    monkeypatch.setattr("brain_api.storage.documents.delete_document", delete_document)

    with pytest.raises(HTTPException) as error:
        await brain_main.files_delete(
            "document-1",
            _request({"X-Person-Id": "person-1"}),
        )

    assert error.value.status_code == 503
    assert deleted_metadata is False


@pytest.mark.asyncio
async def test_file_delete_schedules_late_upload_sweep_before_metadata_removal(monkeypatch):
    events = []

    class Storage:
        def configured(self):
            return True

        def delete(self, *, key):
            events.append(("delete_object", key))

    async def get_document(_document_id):
        return {
            "id": "document-1",
            "person_id": "person-1",
            "storage_key": "resume/person-1/document.pdf",
        }

    async def enqueue_final_sweep(**kwargs):
        events.append(("schedule_sweep", kwargs))

    async def delete_document(document_id):
        events.append(("delete_metadata", document_id))

    monkeypatch.setattr(auth, "AUTH_ENABLED", False)
    monkeypatch.setattr(auth, "AUTH_REQUIRED", False)
    monkeypatch.setattr("brain_api.storage.registry.get_storage", lambda: Storage())
    monkeypatch.setattr("brain_api.storage.documents.get_document", get_document)
    monkeypatch.setattr("brain_api.storage.documents.delete_document", delete_document)
    monkeypatch.setattr(
        "brain_api.storage.deletion.enqueue_final_sweep",
        enqueue_final_sweep,
    )

    response = await brain_main.files_delete(
        "document-1",
        _request({"X-Person-Id": "person-1"}),
    )

    assert response == {"ok": True, "final_object_sweep_scheduled": True}
    assert events[0] == (
        "delete_object",
        "resume/person-1/document.pdf",
    )
    assert events[1][0] == "schedule_sweep"
    assert events[1][1]["operation_key"] == "document:document-1"
    assert events[1][1]["prefixes"] == ["resume/person-1/document.pdf"]
    assert events[2] == ("delete_metadata", "document-1")


@pytest.mark.asyncio
async def test_whatsapp_webhook_rejects_invalid_meta_signature(monkeypatch):
    monkeypatch.setenv("BRAIN_ENV", "production")
    monkeypatch.setenv("WHATSAPP_APP_SECRET", "meta-secret")

    with pytest.raises(HTTPException) as error:
        await brain_main.whatsapp_inbound(
            _body_request(b'{"entry": []}'),
            x_hub_signature_256="sha256=invalid",
        )
    assert error.value.status_code == 401


class _MigrationConnection:
    def __init__(self):
        self.calls = []
        self.applied = {}

    async def execute(self, sql, *args):
        normalized = " ".join(sql.split())
        self.calls.append(("execute", normalized, args))
        if "INSERT INTO schema_migrations" in normalized:
            self.applied[args[0]] = args[1]

    async def fetchrow(self, sql, *args):
        normalized = " ".join(sql.split())
        self.calls.append(("fetchrow", normalized, args))
        checksum = self.applied.get(args[0])
        return {"checksum": checksum} if checksum else None

    @asynccontextmanager
    async def transaction(self):
        self.calls.append(("transaction", "begin", ()))
        try:
            yield self
        finally:
            self.calls.append(("transaction", "end", ()))

    async def close(self):
        self.calls.append(("close", "CLOSE", ()))


@pytest.mark.asyncio
async def test_coach_schema_migrations_apply_in_filename_order(monkeypatch, tmp_path):
    (tmp_path / "002_second.sql").write_text("SELECT 2;", encoding="utf-8")
    (tmp_path / "001_first.sql").write_text("SELECT 1;", encoding="utf-8")
    connection = _MigrationConnection()

    async def connect():
        return connection

    monkeypatch.setenv("POSTGRES_MIGRATIONS_DIR", str(tmp_path))
    monkeypatch.setattr(db, "connect", connect)

    await db.ensure_schema()

    executed = [
        sql for kind, sql, _args in connection.calls if kind == "execute"
    ]
    assert executed.index("SELECT 1;") < executed.index("SELECT 2;")
    assert executed[0] == "SELECT pg_advisory_lock(hashtext($1))"
    assert executed[-1] == "SELECT pg_advisory_unlock(hashtext($1))"
    assert connection.applied == {
        "001_first.sql": hashlib.sha256(b"SELECT 1;").hexdigest(),
        "002_second.sql": hashlib.sha256(b"SELECT 2;").hexdigest(),
    }

    await db.ensure_schema()
    executed = [
        sql for kind, sql, _args in connection.calls if kind == "execute"
    ]
    assert executed.count("SELECT 1;") == 1
    assert executed.count("SELECT 2;") == 1

    (tmp_path / "001_first.sql").write_text("SELECT 99;", encoding="utf-8")
    with pytest.raises(RuntimeError, match="checksum mismatch"):
        await db.ensure_schema()


@pytest.mark.asyncio
async def test_voice_session_token_is_opaque_bound_and_revocable(monkeypatch):
    monkeypatch.setattr(session_store, "_redis", lambda: None)
    session_store._mem.clear()
    session_store._pending_mem.clear()

    token = await session_store.mint("person-1", session_id="session-1")
    record = await session_store.resolve_record(token)

    assert "person-1" not in token
    assert record is not None
    assert record.person_id == "person-1"
    assert record.session_id == "session-1"

    await session_store.revoke(token)
    assert await session_store.resolve_record(token) is None


@pytest.mark.asyncio
async def test_voice_finalization_handoff_is_durable_before_token_revocation(monkeypatch):
    monkeypatch.setattr(session_store, "_redis", lambda: None)
    session_store._mem.clear()
    session_store._pending_mem.clear()

    token = await session_store.mint("person-1", session_id="session-1")
    record = await session_store.resolve_record(token)
    assert record is not None

    pending = await session_store.handoff_finalization(
        token,
        record,
        minutes=1.25,
    )

    assert await session_store.resolve_record(token) is None
    assert pending.person_id == "person-1"
    assert pending.session_id == "session-1"
    assert pending.minutes == 1.25
    assert await session_store.pending_finalizations() == [pending]

    await session_store.complete_finalization("session-1")
    assert await session_store.pending_finalizations() == []


def test_legacy_voice_session_records_are_rejected():
    assert session_store._decode_record("legacy-person-id") is None
    assert session_store._decode_record(
        '{"person_id":"person-1","session_id":"","issued_at":0}'
    ) is None


@pytest.mark.asyncio
async def test_voice_usage_finalization_is_session_idempotent(monkeypatch):
    class Redis:
        def __init__(self):
            self.finalized = set()
            self.minutes = 0

        async def eval(
            self,
            _script,
            _numkeys,
            _erasure_key,
            finalization_key,
            _usage_key,
            _person_id,
            _finalization_ttl,
            minutes,
            _usage_ttl,
        ):
            if finalization_key in self.finalized:
                return 0
            self.finalized.add(finalization_key)
            self.minutes += int(minutes)
            return 1

        async def aclose(self):
            return None

    redis = Redis()
    monkeypatch.setattr(usage, "_redis", lambda: redis)

    assert await usage.consume_minutes_once("person-1", "session-1", 1.2) is True
    assert await usage.consume_minutes_once("person-1", "session-1", 1.2) is False
    assert redis.minutes == 2


@pytest.mark.asyncio
async def test_erasure_tombstone_blocks_new_voice_usage(monkeypatch):
    class Redis:
        async def eval(self, *_args):
            return -1

        async def aclose(self):
            return None

    monkeypatch.setattr(usage, "_redis", lambda: Redis())

    assert await usage.consume_minutes_once(
        "erased-person",
        "session-after-erasure",
        2.0,
    ) is False


@pytest.mark.asyncio
async def test_voice_session_store_rejects_erased_person(monkeypatch):
    class Redis:
        async def eval(self, *_args):
            return 0

        async def aclose(self):
            return None

    monkeypatch.setattr(session_store, "_redis", lambda: Redis())

    with pytest.raises(session_store.PersonErasedError):
        await session_store.mint("erased-person", session_id="session-1")


@pytest.mark.asyncio
async def test_voice_session_end_fails_closed_in_staging_without_secret(monkeypatch):
    monkeypatch.setattr(voice_main.config, "ENVIRONMENT", "staging")
    monkeypatch.setattr(voice_main.config, "VOICE_SESSION_SHARED_SECRET", "")

    with pytest.raises(HTTPException) as error:
        await voice_main.end_session(
            voice_main.EndSessionRequest(
                user_id="person-1",
                session_token="opaque-token",
            ),
            x_voice_session_secret="",
        )
    assert error.value.status_code == 503


@pytest.mark.asyncio
async def test_voice_end_requires_server_secret_and_matching_owner(monkeypatch):
    monkeypatch.setattr(
        voice_main.config,
        "VOICE_SESSION_SHARED_SECRET",
        "voice-secret",
    )

    with pytest.raises(HTTPException) as missing_secret:
        await voice_main.end_session(
            voice_main.EndSessionRequest(
                user_id="person-1",
                session_token="opaque-token",
            ),
            x_voice_session_secret="",
        )
    assert missing_secret.value.status_code == 401

    async def other_person(_token):
        return session_store.SessionRecord(
            person_id="person-2",
            session_id="session-2",
            issued_at=1.0,
        )

    monkeypatch.setattr(voice_main, "resolve_record", other_person)
    with pytest.raises(HTTPException) as wrong_owner:
        await voice_main.end_session(
            voice_main.EndSessionRequest(
                user_id="person-1",
                session_token="opaque-token",
            ),
            x_voice_session_secret="voice-secret",
        )
    assert wrong_owner.value.status_code == 403


@pytest.mark.asyncio
async def test_voice_end_queues_usage_when_brain_is_temporarily_unavailable(monkeypatch):
    record = session_store.SessionRecord(
        person_id="person-1",
        session_id="session-1",
        issued_at=1.0,
    )
    pending = session_store.PendingFinalization(
        person_id="person-1",
        session_id="session-1",
        minutes=2.0,
        queued_at=2.0,
    )
    events = []

    async def resolve(_token):
        return record

    async def handoff(token, resolved, *, minutes):
        events.append(("handoff", token, resolved.session_id, minutes))
        return pending

    async def deliver(_pending):
        events.append(("deliver", _pending.session_id))
        raise RuntimeError("brain unavailable")

    async def complete(_session_id):
        events.append(("complete", _session_id))

    monkeypatch.setattr(voice_main.config, "VOICE_SESSION_SHARED_SECRET", "voice-secret")
    monkeypatch.setattr(voice_main, "resolve_record", resolve)
    monkeypatch.setattr(voice_main, "handoff_finalization", handoff)
    monkeypatch.setattr(voice_main, "_deliver_usage", deliver)
    monkeypatch.setattr(voice_main, "complete_finalization", complete)

    response = await voice_main.end_session(
        voice_main.EndSessionRequest(
            user_id="person-1",
            session_token="opaque-token",
        ),
        x_voice_session_secret="voice-secret",
    )

    assert response["ended"] is True
    assert response["usage_recorded"] is False
    assert response["usage_pending"] is True
    assert [event[0] for event in events] == ["handoff", "deliver"]


@pytest.mark.asyncio
async def test_voice_finalization_worker_completes_idempotent_brain_delivery(monkeypatch):
    pending = session_store.PendingFinalization(
        person_id="person-1",
        session_id="session-1",
        minutes=2.0,
        queued_at=1.0,
    )
    completed = []

    async def list_pending(*, limit):
        assert limit == 10
        return [pending]

    async def deliver(_pending):
        assert _pending == pending
        return False

    async def complete(session_id):
        completed.append(session_id)

    monkeypatch.setattr(voice_main, "pending_finalizations", list_pending)
    monkeypatch.setattr(voice_main, "_deliver_usage", deliver)
    monkeypatch.setattr(voice_main, "complete_finalization", complete)

    assert await voice_main._retry_pending_usage_once(limit=10) == 1
    assert completed == ["session-1"]


@pytest.mark.asyncio
async def test_voice_browser_handoff_stays_behind_authenticated_brain_api(monkeypatch):
    forwarded = []

    async def forward(path, payload):
        forwarded.append((path, payload))
        return {"status_code": 200}

    monkeypatch.setattr(auth, "AUTH_ENABLED", False)
    monkeypatch.setattr(auth, "AUTH_REQUIRED", False)
    monkeypatch.setattr(brain_main, "_forward_voice_session", forward)

    await brain_main.voice_session_start(
        brain_main.VoiceSessionStartRequest(user_id="person-1"),
        _request({"X-Person-Id": "person-1"}),
    )
    await brain_main.voice_session_end(
        brain_main.VoiceSessionEndRequest(
            user_id="person-1",
            session_token="opaque-token",
        ),
        _request({"X-Person-Id": "person-1"}),
    )

    assert forwarded == [
        ("/voice/session/start", {"user_id": "person-1"}),
        (
            "/voice/session/end",
            {
                "user_id": "person-1",
                "session_token": "opaque-token",
            },
        ),
    ]


def test_ui_and_docker_contracts_match_the_release_ports_and_graph_api():
    index = (ROOT / "ui" / "index.html").read_text(encoding="utf-8")
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    dockerignore = (ROOT / ".dockerignore").read_text(encoding="utf-8")
    api_client = (ROOT / "ui" / "starity-api.js").read_text(encoding="utf-8")
    nginx = (ROOT / "ui" / "nginx.conf").read_text(encoding="utf-8")
    widget = (
        ROOT / "voice_agent_service" / "widget" / "voice-coach-widget.js"
    ).read_text(encoding="utf-8")
    additive_pages = {
        path.name: path.read_text(encoding="utf-8")
        for path in (
            # coach-test.html and signup.html were removed from ui/ along with the
            # other files absent from the upstream tree; the /brain/profile guard
            # below still applies to every page that remains.
            ROOT / "ui" / "coach.html",
            ROOT / "ui" / "profile.html",
            ROOT / "ui" / "roadmap.html",
            ROOT / "ui" / "settings.html",
        )
    }

    assert "${BAPI}/user/${encodeURIComponent(personId)}" in index
    assert all("/brain/profile" not in page for page in additive_pages.values())
    assert all(
        "starity_person_id" in additive_pages[name]
        for name in ("coach.html", "roadmap.html", "settings.html")
    )
    assert "result.Authorization = 'Bearer ' + token" in api_client
    assert "query.get('demo')" not in api_client
    assert "Blocked untrusted API endpoint" in api_client
    assert "trustedApiOrigins" in api_client
    assert "global.location.origin + deployedPath" in api_client
    assert "location /api/brain/" in nginx
    assert "location /api/career-dna/" in nginx
    assert "location /api/voice/" in nginx
    assert "connect-src 'self'" in nginx
    assert "YOUR_CLIENT_ID.apps.googleusercontent.com" not in index
    assert "accounts.google.com/gsi/client" in index
    assert "google.accounts.id.renderButton" in index
    assert all(
        'src="starity-api.js"' in additive_pages[name]
        for name in (
            "coach.html",
            "profile.html",
            "roadmap.html",
            "settings.html",
        )
    )
    # ui/signup.html was removed with the other files absent from the upstream
    # ui/. Its assertions covered a local-demo signup that no longer exists;
    # sign-in now lives on ui/product/signup.html and runs the real
    # /auth/config -> /auth/google flow against the server.
    assert "dynamicVariables: { session_token: session.session_token }" in widget
    assert "await this._finalizeSession()" in widget
    assert ".rstrip(\"/\")" not in (
        ROOT / "brain_api" / "auth.py"
    ).read_text(encoding="utf-8")
    assert "localhost:8001/health" in compose
    assert "localhost:8000/health" in compose
    assert '"http://127.0.0.1/"' in compose
    assert "R2_BUCKET: ${R2_BUCKET:-}" in compose
    assert "R2_BUCKET_NAME" not in compose
    assert "ui\n!ui/\n!ui/**" in dockerignore
    assert "ui/coach.html" not in dockerignore
    assert "ui/signup.html" not in dockerignore
    assert "!ui/landing/assets/vid/hero.mp4" in dockerignore


def test_mic_button_state_tracks_the_speech_engine_not_the_css_class():
    """Mic clicks were inconsistent because the button's `recording` class was
    the source of truth while the speech engine kept its own state.

    Three concrete desyncs were reported as "the voice clicks are not
    consistent": stop() and abort() return before the engine actually stops, so
    an immediate restart hit InvalidStateError and the click was swallowed;
    recognition also ends by itself on silence, leaving the button lit over a
    dead mic; and starting the mic while the coach was speaking recorded the
    synthesised voice back. The handler now records what the user asked for and
    reconciles towards it, so no click is ever dropped.
    """
    page = (ROOT / "ui" / "product" / "signup.html").read_text(encoding="utf-8")

    # Desired state, not the DOM, drives the decision.
    assert "var ivMicWant = false;" in page
    assert "if (ivMicWant || ivRecognition._listening) {" in page

    # Every reset goes through one helper, so the flag and the button cannot
    # drift apart the way three hand-copied reset blocks did.
    assert page.count("classList.remove('recording')") == 1
    for handler in ("onresult", "onerror", "onend"):
        assert f"ivRecognition.{handler} = function" in page
    assert page.count("_micIdle();") >= 3

    # A stop click clears _listening immediately; otherwise the very next click
    # lands while the engine is winding down and reads as a second stop.
    stop_branch = page[page.index("if (ivMicWant || ivRecognition._listening) {"):]
    stop_branch = stop_branch[: stop_branch.index("_micPaint(false);")]
    assert "ivRecognition._listening = false;" in stop_branch

    # The mic never records the coach.
    assert "if (ivSynth) ivSynth.cancel();" in page

    # Retries are bounded and failure is visible rather than a stuck-lit button.
    assert "ivMicRetries < 3" in page
    assert page.count("ivMicRetries < 3") == 2  # onend path and start() catch

    # The click must never be discarded outright -- that was the first attempt
    # at this fix and it reproduced the same symptom from the other direction.
    assert "ivMicBusy" not in page

    # stop() delivers its onend asynchronously, so after a stop-then-restart the
    # previous session's onend arrives while the new one is already listening.
    # Unguarded it cleared _listening on the live session and the retry loop
    # gave up with the mic on but the button dark -- a real browser caught this
    # after the Node harness passed it on timing luck.
    assert "var ivMicEndExpected = false;" in page
    assert "if (ivMicEndExpected) {" in page
    assert "setTimeout(function () { ivMicEndExpected = false; }, 1000);" in page

    # Tagging the handler cannot discriminate sessions: onend is a property
    # looked up at dispatch time, so a stale event calls the current handler.
    assert "ivMicGen" not in page


def test_signup_page_uses_the_session_identity_and_the_csrf_aware_client():
    """The deep-dive interview had no resume to work from, and the cause was
    not the prompt -- the resume never reached the graph at all.

    Driving the deployed page in a browser showed every
    /career-dna/ingest/resume/* call returning 403. Two independent defects fed
    it: the page invented its own person_id with crypto.randomUUID() instead of
    using the authenticated one, and every API call used raw fetch(), which
    sends no X-CSRF-Token, so the server answered "CSRF validation failed" for
    each unsafe method. window.StarityAPI attaches both the session and the
    token, and was already loaded on the page but bypassed.
    """
    page = (ROOT / "ui" / "product" / "signup.html").read_text(encoding="utf-8")

    # Identity comes from the server, at sign-in and for an existing session.
    assert "function _adoptPersonId(" in page
    assert "_adoptPersonId(authedId);" in page
    assert "const sessionCsrf = String(result.csrf_token || '').trim();" in page
    assert "window.StarityAPI.setCSRFToken(sessionCsrf);" in page
    assert "async function _resolveSessionPersonId()" in page
    assert "DOMContentLoaded', _resolveSessionPersonId" in page
    assert "window.StarityAPI.setCSRFToken(restoredCsrf);" in page

    # The local fallback must not overwrite an id we already adopted. Resume
    # validation may run before it, so inspect the function instead of relying
    # on those statements being adjacent.
    start_analysis = page[page.index("function startCareerAnalysis() {"):]
    start_analysis = start_analysis[:start_analysis.index("showPage('page-analysis');")]
    assert "if (!personId) {" in start_analysis

    # No API call may bypass the client: raw fetch carries no CSRF header.
    for base in ("DNA_API", "VOICE_API"):
        assert f"fetch({base} + " not in page
    assert "fetch(API + " not in page
    compact_page = "".join(page.split())
    for call in (
        "window.StarityAPI.careerDna('/career-dna/ingest/resume/reserve'",
        "window.StarityAPI.careerDna('/career-dna/ingest/resume/upload'",
        "window.StarityAPI.careerDna('/career-dna/discovery/start'",
        "window.StarityAPI.brain('/brain/profile'",
    ):
        assert "".join(call.split()) in compact_page
