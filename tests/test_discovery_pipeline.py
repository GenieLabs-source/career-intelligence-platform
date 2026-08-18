"""
Integration tests for Pipeline 2 — Discovery Chat
Tests cover: session start, multi-turn conversation, early-complete guard, extraction, Neo4j writes.

Run with:
    RUN_PAID_AI_TESTS=1 pytest tests/test_discovery_pipeline.py -v
    (requires the configured AI provider and Neo4j at bolt://localhost:7687)
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import os
import uuid
import pytest

# Allow running without an installed package
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from career_dna_service.ingestion.discovery_pipeline import (
    start_discovery,
    send_message,
    complete_discovery,
    get_session_status,
    MIN_TURNS,
    MAX_TURNS,
    _sessions,
    _write_discovery_to_graph,
)
from ai_gateway import AIResponse, gateway
import career_dna_service.ingestion.discovery_pipeline as discovery_pipeline

_load_canonical_summary = discovery_pipeline._load_canonical_summary


# ── Helpers ───────────────────────────────────────────────────────────────────

PERSON_ID = "test-discovery-person-001"


def _require_paid_provider():
    if os.environ.get("RUN_PAID_AI_TESTS") != "1":
        pytest.skip("Set RUN_PAID_AI_TESTS=1 to allow paid provider calls")
    if not gateway.is_configured():
        pytest.skip("The selected AI provider is not configured")


@pytest.fixture(autouse=True)
def _isolate_discovery_erasure_guard(monkeypatch):
    @asynccontextmanager
    async def allow_active_test_person(_person_id):
        yield

    monkeypatch.setattr(
        discovery_pipeline.semantic_memory,
        "person_ingestion_guard",
        allow_active_test_person,
    )
    if os.environ.get("RUN_PAID_AI_TESTS") != "1":
        async def no_canonical_summary(_person_id):
            return ""

        async def no_persistence(*_args, **_kwargs):
            return None

        monkeypatch.setattr(
            discovery_pipeline,
            "_load_canonical_summary",
            no_canonical_summary,
        )
        monkeypatch.setattr(
            discovery_pipeline,
            "_persist_onboarding_evidence",
            no_persistence,
        )
        monkeypatch.setattr(
            discovery_pipeline,
            "_persist_discovery_answer",
            no_persistence,
        )


# ── Unit tests (no API calls) ──────────────────────────────────────────────────

class TestSessionManagement:
    @pytest.mark.asyncio
    async def test_unknown_session_raises(self):
        with pytest.raises(ValueError, match="not found"):
            await send_message("nonexistent-session-id", "hello")

    @pytest.mark.asyncio
    async def test_status_unknown_session_raises(self):
        with pytest.raises(ValueError, match="not found"):
            await get_session_status("nonexistent-id")

    @pytest.mark.asyncio
    async def test_complete_too_early_raises(self):
        """Inject a fake session with too few turns and verify guard fires."""
        fake_id = "fake-early-complete"
        _sessions[fake_id] = {
            "person_id": PERSON_ID,
            "system": "sys",
            "messages": [],
            "turn_count": 2,
            "extraction_ready": False,
            "status": "active",
        }
        try:
            with pytest.raises(ValueError, match="Too few turns"):
                await complete_discovery(fake_id)
        finally:
            _sessions.pop(fake_id, None)


@pytest.mark.asyncio
async def test_canonical_summary_distinguishes_absent_profile_from_dependency_failure(
    monkeypatch,
):
    from career_dna_service.graph.queries import profile

    async def absent(_person_id):
        raise profile.PersonNotFoundError("missing")

    monkeypatch.setattr(profile, "get_career_narrative", absent)
    assert await _load_canonical_summary("missing-person") == ""

    async def unavailable(_person_id):
        raise RuntimeError("neo4j unavailable")

    monkeypatch.setattr(profile, "get_career_narrative", unavailable)
    with pytest.raises(RuntimeError, match="neo4j unavailable"):
        await _load_canonical_summary("dependency-failure-person")


@pytest.mark.asyncio
async def test_send_message_provider_failure_does_not_duplicate_answer(monkeypatch):
    session_id = "send-message-retry"
    original_messages = [{"role": "assistant", "content": "First question"}]
    _sessions[session_id] = {
        "person_id": PERSON_ID,
        "system": "system",
        "messages": list(original_messages),
        "turn_count": 1,
        "extraction_ready": False,
        "status": "active",
        "ai_usage": [],
    }

    class FlakyGateway:
        calls = 0

        async def generate(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("provider unavailable")
            return AIResponse(
                text="Thanks. What would you like next?",
                provider="test-provider",
                model="discovery-model",
            )

    fake_gateway = FlakyGateway()
    monkeypatch.setattr(discovery_pipeline, "gateway", fake_gateway)

    try:
        with pytest.raises(RuntimeError, match="provider unavailable"):
            await discovery_pipeline.send_message(session_id, "My answer")

        assert _sessions[session_id]["messages"] == original_messages
        assert _sessions[session_id]["turn_count"] == 1

        result = await discovery_pipeline.send_message(session_id, "My answer")

        user_answers = [
            message
            for message in _sessions[session_id]["messages"]
            if message == {"role": "user", "content": "My answer"}
        ]
        assert len(user_answers) == 1
        assert result["turn"] == 2
    finally:
        _sessions.pop(session_id, None)


@pytest.mark.asyncio
async def test_concurrent_identical_messages_share_one_provider_call(monkeypatch):
    session_id = "send-message-concurrent-retry"
    _sessions[session_id] = {
        "person_id": PERSON_ID,
        "system": "system",
        "messages": [{"role": "assistant", "content": "First question"}],
        "turn_count": 1,
        "extraction_ready": False,
        "status": "active",
        "ai_usage": [],
    }
    started = asyncio.Event()
    release = asyncio.Event()

    class SlowGateway:
        calls = 0

        async def generate(self, **kwargs):
            self.calls += 1
            started.set()
            await release.wait()
            return AIResponse(
                text="Thanks. What matters most about that?",
                provider="test-provider",
                model="discovery-model",
            )

    gateway_double = SlowGateway()
    monkeypatch.setattr(discovery_pipeline, "gateway", gateway_double)

    try:
        first = asyncio.create_task(
            discovery_pipeline.send_message(session_id, "My concurrent answer")
        )
        await started.wait()
        second = asyncio.create_task(
            discovery_pipeline.send_message(session_id, "My concurrent answer")
        )
        await asyncio.sleep(0)
        release.set()
        first_result, second_result = await asyncio.gather(first, second)

        assert first_result == second_result
        assert gateway_double.calls == 1
        assert _sessions[session_id]["turn_count"] == 2
        assert _sessions[session_id]["messages"].count(
            {"role": "user", "content": "My concurrent answer"}
        ) == 1
    finally:
        _sessions.pop(session_id, None)


@pytest.mark.asyncio
async def test_concurrent_distinct_messages_are_serialized_without_overwrite(monkeypatch):
    session_id = "send-message-concurrent-distinct"
    _sessions[session_id] = {
        "person_id": PERSON_ID,
        "system": "system",
        "messages": [{"role": "assistant", "content": "First question"}],
        "turn_count": 1,
        "extraction_ready": False,
        "status": "active",
        "ai_usage": [],
    }

    class RecordingGateway:
        calls: list[list[dict]] = []

        async def generate(self, **kwargs):
            self.calls.append(list(kwargs["messages"]))
            await asyncio.sleep(0)
            answer = kwargs["messages"][-1]["content"]
            return AIResponse(
                text=f"Follow-up for {answer}",
                provider="test-provider",
                model="discovery-model",
            )

    gateway_double = RecordingGateway()
    monkeypatch.setattr(discovery_pipeline, "gateway", gateway_double)

    try:
        await asyncio.gather(
            discovery_pipeline.send_message(session_id, "Answer A"),
            discovery_pipeline.send_message(session_id, "Answer B"),
        )

        assert len(gateway_double.calls) == 2
        assert gateway_double.calls[1][-3:] == [
            {"role": "user", "content": "Answer A"},
            {"role": "assistant", "content": "Follow-up for Answer A"},
            {"role": "user", "content": "Answer B"},
        ]
        assert _sessions[session_id]["turn_count"] == 3
        assert [
            message["content"]
            for message in _sessions[session_id]["messages"]
            if message["role"] == "user"
        ] == ["Answer A", "Answer B"]
    finally:
        _sessions.pop(session_id, None)

@pytest.mark.asyncio
async def test_completed_session_rejects_new_messages():
    """A session already marked completed should reject further messages."""
    fake_id = "fake-completed"
    _sessions[fake_id] = {
        "person_id": PERSON_ID,
        "system": "sys",
        "messages": [],
        "turn_count": 8,
        "extraction_ready": True,
        "status": "completed",
    }
    try:
        with pytest.raises(ValueError, match="completed"):
            await send_message(fake_id, "one more question")
    finally:
        _sessions.pop(fake_id, None)


@pytest.mark.asyncio
async def test_discovery_graph_preserves_companies_and_does_not_invent_defaults(monkeypatch):
    writes: list[tuple[str, dict]] = []
    batches = []

    async def fake_run_write_batch(statements):
        batches.append(statements)
        writes.extend((query, params or {}) for query, params in statements)

    monkeypatch.setattr(discovery_pipeline, "run_write_batch", fake_run_write_batch)

    await _write_discovery_to_graph(
        "discovery-lossless-person",
        {
            "goals": {
                "target_role": "Staff Engineer",
                "target_companies": ["Climate Works", "Earth Systems"],
            },
            "motivators": {"primary": ["mission impact"]},
            "constraints": {"location_locked": False},
            "defining_story": "I learned to lead through a difficult migration.",
        },
        "session-lossless",
    )

    by_label = {label: params["properties"] for query, params in writes for label in (
        "Goal", "Motivator", "WorkStyle", "Constraint"
    ) if f":{label}" in query}

    assert by_label["Goal"]["target_companies"] == ["Climate Works", "Earth Systems"]
    assert by_label["Goal"]["target_role"] == "Staff Engineer"
    assert by_label["Goal"]["source"] == "discovery_chat"
    assert "confidence" not in by_label["Goal"]
    assert "target_industries" not in by_label["Goal"]
    assert "target_locations" not in by_label["Goal"]

    assert by_label["Motivator"]["primary_drivers"] == ["mission impact"]
    assert "mission_driven" not in by_label["Motivator"]
    assert "growth_vs_stability" not in by_label["Motivator"]

    assert by_label["Constraint"]["location_locked"] is False
    assert "open_to_relocation" not in by_label["Constraint"]
    assert "locations" not in by_label["Constraint"]
    assert "WorkStyle" not in by_label
    assert len(batches) == 1
    assert all(" += $properties" in query for query, _ in batches[0])

    await _write_discovery_to_graph(
        "discovery-lossless-person",
        {
            "goals": {"target_role": "Principal Engineer"},
            "confidence": 0.91,
        },
        "session-replacement",
    )

    replacement_query, replacement_params = batches[1][0]
    assert "SET g += $properties" in replacement_query
    assert replacement_params["properties"] == {
        "person_id": "discovery-lossless-person",
        "target_role": "Principal Engineer",
        "source": "discovery_chat",
        "session_id": "session-replacement",
        "schema_version": 2,
        "confidence": 0.91,
    }


@pytest.mark.asyncio
async def test_complete_discovery_retry_reuses_completed_result(monkeypatch):
    session_id = "complete-idempotent"
    _sessions[session_id] = {
        "person_id": PERSON_ID,
        "system": "system",
        "messages": [{"role": "user", "content": "answer"}],
        "turn_count": MIN_TURNS,
        "extraction_ready": True,
        "status": "active",
        "ai_usage": [],
    }

    class CountingGateway:
        calls = 0

        async def generate(self, **kwargs):
            self.calls += 1
            return AIResponse(
                text=json.dumps({
                    "goals": {"target_role": "Staff Engineer"},
                    "confidence": 0.9,
                }),
                provider="test-provider",
                model="extract-model",
            )

    gateway_double = CountingGateway()
    graph_batches = []

    async def fake_batch(statements):
        graph_batches.append(statements)

    monkeypatch.setattr(discovery_pipeline, "gateway", gateway_double)
    monkeypatch.setattr(discovery_pipeline, "run_write_batch", fake_batch)

    try:
        first = await discovery_pipeline.complete_discovery(session_id)
        second = await discovery_pipeline.complete_discovery(session_id)

        assert first == second
        assert gateway_double.calls == 1
        assert len(graph_batches) == 1
        assert _sessions[session_id]["status"] == "completed"
    finally:
        _sessions.pop(session_id, None)


@pytest.mark.asyncio
async def test_concurrent_completion_retries_share_extraction_and_graph_write(monkeypatch):
    session_id = "complete-concurrent-idempotent"
    _sessions[session_id] = {
        "person_id": PERSON_ID,
        "system": "system",
        "messages": [{"role": "user", "content": "answer"}],
        "turn_count": MIN_TURNS,
        "extraction_ready": True,
        "status": "active",
        "ai_usage": [],
    }
    started = asyncio.Event()
    release = asyncio.Event()

    class SlowGateway:
        calls = 0

        async def generate(self, **kwargs):
            self.calls += 1
            started.set()
            await release.wait()
            return AIResponse(
                text=json.dumps({
                    "goals": {"target_role": "Staff Engineer"},
                    "hidden_strengths": ["Systems thinking"],
                    "confidence": 0.9,
                }),
                provider="test-provider",
                model="extract-model",
            )

    gateway_double = SlowGateway()
    graph_batches = []

    async def fake_batch(statements):
        graph_batches.append(statements)

    monkeypatch.setattr(discovery_pipeline, "gateway", gateway_double)
    monkeypatch.setattr(discovery_pipeline, "run_write_batch", fake_batch)

    try:
        first = asyncio.create_task(
            discovery_pipeline.complete_discovery(session_id)
        )
        await started.wait()
        second = asyncio.create_task(
            discovery_pipeline.complete_discovery(session_id)
        )
        await asyncio.sleep(0)
        release.set()
        first_result, second_result = await asyncio.gather(first, second)

        assert first_result == second_result
        assert first_result["status"] == "completed"
        assert gateway_double.calls == 1
        assert len(graph_batches) == 1
        hidden_strengths = [
            params["description"]
            for query, params in graph_batches[0]
            if "HiddenStrength" in query
        ]
        assert hidden_strengths == ["Systems thinking"]
    finally:
        _sessions.pop(session_id, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (
            {
                "goals": {"target_role": "Staff Engineer"},
                "hidden_strengths": "Systems thinking",
                "confidence": 0.8,
            },
            "hidden_strengths must be a list of strings",
        ),
        (
            {"goals": {"target_role": "Staff Engineer"}, "confidence": 1.2},
            "confidence must be a finite number",
        ),
        (
            {
                "goals": {"target_role": "Staff Engineer"},
                "work_style": {"pace": "warp_speed"},
                "confidence": 0.8,
            },
            "work_style.pace must be one of",
        ),
        (
            {
                "goals": {"target_role": "Staff Engineer", "invented": "x"},
                "confidence": 0.8,
            },
            "goals has unexpected fields",
        ),
        (
            {
                "constraints": {"open_to_relocation": "yes"},
                "confidence": 0.8,
            },
            "constraints.open_to_relocation must be a boolean",
        ),
        (
            {"goals": {"target_role": "  "}, "confidence": 0.8},
            "must contain at least one career intelligence field",
        ),
    ],
)
async def test_discovery_extraction_rejects_malformed_shapes_and_ranges(
    monkeypatch, payload, message
):
    session_id = f"invalid-extraction-{uuid.uuid4()}"
    _sessions[session_id] = {
        "person_id": PERSON_ID,
        "system": "system",
        "messages": [{"role": "user", "content": "answer"}],
        "turn_count": MIN_TURNS,
        "extraction_ready": True,
        "status": "active",
        "ai_usage": [],
    }

    class InvalidGateway:
        calls = 0

        async def generate(self, **kwargs):
            self.calls += 1
            return AIResponse(
                text=json.dumps(payload),
                provider="test-provider",
                model="extract-model",
            )

    gateway_double = InvalidGateway()

    async def unexpected_graph_write(statements):
        raise AssertionError("invalid extraction must not reach Neo4j")

    monkeypatch.setattr(discovery_pipeline, "gateway", gateway_double)
    monkeypatch.setattr(
        discovery_pipeline, "run_write_batch", unexpected_graph_write
    )

    try:
        first = await discovery_pipeline.complete_discovery(session_id)
        second = await discovery_pipeline.complete_discovery(session_id)

        assert first == second
        assert first["status"] == "error"
        assert first["reason"] == "extraction_validation_failed"
        assert message in first["detail"]
        assert gateway_double.calls == 1
        assert _sessions[session_id]["status"] == "active"
    finally:
        _sessions.pop(session_id, None)


@pytest.mark.asyncio
async def test_complete_discovery_graph_failure_retries_without_provider_charge(monkeypatch):
    session_id = "complete-graph-retry"
    _sessions[session_id] = {
        "person_id": PERSON_ID,
        "system": "system",
        "messages": [{"role": "user", "content": "answer"}],
        "turn_count": MIN_TURNS,
        "extraction_ready": True,
        "status": "active",
        "ai_usage": [],
    }

    class CountingGateway:
        calls = 0

        async def generate(self, **kwargs):
            self.calls += 1
            return AIResponse(
                text=json.dumps({
                    "goals": {"target_role": "Staff Engineer"},
                    "confidence": 0.9,
                }),
                provider="test-provider",
                model="extract-model",
            )

    gateway_double = CountingGateway()
    batch_calls = 0

    async def flaky_batch(statements):
        nonlocal batch_calls
        batch_calls += 1
        if batch_calls == 1:
            raise RuntimeError("graph transaction rolled back")

    monkeypatch.setattr(discovery_pipeline, "gateway", gateway_double)
    monkeypatch.setattr(discovery_pipeline, "run_write_batch", flaky_batch)

    try:
        with pytest.raises(RuntimeError, match="rolled back"):
            await discovery_pipeline.complete_discovery(session_id)

        assert _sessions[session_id]["status"] == "active"
        assert _sessions[session_id]["completion_extraction"]["confidence"] == 0.9

        result = await discovery_pipeline.complete_discovery(session_id)

        assert result["status"] == "completed"
        assert gateway_double.calls == 1
        assert batch_calls == 2
        assert result["ai_usage"]["extraction"]["model"] == "extract-model"
    finally:
        _sessions.pop(session_id, None)


@pytest.mark.asyncio
async def test_discovery_returns_and_aggregates_provider_usage(monkeypatch):
    class FakeGateway:
        async def generate(self, **kwargs):
            if kwargs["task"] == "extraction":
                return AIResponse(
                    text=json.dumps({
                        "goals": {"target_companies": ["Climate Works"]},
                        "confidence": 0.82,
                    }),
                    provider="test-provider",
                    model="extract-model",
                    input_tokens=20,
                    output_tokens=10,
                    metadata={"estimated_cost_usd": 0.002, "usage_source": "provider"},
                )
            return AIResponse(
                text="Tell me more about the work that energises you.",
                provider="test-provider",
                model="discovery-model",
                input_tokens=10,
                output_tokens=5,
                metadata={"estimated_cost_usd": 0.001, "usage_source": "provider"},
            )

    async def fake_run_write_batch(statements):
        return None

    monkeypatch.setattr(discovery_pipeline, "gateway", FakeGateway())
    monkeypatch.setattr(discovery_pipeline, "run_write_batch", fake_run_write_batch)

    started = await discovery_pipeline.start_discovery("usage-person")
    session_id = started["session_id"]
    try:
        assert started["tokens_used"] == 15
        assert started["estimated_cost_usd"] == 0.001
        assert started["ai_usage"]["current"]["model"] == "discovery-model"

        for turn in range(4):
            message = await discovery_pipeline.send_message(session_id, f"Answer {turn}")
        assert message["ai_usage"]["cumulative"]["calls"] == 5
        assert message["ai_usage"]["cumulative"]["total_tokens"] == 75

        completed = await discovery_pipeline.complete_discovery(session_id)
        assert completed["status"] == "completed"
        assert completed["tokens_used"] == 105
        assert completed["estimated_cost_usd"] == 0.007
        assert completed["ai_usage"]["discovery"]["calls"] == 5
        assert completed["ai_usage"]["extraction"]["model"] == "extract-model"
        assert completed["ai_usage"]["total"]["calls"] == 6
    finally:
        _sessions.pop(session_id, None)


@pytest.mark.asyncio
async def test_onboarding_answers_ground_ai_and_ignore_untrusted_caller_summary(
    monkeypatch,
):
    calls = []
    persisted = []
    onboarding = {
        "career_stage": "Growth Phase",
        "motivators": ["Impact", "Learning"],
        "risk_tolerance": 7,
        "salary_target": 45,
        "locations": "Pune, Remote",
        "custom_answer": {"preferred_problem": "zero-to-one"},
    }

    class FakeGateway:
        async def generate(self, **kwargs):
            calls.append(kwargs)
            if kwargs["task"] == "extraction":
                return AIResponse(
                    text=json.dumps({
                        "goals": {"target_role": "Product Lead"},
                        "confidence": 0.86,
                    }),
                    provider="test-provider",
                    model="extract-model",
                )
            return AIResponse(
                text="What outcome would make this move worthwhile?",
                provider="test-provider",
                model="discovery-model",
            )

    async def canonical_summary(_person_id):
        return "Canonical resume narrative"

    async def persist_onboarding(person_id, answers):
        persisted.append((person_id, answers))

    async def fake_run_write_batch(_statements):
        return None

    monkeypatch.setattr(discovery_pipeline, "gateway", FakeGateway())
    monkeypatch.setattr(
        discovery_pipeline,
        "_load_canonical_summary",
        canonical_summary,
    )
    monkeypatch.setattr(
        discovery_pipeline,
        "_persist_onboarding_evidence",
        persist_onboarding,
    )
    monkeypatch.setattr(
        discovery_pipeline,
        "run_write_batch",
        fake_run_write_batch,
    )

    started = await discovery_pipeline.start_discovery(
        "onboarding-lossless-person",
        career_dna_summary="UNTRUSTED CALLER SUMMARY",
        onboarding_answers=onboarding,
    )
    session_id = started["session_id"]
    try:
        _sessions[session_id]["turn_count"] = MIN_TURNS
        completed = await discovery_pipeline.complete_discovery(session_id)

        assert completed["status"] == "completed"
        extraction_call = next(
            call for call in calls if call["task"] == "extraction"
        )
        assert "Canonical resume narrative" in extraction_call["user"]
        assert "UNTRUSTED CALLER SUMMARY" not in extraction_call["user"]
        assert json.dumps(
            onboarding,
            ensure_ascii=True,
            sort_keys=True,
        ) in extraction_call["user"]

        assert persisted == [("onboarding-lossless-person", onboarding)]
    finally:
        _sessions.pop(session_id, None)


@pytest.mark.asyncio
async def test_discovery_parse_failure_returns_billed_usage(monkeypatch):
    session_id = "malformed-discovery"
    _sessions[session_id] = {
        "person_id": "malformed-person",
        "system": "system",
        "messages": [{"role": "user", "content": "answer"}],
        "turn_count": MIN_TURNS,
        "extraction_ready": True,
        "status": "active",
        "ai_usage": [],
    }

    class MalformedGateway:
        async def generate(self, **kwargs):
            return AIResponse(
                text='{"goals": {"target_role": "truncated"}',
                provider="test-provider",
                model="extract-model",
                input_tokens=40,
                output_tokens=9,
                metadata={"estimated_cost_usd": 0.0031, "usage_source": "provider"},
            )

    monkeypatch.setattr(discovery_pipeline, "gateway", MalformedGateway())

    try:
        result = await discovery_pipeline.complete_discovery(session_id)
    finally:
        _sessions.pop(session_id, None)

    assert result["status"] == "error"
    assert result["reason"] == "extraction_parse_failed"
    assert result["tokens_used"] == 49
    assert result["estimated_cost_usd"] == 0.0031
    assert result["ai_usage"]["extraction"]["provider"] == "test-provider"


@pytest.mark.asyncio
async def test_discovery_live_neo4j_round_trip_preserves_provenance(monkeypatch):
    if os.environ.get("RUN_NEO4J_INTEGRATION_TESTS") != "1":
        pytest.skip("Set RUN_NEO4J_INTEGRATION_TESTS=1 to run live Neo4j discovery")

    from career_dna_service.graph.neo4j_client import close_driver, run_write
    from career_dna_service.graph.queries.profile import get_full_profile

    person_id = f"discovery-integration-{uuid.uuid4().hex}"
    payload = {
        "goals": {
            "target_role": "Staff Platform Engineer",
            "target_companies": ["Climate Works"],
        },
        "motivators": {
            "primary": ["mission impact"],
            "drains": ["bureaucracy"],
        },
        "work_style": {"collaboration": "small_team"},
        "risk_tolerance": "high",
        "constraints": {"location_locked": False},
        "confidence": 0.87,
    }

    try:
        await _write_discovery_to_graph(person_id, payload, "integration-session")
        await _write_discovery_to_graph(person_id, payload, "integration-session")
        profile = await get_full_profile(person_id)

        assert len(profile["goals"]) == 1
        assert profile["goals"][0]["target_companies"] == ["Climate Works"]
        assert profile["goals"][0]["source"] == "discovery_chat"
        assert profile["goals"][0]["confidence"] == 0.87
        assert len(profile["motivators"]) == 1
        assert profile["motivators"][0]["primary_drivers"] == ["mission impact"]
        assert profile["motivators"][0]["mission_driven"] is None
        assert profile["motivators"][0]["growth_vs_stability"] is None
        assert len(profile["work_style"]) == 1
        assert profile["work_style"][0]["collaboration"] == "small_team"
        assert profile["work_style"][0]["risk_tolerance"] == "high"
        assert len(profile["constraints"]) == 1
        assert profile["constraints"][0]["location_locked"] is False
        assert profile["constraints"][0]["open_to_relocation"] is None

        replacement = {
            "goals": {"target_role": "Principal Platform Engineer"},
            "motivators": {"primary": ["technical autonomy"]},
            "confidence": 0.93,
        }
        real_run_write_batch = discovery_pipeline.run_write_batch

        async def failing_batch(statements):
            return await real_run_write_batch([
                *statements,
                ("MATCH (", {}),
            ])

        monkeypatch.setattr(discovery_pipeline, "run_write_batch", failing_batch)
        with pytest.raises(Exception):
            await _write_discovery_to_graph(
                person_id,
                replacement,
                "failed-replacement-session",
            )

        rolled_back = await get_full_profile(person_id)
        assert rolled_back["goals"][0]["target_companies"] == ["Climate Works"]
        assert rolled_back["goals"][0]["session_id"] == "integration-session"
        assert rolled_back["motivators"][0]["primary_drivers"] == ["mission impact"]

        monkeypatch.setattr(
            discovery_pipeline,
            "run_write_batch",
            real_run_write_batch,
        )
        await _write_discovery_to_graph(
            person_id,
            replacement,
            "replacement-session",
        )
        merged = await get_full_profile(person_id)

        assert len(merged["goals"]) == 1
        assert merged["goals"][0]["target_role"] == "Principal Platform Engineer"
        assert merged["goals"][0]["target_companies"] == ["Climate Works"]
        assert merged["goals"][0]["source"] == "discovery_chat"
        assert merged["goals"][0]["session_id"] == "replacement-session"
        assert merged["goals"][0]["confidence"] == 0.93
        assert len(merged["motivators"]) == 1
        assert merged["motivators"][0]["primary_drivers"] == [
            "technical autonomy"
        ]
        assert merged["motivators"][0]["drains"] == ["bureaucracy"]
        assert merged["motivators"][0]["session_id"] == "replacement-session"
    finally:
        try:
            await run_write(
                """
                MATCH (p:Person {id: $person_id})
                OPTIONAL MATCH (p)-[:HAS_GOAL|HAS_MOTIVATOR|HAS_WORK_STYLE|HAS_CONSTRAINT]->(node)
                WITH p, collect(DISTINCT node) AS owned
                FOREACH (item IN owned | DETACH DELETE item)
                DETACH DELETE p
                """,
                {"person_id": person_id},
            )
        finally:
            await close_driver()

# ── Integration tests (requires API key + Neo4j) ─────────────────────────────

class TestDiscoveryE2E:
    """Live paid tests, enabled only with an explicit opt-in."""

    @pytest.mark.asyncio
    async def test_start_returns_first_question(self):
        _require_paid_provider()
        result = await start_discovery(PERSON_ID)
        assert result["session_id"]
        assert result["person_id"] == PERSON_ID
        assert len(result["message"]) > 20
        assert result["turn"] == 1
        assert result["status"] == "active"

    @pytest.mark.asyncio
    async def test_multi_turn_conversation(self):
        _require_paid_provider()

        # Start
        start = await start_discovery(PERSON_ID, career_dna_summary="Senior engineer at a startup.")
        sid = start["session_id"]

        # Simulate answers
        answers = [
            "I'm a backend engineer with 6 years of experience, mostly building APIs.",
            "I want to move into a Staff Engineer role at a Series B or C startup in fintech.",
            "I love deep technical problem solving and mentoring junior engineers.",
            "I prefer stability but am open to risk if the upside is clear.",
            "I work best in small cross-functional teams with high autonomy.",
        ]

        last_response = None
        for answer in answers:
            last_response = await send_message(sid, answer)
            assert last_response["turn"] <= MAX_TURNS
            # can_complete should be true once we've hit MIN_TURNS
            if last_response["turn"] >= MIN_TURNS:
                assert last_response["can_complete"] is True

        assert last_response is not None
        # After 5 turns, can_complete must be True
        assert last_response["can_complete"] is True

        # Status check
        status = await get_session_status(sid)
        assert status["turn_count"] == len(answers) + 1  # +1 for the initial turn
        assert status["can_complete"] is True

    @pytest.mark.asyncio
    async def test_complete_extracts_and_writes(self):
        _require_paid_provider()

        start = await start_discovery(PERSON_ID)
        sid = start["session_id"]

        answers = [
            "Senior product manager at a healthtech company for 4 years.",
            "I want to become a Head of Product at a health-tech or climate startup.",
            "Building 0-to-1 products and working with data-driven teams energises me.",
            "Medium risk — I'd take a pay cut for the right growth trajectory.",
            "Remote or hybrid in Bangalore. Family constraints mean I can't relocate.",
            "People often say I'm the person who sees the forest AND the trees.",
        ]

        for answer in answers:
            await send_message(sid, answer)

        result = await complete_discovery(sid)
        assert result["status"] == "completed"
        assert result["person_id"] == PERSON_ID
        assert result["extracted"]["goals"]["target_role"]
        assert isinstance(result["extracted"]["motivators"]["primary"], list)
        assert result["confidence"] > 0.0

        # Session should now be completed
        status = await get_session_status(sid)
        assert status["status"] == "completed"
