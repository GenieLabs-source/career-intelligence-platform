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
import re
import time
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
_persist_onboarding_evidence = discovery_pipeline._persist_onboarding_evidence


# ── Helpers ───────────────────────────────────────────────────────────────────

PERSON_ID = "test-discovery-person-001"
TEST_SOURCE_INTERACTION_ID = "accepted-test-interaction"
TEST_SOURCE_ANSWER = (
    "answer; Answer 0; Climate Works; Earth Systems; Product Lead; "
    "Staff Engineer; Principal Engineer; Staff Platform Engineer; "
    "Principal Platform Engineer; Systems thinking; mission impact; "
    "technical autonomy; bureaucracy; small_team; high; yes; no; "
    "I learned to lead through a difficult migration."
)


def _test_evidence_quote(value):
    if type(value) is bool:
        return "yes" if value else "no"
    return str(value)


def _grounded(payload, *, source_id=TEST_SOURCE_INTERACTION_ID):
    grounded = json.loads(json.dumps(payload))
    validated = discovery_pipeline._validate_discovery_extraction(grounded)
    grounded["evidence"] = {
        path: {
            "source_interaction_id": source_id,
            "quote": _test_evidence_quote(value),
        }
        for path, value in (
            discovery_pipeline._discovery_fact_evidence_values(validated).items()
        )
    }
    return grounded


def _accepted_interactions(
    *,
    source_id=TEST_SOURCE_INTERACTION_ID,
    answer=TEST_SOURCE_ANSWER,
):
    return {
        source_id: {
            "message": answer,
            "question": "What matters in your next role?",
            "turn_index": 1,
        }
    }


async def _complete_with_extraction_payload(
    monkeypatch,
    extraction_payload,
    *,
    raw_answer=TEST_SOURCE_ANSWER,
    assistant_question="What matters in your next role?",
    gateway_prompts=None,
):
    session_id = f"completion-payload-{uuid.uuid4()}"
    raw_content = {
        "question": assistant_question,
        "message": raw_answer,
        "turn_index": 2,
        "profile_eligible": False,
        "resume_eligible": False,
    }
    ledger_events = [
        {
            "id": TEST_SOURCE_INTERACTION_ID,
            "turn_type": "discovery_answer",
            "source": "user",
            "content": raw_content,
        },
        {
            "id": f"accepted-{session_id}",
            "turn_type": "discovery_answer_accepted",
            "source": "user",
            "content": {
                **raw_content,
                "source_interaction_id": TEST_SOURCE_INTERACTION_ID,
                "coaching_eligible": True,
            },
        },
    ]

    async def load_ledger(_person_id, seen_session_id, *, limit):
        assert seen_session_id == session_id
        assert limit == 100
        return ledger_events

    payloads = (
        extraction_payload
        if isinstance(extraction_payload, list)
        else [extraction_payload]
    )

    class PayloadGateway:
        calls = 0

        async def generate(self, **kwargs):
            if gateway_prompts is not None:
                gateway_prompts.append(kwargs["user"])
            payload = payloads[min(self.calls, len(payloads) - 1)]
            self.calls += 1
            return AIResponse(
                text=json.dumps(payload),
                provider="test-provider",
                model="extract-model",
            )

    graph_batches = []

    async def capture_graph_write(statements):
        graph_batches.append(statements)

    monkeypatch.setattr(
        discovery_pipeline.episodic_memory,
        "get_session_events",
        load_ledger,
    )
    monkeypatch.setattr(discovery_pipeline, "gateway", PayloadGateway())
    monkeypatch.setattr(
        discovery_pipeline,
        "run_write_batch",
        capture_graph_write,
    )
    _sessions[session_id] = {
        "person_id": PERSON_ID,
        "system": "system",
        "messages": [{"role": "user", "content": raw_answer}],
        "turn_count": MIN_TURNS,
        "extraction_ready": True,
        "status": "active",
        "ai_usage": [],
    }

    try:
        result = await discovery_pipeline.complete_discovery(session_id)
    finally:
        _sessions.pop(session_id, None)
    return result, graph_batches


def _require_paid_provider():
    if os.environ.get("RUN_PAID_AI_TESTS") != "1":
        pytest.skip("Set RUN_PAID_AI_TESTS=1 to allow paid provider calls")
    if not gateway.is_configured():
        pytest.skip("The selected AI provider is not configured")


@pytest.mark.asyncio
async def test_pre_delete_discovery_session_cannot_write_after_reactivation(
    monkeypatch,
):
    session_id = "stale-identity-session"
    _sessions[session_id] = {
        "person_id": PERSON_ID,
        "identity_epoch": 0,
        "messages": [
            {"role": "user", "content": "start"},
            {"role": "assistant", "content": "question"},
        ],
        "turn_count": 1,
        "status": "active",
        "extraction_ready": False,
        "ai_usage": [],
    }

    @asynccontextmanager
    async def reject_old_epoch(_person_id, *, expected_identity_epoch=None):
        assert expected_identity_epoch == 0
        raise discovery_pipeline.semantic_memory.PersonIdentitySupersededError(
            "identity advanced"
        )
        yield  # pragma: no cover

    monkeypatch.setattr(
        discovery_pipeline.semantic_memory,
        "person_ingestion_guard",
        reject_old_epoch,
    )

    try:
        with pytest.raises(
            discovery_pipeline.semantic_memory.PersonIdentitySupersededError
        ):
            await send_message(session_id, "delayed old answer")
    finally:
        _sessions.pop(session_id, None)


@pytest.fixture(autouse=True)
def _isolate_discovery_erasure_guard(monkeypatch):
    @asynccontextmanager
    async def allow_active_test_person(_person_id, **_kwargs):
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

        async def accepted_discovery_events(_person_id, _session_id, *, limit):
            assert limit == 100
            raw_content = {
                "question": "What matters in your next role?",
                "message": TEST_SOURCE_ANSWER,
                "turn_index": 1,
                "profile_eligible": False,
                "resume_eligible": False,
            }
            return [
                {
                    "id": TEST_SOURCE_INTERACTION_ID,
                    "turn_type": "discovery_answer",
                    "source": "user",
                    "content": raw_content,
                },
                {
                    "id": "accepted-marker-test",
                    "turn_type": "discovery_answer_accepted",
                    "source": "user",
                    "content": {
                        **raw_content,
                        "source_interaction_id": TEST_SOURCE_INTERACTION_ID,
                        "coaching_eligible": True,
                    },
                },
            ]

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
        monkeypatch.setattr(
            discovery_pipeline,
            "_delete_discovery_answer",
            no_persistence,
        )
        monkeypatch.setattr(
            discovery_pipeline.episodic_memory,
            "get_session_events",
            accepted_discovery_events,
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

    async def absent(_person_id, **_kwargs):
        raise profile.PersonNotFoundError("missing")

    monkeypatch.setattr(profile, "get_career_narrative", absent)
    assert await _load_canonical_summary("missing-person") == ""

    async def unavailable(_person_id, **_kwargs):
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
        with pytest.raises(
            discovery_pipeline.DiscoveryAnswerStoredError,
            match="answer stored",
        ):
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
                text=f"Thanks for {answer}. What gives you energy in a good week?",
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
            {
                "role": "assistant",
                "content": (
                    "Thanks for Answer A. What gives you energy in a good week?"
                ),
            },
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
async def test_discovery_enforces_opening_warmups_and_grounded_deep_turn(
    monkeypatch,
):
    calls: list[dict] = []
    provider_messages = iter([
        "What measurable impact are you most proud of?",
        "Which achievement had the biggest result?",
        "What gives you energy? What drains you?",
        (
            "That makes sense. In your Platform Engineer role at Northstar, "
            "what judgment did you make that the resume cannot show?"
        ),
    ])

    class StageJumpingGateway:
        async def generate(self, **kwargs):
            calls.append(kwargs)
            return AIResponse(
                text=next(provider_messages),
                provider="test-provider",
                model="discovery-model",
            )

    async def canonical_summary(_person_id):
        return (
            "Current: Platform Engineer at Northstar\n"
            "Skills: deployment reliability"
        )

    monkeypatch.setattr(discovery_pipeline, "gateway", StageJumpingGateway())
    monkeypatch.setattr(
        discovery_pipeline,
        "_load_canonical_summary",
        canonical_summary,
    )

    started = await discovery_pipeline.start_discovery(
        "staged-conversation-person",
        onboarding_answers={
            "name": "Aditi Sharma",
        },
    )
    session_id = started["session_id"]
    try:
        assert started["phase"] == "opening"
        assert started["min_turns"] == MIN_TURNS == 8
        assert started["max_turns"] == MAX_TURNS == 12
        assert started["can_complete"] is False
        assert started["extraction_ready"] is False
        assert "Hi Aditi" in started["message"]
        assert "Platform Engineer at Northstar" in started["message"]
        assert started["message"].count("?") == 1
        assert "CURRENT TURN POLICY — OPENING" in calls[0]["system"]

        second = await discovery_pipeline.send_message(
            session_id,
            "I feel ready for a change.",
        )
        assert second["phase"] == "warm_up"
        assert "genuinely good day" in second["message"]
        assert second["message"].count("?") == 1
        assert "WARM-UP 1 OF 2" in calls[1]["system"]

        third = await discovery_pipeline.send_message(
            session_id,
            "Solving a hard reliability issue gives me energy.",
        )
        assert third["phase"] == "warm_up"
        assert "When a week goes well" in third["message"]
        assert third["message"].count("?") == 1
        assert "WARM-UP 2 OF 2" in calls[2]["system"]

        fourth = await discovery_pipeline.send_message(
            session_id,
            "I enjoy making careful technical trade-offs.",
        )
        assert fourth["phase"] == "deep_dive"
        assert fourth["message"] == (
            "That makes sense. In your Platform Engineer role at Northstar, "
            "what judgment did you make that the resume cannot show?"
        )
        assert fourth["message"].count("?") == 1
        assert "CURRENT TURN POLICY — DEEP DIVE 1" in calls[3]["system"]
        assert fourth["can_complete"] is False
        assert fourth["status"] == "active"
    finally:
        _sessions.pop(session_id, None)


@pytest.mark.asyncio
async def test_early_readiness_marker_is_stripped_and_cannot_end_warmup(monkeypatch):
    session_id = "premature-readiness-with-question"
    _sessions[session_id] = {
        "person_id": PERSON_ID,
        "system": "system",
        "career_dna_summary": "Platform Engineer at Northstar",
        "onboarding_answers": {},
        "messages": [{"role": "assistant", "content": "Opening question?"}],
        "turn_count": 1,
        "extraction_ready": False,
        "status": "active",
        "ai_usage": [],
    }

    class PrematureGateway:
        async def generate(self, **kwargs):
            return AIResponse(
                text=(
                    "Thanks for sharing. What gives you energy in a good week?\n"
                    '{"extraction_ready": true}'
                ),
                provider="test-provider",
                model="discovery-model",
            )

    monkeypatch.setattr(discovery_pipeline, "gateway", PrematureGateway())
    try:
        result = await discovery_pipeline.send_message(session_id, "My answer")
        assert result["turn"] == 2
        assert result["phase"] == "warm_up"
        assert result["extraction_ready"] is False
        assert result["can_complete"] is False
        assert result["status"] == "active"
        assert "extraction_ready" not in result["message"]
        assert "extraction_ready" not in _sessions[session_id]["messages"][-1]["content"]
    finally:
        _sessions.pop(session_id, None)


@pytest.mark.asyncio
async def test_empty_early_readiness_marker_uses_safe_question_and_advances(monkeypatch):
    session_id = "premature-marker-only"
    _sessions[session_id] = {
        "person_id": PERSON_ID,
        "system": "system",
        "career_dna_summary": "",
        "onboarding_answers": {},
        "messages": [{"role": "assistant", "content": "Opening question?"}],
        "turn_count": 1,
        "extraction_ready": False,
        "status": "active",
        "ai_usage": [],
    }

    class MarkerOnlyGateway:
        async def generate(self, **kwargs):
            return AIResponse(
                text='{"extraction_ready": true}',
                provider="test-provider",
                model="discovery-model",
                input_tokens=12,
                output_tokens=4,
            )

    monkeypatch.setattr(discovery_pipeline, "gateway", MarkerOnlyGateway())
    try:
        result = await discovery_pipeline.send_message(session_id, "My answer")
        assert result["turn"] == 2
        assert result["phase"] == "warm_up"
        assert result["status"] == "active"
        assert result["extraction_ready"] is False
        assert result["can_complete"] is False
        assert result["message"] == (
            "Thanks for sharing that. On a genuinely good day in your work or "
            "studies, what tends to give you the most energy?"
        )
        assert _sessions[session_id]["turn_count"] == 2
        assert _sessions[session_id]["messages"][-2:] == [
            {"role": "user", "content": "My answer"},
            {"role": "assistant", "content": result["message"]},
        ]
        # The provider returned a billable response, so its usage remains in
        # the session even though the server replaced the unusable text.
        assert len(_sessions[session_id]["ai_usage"]) == 1
        assert _sessions[session_id]["ai_usage"][0]["total_tokens"] == 16
    finally:
        _sessions.pop(session_id, None)


@pytest.mark.asyncio
async def test_readiness_is_honored_at_minimum_and_status_contract_is_consistent(
    monkeypatch,
):
    session_id = "readiness-at-minimum"
    _sessions[session_id] = {
        "person_id": PERSON_ID,
        "system": "system",
        "career_dna_summary": "Platform Engineer at Northstar",
        "onboarding_answers": {},
        "messages": [{"role": "assistant", "content": "Deep question?"}],
        "turn_count": MIN_TURNS - 1,
        "extraction_ready": False,
        "status": "active",
        "ai_usage": [],
    }

    class ReadyGateway:
        async def generate(self, **kwargs):
            return AIResponse(
                text=(
                    "That gives me a grounded picture of what matters to you.\n"
                    '{"extraction_ready": true}'
                ),
                provider="test-provider",
                model="discovery-model",
            )

    monkeypatch.setattr(discovery_pipeline, "gateway", ReadyGateway())
    try:
        result = await discovery_pipeline.send_message(session_id, "Final answer")
        assert result["turn"] == MIN_TURNS
        assert result["phase"] == "deep_dive"
        assert result["min_turns"] == MIN_TURNS
        assert result["max_turns"] == MAX_TURNS
        assert result["extraction_ready"] is True
        assert result["can_complete"] is True
        assert result["status"] == "ready_to_complete"
        assert "extraction_ready" not in result["message"]

        status = await discovery_pipeline.get_session_status(session_id)
        assert status == {
            "session_id": session_id,
            "person_id": PERSON_ID,
            "turn_count": MIN_TURNS,
            "phase": "deep_dive",
            "min_turns": MIN_TURNS,
            "max_turns": MAX_TURNS,
            "planned_questions": MAX_TURNS,
            "status": "ready_to_complete",
            "extraction_ready": True,
            "can_complete": True,
            "completion_state": "not_started",
            "completion_error_reason": None,
        }
        with pytest.raises(ValueError, match="ready_to_complete"):
            await discovery_pipeline.send_message(session_id, "Too late")
    finally:
        _sessions.pop(session_id, None)


@pytest.mark.asyncio
async def test_redo_from_ready_state_reopens_the_session(monkeypatch):
    session_id = "redo-ready-question"
    opening = "Hi Aditi. How are you feeling about your career right now?"
    previous_question = (
        "In your Platform Engineer role, what changed because of your contribution?"
    )
    _sessions[session_id] = {
        "person_id": PERSON_ID,
        "system": "system",
        "career_dna_summary": "Current: Platform Engineer at Northstar",
        "onboarding_answers": {"name": "Aditi Sharma"},
        "messages": [
            {"role": "user", "content": "I'm ready."},
            {"role": "assistant", "content": opening},
            {"role": "user", "content": "It improved reliability."},
            {"role": "assistant", "content": previous_question},
            {"role": "user", "content": "Incidents fell significantly."},
            {"role": "assistant", "content": "Thanks, I have enough now."},
        ],
        "turn_count": MIN_TURNS,
        "extraction_ready": True,
        "status": "ready_to_complete",
        "ai_usage": [],
    }
    deleted = []

    async def delete(person_id, seen_session_id, turn_index):
        deleted.append((person_id, seen_session_id, turn_index))

    monkeypatch.setattr(discovery_pipeline, "_delete_discovery_answer", delete)
    try:
        result = await discovery_pipeline.redo_last_question(session_id)
        assert result == {
            "session_id": session_id,
            "message": previous_question,
            "turn": MIN_TURNS - 1,
            "phase": "deep_dive",
            "min_turns": MIN_TURNS,
            "max_turns": MAX_TURNS,
            "planned_questions": MAX_TURNS,
            "extraction_ready": False,
            "can_complete": False,
            "status": "active",
            "redo": True,
        }
        assert _sessions[session_id]["status"] == "active"
        assert _sessions[session_id]["extraction_ready"] is False
        assert _sessions[session_id]["turn_count"] == MIN_TURNS - 1
        assert _sessions[session_id]["messages"][-1] == {
            "role": "assistant",
            "content": previous_question,
        }
        assert deleted == [(PERSON_ID, session_id, MIN_TURNS - 1)]
    finally:
        _sessions.pop(session_id, None)


@pytest.mark.asyncio
async def test_redo_ambiguous_redis_commit_does_not_restore_retracted_answer(monkeypatch):
    session_id = "redo-ambiguous-commit"
    _sessions[session_id] = {
        "person_id": PERSON_ID,
        "system": "system",
        "messages": [
            {"role": "user", "content": "Ready"},
            {"role": "assistant", "content": "Opening"},
            {"role": "user", "content": "Old answer"},
            {"role": "assistant", "content": "Follow-up"},
        ],
        "turn_count": 2,
        "extraction_ready": False,
        "status": "active",
        "ai_usage": [],
    }
    restored = []

    async def delete(*_args):
        return None

    async def restore(*_args):
        restored.append(_args)

    async def commit_then_raise(seen_session_id, data, **_kwargs):
        _sessions[seen_session_id] = data
        raise ConnectionError("reply lost after Redis commit")

    monkeypatch.setattr(discovery_pipeline, "_delete_discovery_answer", delete)
    monkeypatch.setattr(discovery_pipeline, "_persist_discovery_answer", restore)
    monkeypatch.setattr(discovery_pipeline, "_set_session", commit_then_raise)
    try:
        result = await discovery_pipeline.redo_last_question(
            session_id,
            request_id="redo-request-1234",
        )
        assert result["redo"] is True
        assert restored == []
        assert _sessions[session_id]["messages"][-1]["content"] == "Opening"
    finally:
        _sessions.pop(session_id, None)


@pytest.mark.asyncio
async def test_redo_durable_erasure_guard_preserves_session(monkeypatch):
    session_id = "redo-erased-person"
    original_messages = [
        {"role": "user", "content": "I'm ready."},
        {"role": "assistant", "content": "How is work feeling?"},
        {"role": "user", "content": "Uncertain."},
        {"role": "assistant", "content": "What would improve it?"},
    ]
    _sessions[session_id] = {
        "person_id": PERSON_ID,
        "system": "system",
        "messages": list(original_messages),
        "turn_count": 2,
        "extraction_ready": False,
        "status": "active",
        "ai_usage": [],
    }

    @asynccontextmanager
    async def reject_erased_person(person_id, **_kwargs):
        assert person_id == PERSON_ID
        raise discovery_pipeline.semantic_memory.PersonErasedError("durably erased")
        yield  # pragma: no cover - required for an async context manager

    monkeypatch.setattr(
        discovery_pipeline.semantic_memory,
        "person_ingestion_guard",
        reject_erased_person,
    )

    try:
        with pytest.raises(discovery_pipeline.semantic_memory.PersonErasedError):
            await discovery_pipeline.redo_last_question(session_id)
        assert _sessions[session_id]["messages"] == original_messages
        assert _sessions[session_id]["turn_count"] == 2
    finally:
        _sessions.pop(session_id, None)


@pytest.mark.asyncio
async def test_provider_cannot_end_before_four_deep_questions_are_answered(
    monkeypatch,
):
    calls: list[dict] = []

    class AlwaysReadyGateway:
        async def generate(self, **kwargs):
            calls.append(kwargs)
            system = kwargs["system"]
            if "POLICY — OPENING" in system:
                text = (
                    "Hi Aditi, welcome. I reviewed your Platform Engineer at "
                    "Northstar background. How are you feeling about work today?"
                )
            elif "WARM-UP 1 OF 2" in system:
                text = "Thanks for that. What gives you energy in a good week?"
            elif "WARM-UP 2 OF 2" in system:
                text = "That helps. What makes a workday feel satisfying to you?"
            else:
                deep_number = system.split("DEEP DIVE ", 1)[1].split(" ", 1)[0]
                text = (
                    "In your Platform Engineer role at Northstar, what does "
                    f"deep example {deep_number} reveal that your resume cannot?"
                )
            if len(calls) > 1:
                text += '\n{"extraction_ready": true}'
            return AIResponse(
                text=text,
                provider="test-provider",
                model="discovery-model",
            )

    async def canonical_summary(_person_id):
        return "Current: Platform Engineer at Northstar"

    monkeypatch.setattr(discovery_pipeline, "gateway", AlwaysReadyGateway())
    monkeypatch.setattr(
        discovery_pipeline,
        "_load_canonical_summary",
        canonical_summary,
    )

    started = await discovery_pipeline.start_discovery(
        "minimum-depth-person",
        onboarding_answers={"name": "Aditi Sharma"},
    )
    session_id = started["session_id"]
    responses = []
    try:
        for answer_number in range(1, MIN_TURNS):
            response = await discovery_pipeline.send_message(
                session_id,
                f"Grounded answer {answer_number}",
            )
            responses.append(response)

        assert [response["phase"] for response in responses[:2]] == [
            "warm_up",
            "warm_up",
        ]
        assert all(
            response["phase"] == "deep_dive"
            for response in responses[2:]
        )
        # Turns 4-7 are four visible deeper questions. Even though the provider
        # asked to finish after every answer, none may end the session early.
        for response in responses[:-1]:
            assert response["status"] == "active"
            assert response["extraction_ready"] is False
        assert [response["turn"] for response in responses[2:6]] == [4, 5, 6, 7]
        for deep_number, response in enumerate(responses[2:6], start=1):
            assert "Platform Engineer role at Northstar" in response["message"]
            assert (
                f"CURRENT TURN POLICY — DEEP DIVE {deep_number}"
                in calls[deep_number + 2]["system"]
            )
            assert response["can_complete"] is False
        assert responses[-1]["turn"] == MIN_TURNS
        assert responses[-1]["status"] == "ready_to_complete"
        assert responses[-1]["extraction_ready"] is True
        assert responses[-1]["can_complete"] is True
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
        _grounded({
            "goals": {
                "target_role": "Staff Engineer",
                "target_industries": [],
                "target_companies": ["Climate Works", "Earth Systems"],
            },
            "motivators": {"primary": ["mission impact"]},
            "constraints": {"location_locked": False},
            "defining_story": "I learned to lead through a difficult migration.",
        }),
        "session-lossless",
        accepted_interactions=_accepted_interactions(),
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
    cleanup_query = batches[0][0][0]
    assert "node.source = 'discovery_chat'" in cleanup_query
    assert "phase1_mcq" not in cleanup_query
    assert all(" = $properties" in query for query, _ in batches[0][1:])

    await _write_discovery_to_graph(
        "discovery-lossless-person",
        _grounded({
            "goals": {"target_role": "Principal Engineer"},
            "confidence": 0.91,
        }),
        "session-replacement",
        accepted_interactions=_accepted_interactions(),
    )

    assert len(batches[1]) == 2
    replacement_query, replacement_params = batches[1][1]
    assert "source: 'discovery_chat'" in replacement_query
    assert "SET g = $properties" in replacement_query
    assert replacement_params["properties"] == {
        "person_id": "discovery-lossless-person",
        "target_role": "Principal Engineer",
        "source": "discovery_chat",
        "session_id": "session-replacement",
        "schema_version": 3,
        "assertion_status": "grounded_ai_extracted",
        "profile_eligible": True,
        "resume_eligible": False,
        "grounding_version": 1,
        "source_interaction_ids": [TEST_SOURCE_INTERACTION_ID],
        "evidence_json": json.dumps(
            {
                "goals.target_role": {
                    "source_interaction_id": TEST_SOURCE_INTERACTION_ID,
                    "quote": "Principal Engineer",
                }
            },
            ensure_ascii=True,
            sort_keys=True,
        ),
        "confidence": 0.91,
    }


@pytest.mark.asyncio
async def test_discovery_rerun_replaces_only_discovery_owned_projection(monkeypatch):
    batches = []

    async def capture_graph_write(statements):
        batches.append(statements)

    monkeypatch.setattr(
        discovery_pipeline,
        "run_write_batch",
        capture_graph_write,
    )
    accepted = _accepted_interactions()
    await _write_discovery_to_graph(
        PERSON_ID,
        _grounded({
            "goals": {
                "target_role": "Staff Engineer",
                "target_companies": ["Climate Works"],
            },
            "motivators": {"primary": ["mission impact"]},
            "hidden_strengths": ["Systems thinking"],
            "defining_story": (
                "I learned to lead through a difficult migration."
            ),
        }),
        "first-discovery-session",
        accepted_interactions=accepted,
    )
    await _write_discovery_to_graph(
        PERSON_ID,
        _grounded({
            "goals": {"target_role": "Principal Engineer"},
        }),
        "replacement-discovery-session",
        accepted_interactions=accepted,
    )

    assert len(batches) == 2
    motivator_query = next(
        query
        for query, _params in batches[0]
        if "MERGE (m:Motivator" in query
    )
    assert "source: 'discovery_chat'" in motivator_query
    assert "SET m = $properties" in motivator_query
    cleanup_query = batches[1][0][0]
    assert "node.source = 'discovery_chat'" in cleanup_query
    assert "phase1_mcq" not in cleanup_query
    # Cleanup and recreation share the single run_write_batch transaction.
    assert len(batches[1]) == 2
    goal_query, goal_params = batches[1][1]
    assert "MERGE (g:Goal" in goal_query
    assert "source: 'discovery_chat'" in goal_query
    assert "SET g = $properties" in goal_query
    assert goal_params["properties"]["target_role"] == "Principal Engineer"
    assert "target_companies" not in goal_params["properties"]
    assert not any(
        "MERGE (m:Motivator" in query
        or "MERGE (hs:HiddenStrength" in query
        or "MERGE (ds:DefiningStory" in query
        for query, _params in batches[1][1:]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "target_role",
        "evidence_source_id",
        "evidence_quote",
        "expected_detail",
    ),
    [
        (
            "Staff Engineer",
            "hallucinated-interaction-id",
            "Staff Engineer",
            "unknown accepted interaction",
        ),
        (
            "Staff Engineer",
            "durable-accepted-answer",
            "staff engineer",
            "quote is not verbatim",
        ),
        (
            "Astronaut",
            "durable-accepted-answer",
            "I want",
            "quote does not contain the extracted value",
        ),
    ],
)
async def test_unsupported_discovery_evidence_never_reaches_neo4j(
    monkeypatch,
    target_role,
    evidence_source_id,
    evidence_quote,
    expected_detail,
):
    session_id = f"unsupported-evidence-{uuid.uuid4()}"
    raw_answer = "I want a Staff Engineer role in climate technology."
    raw_content = {
        "question": "What do you want next?",
        "message": raw_answer,
        "turn_index": 2,
        "profile_eligible": False,
        "resume_eligible": False,
    }
    ledger_events = [
        {
            "id": "durable-accepted-answer",
            "turn_type": "discovery_answer",
            "source": "user",
            "content": raw_content,
        },
        {
            "id": "durable-acceptance-marker",
            "turn_type": "discovery_answer_accepted",
            "source": "user",
            "content": {
                **raw_content,
                "source_interaction_id": "durable-accepted-answer",
                "coaching_eligible": True,
            },
        },
    ]
    original_ledger = json.loads(json.dumps(ledger_events))

    async def load_ledger(_person_id, seen_session_id, *, limit):
        assert seen_session_id == session_id
        assert limit == 100
        return ledger_events

    class UnsupportedEvidenceGateway:
        async def generate(self, **_kwargs):
            return AIResponse(
                text=json.dumps({
                    "goals": {"target_role": target_role},
                    "evidence": {
                        "goals.target_role": {
                            "source_interaction_id": evidence_source_id,
                            "quote": evidence_quote,
                        }
                    },
                    "confidence": 0.99,
                }),
                provider="test-provider",
                model="extract-model",
            )

    graph_batches = []

    async def capture_graph_write(statements):
        graph_batches.append(statements)

    monkeypatch.setattr(
        discovery_pipeline.episodic_memory,
        "get_session_events",
        load_ledger,
    )
    monkeypatch.setattr(
        discovery_pipeline,
        "gateway",
        UnsupportedEvidenceGateway(),
    )
    monkeypatch.setattr(
        discovery_pipeline,
        "run_write_batch",
        capture_graph_write,
    )
    _sessions[session_id] = {
        "person_id": PERSON_ID,
        "system": "system",
        "messages": [{"role": "user", "content": raw_answer}],
        "turn_count": MIN_TURNS,
        "extraction_ready": True,
        "status": "active",
        "ai_usage": [],
    }

    try:
        result = await discovery_pipeline.complete_discovery(session_id)

        assert result["status"] == "error"
        assert result["reason"] == "extraction_validation_failed"
        assert expected_detail in result["detail"]
        assert graph_batches == []
        assert "completion_extraction" not in _sessions[session_id]
        assert _sessions[session_id]["status"] == "active"
        # Validation is read-only with respect to the immutable raw-answer
        # ledger, so rejected model output cannot discard the user's answer.
        assert ledger_events == original_ledger
    finally:
        _sessions.pop(session_id, None)


@pytest.mark.asyncio
async def test_grounded_discovery_projects_node_scoped_evidence(monkeypatch):
    session_id = "grounded-evidence-success"
    source_id = "durable-grounded-answer"
    raw_answer = (
        "I want a Staff Engineer role in climate technology. No, I cannot "
        "relocate from Pune."
    )
    raw_content = {
        "question": "What do you want next, and what constraints matter?",
        "message": raw_answer,
        "turn_index": 3,
        "profile_eligible": False,
        "resume_eligible": False,
    }
    unaccepted_answer = "I want to be CEO instead."
    ledger_events = [
        {
            "id": source_id,
            "turn_type": "discovery_answer",
            "source": "user",
            "content": raw_content,
        },
        {
            "id": "unaccepted-raw-answer",
            "turn_type": "discovery_answer",
            "source": "user",
            "content": {
                **raw_content,
                "message": unaccepted_answer,
                "turn_index": 4,
            },
        },
        {
            "id": "durable-grounded-marker",
            "turn_type": "discovery_answer_accepted",
            "source": "user",
            "content": {
                **raw_content,
                "source_interaction_id": source_id,
                "coaching_eligible": True,
            },
        },
    ]
    extraction_payload = {
        "goals": {"target_role": "Staff Engineer"},
        "constraints": {"open_to_relocation": False},
        "evidence": {
            "goals.target_role": {
                "source_interaction_id": source_id,
                "quote": "Staff Engineer",
            },
            "constraints.open_to_relocation": {
                "source_interaction_id": source_id,
                "quote": "No",
            },
        },
        "confidence": 0.91,
    }
    extraction_calls = []

    async def load_ledger(_person_id, seen_session_id, *, limit):
        assert seen_session_id == session_id
        assert limit == 100
        return ledger_events

    class GroundedGateway:
        async def generate(self, **kwargs):
            extraction_calls.append(kwargs)
            return AIResponse(
                text=json.dumps(extraction_payload),
                provider="test-provider",
                model="extract-model",
            )

    graph_batches = []

    async def capture_graph_write(statements):
        graph_batches.append(statements)

    monkeypatch.setattr(
        discovery_pipeline.episodic_memory,
        "get_session_events",
        load_ledger,
    )
    monkeypatch.setattr(discovery_pipeline, "gateway", GroundedGateway())
    monkeypatch.setattr(
        discovery_pipeline,
        "run_write_batch",
        capture_graph_write,
    )
    _sessions[session_id] = {
        "person_id": PERSON_ID,
        "system": "system",
        "messages": [{"role": "user", "content": "untrusted cache text"}],
        "turn_count": MIN_TURNS,
        "extraction_ready": True,
        "status": "active",
        "ai_usage": [],
    }

    try:
        result = await discovery_pipeline.complete_discovery(session_id)

        assert result["status"] == "completed"
        assert len(graph_batches) == 1
        prompt = extraction_calls[0]["user"]
        assert f'"accepted_interaction_id": "{source_id}"' in prompt
        assert f'"user_answer": "{raw_answer}"' in prompt
        assert unaccepted_answer not in prompt

        node_properties = {
            label: params["properties"]
            for query, params in graph_batches[0]
            for label in ("Goal", "Constraint")
            if f":{label}" in query
        }
        assert node_properties["Goal"]["source_interaction_ids"] == [source_id]
        assert node_properties["Constraint"]["source_interaction_ids"] == [source_id]
        assert json.loads(node_properties["Goal"]["evidence_json"]) == {
            "goals.target_role": extraction_payload["evidence"][
                "goals.target_role"
            ]
        }
        assert json.loads(node_properties["Constraint"]["evidence_json"]) == {
            "constraints.open_to_relocation": extraction_payload["evidence"][
                "constraints.open_to_relocation"
            ]
        }
        assert node_properties["Goal"]["assertion_status"] == (
            "grounded_ai_extracted"
        )
        assert node_properties["Goal"]["profile_eligible"] is True
        assert node_properties["Goal"]["resume_eligible"] is False
    finally:
        _sessions.pop(session_id, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider_value", "evidence_quote", "expected"),
    [
        ("yes", "yes", True),
        (" TRUE ", "true", True),
        ("no", "no", False),
        ("FALSE", "false", False),
    ],
)
async def test_completion_repairs_evidence_grounded_quoted_boolean_literals(
    monkeypatch,
    provider_value,
    evidence_quote,
    expected,
):
    session_id = f"quoted-boolean-{uuid.uuid4()}"
    source_id = "quoted-boolean-answer"
    raw_answer = f"Staff Engineer; {evidence_quote}"
    raw_content = {
        "question": "What role do you want, and are you open to relocation?",
        "message": raw_answer,
        "turn_index": 4,
        "profile_eligible": False,
        "resume_eligible": False,
    }
    ledger_events = [
        {
            "id": source_id,
            "turn_type": "discovery_answer",
            "source": "user",
            "content": raw_content,
        },
        {
            "id": "quoted-boolean-accepted",
            "turn_type": "discovery_answer_accepted",
            "source": "user",
            "content": {
                **raw_content,
                "source_interaction_id": source_id,
                "coaching_eligible": True,
            },
        },
    ]
    extraction_payload = {
        "goals": {"target_role": "Staff Engineer"},
        "constraints": {"open_to_relocation": provider_value},
        "evidence": {
            "goals.target_role": {
                "source_interaction_id": source_id,
                "quote": "Staff Engineer",
            },
            "constraints.open_to_relocation": {
                "source_interaction_id": source_id,
                "quote": evidence_quote,
            },
        },
        "confidence": 0.88,
    }

    async def load_ledger(_person_id, seen_session_id, *, limit):
        assert seen_session_id == session_id
        assert limit == 100
        return ledger_events

    class QuotedBooleanGateway:
        calls = 0

        async def generate(self, **_kwargs):
            self.calls += 1
            return AIResponse(
                text=json.dumps(extraction_payload),
                provider="test-provider",
                model="extract-model",
            )

    gateway_double = QuotedBooleanGateway()
    graph_batches = []

    async def capture_graph_write(statements):
        graph_batches.append(statements)

    monkeypatch.setattr(
        discovery_pipeline.episodic_memory,
        "get_session_events",
        load_ledger,
    )
    monkeypatch.setattr(discovery_pipeline, "gateway", gateway_double)
    monkeypatch.setattr(
        discovery_pipeline,
        "run_write_batch",
        capture_graph_write,
    )
    _sessions[session_id] = {
        "person_id": PERSON_ID,
        "system": "system",
        "messages": [{"role": "user", "content": raw_answer}],
        "turn_count": MIN_TURNS,
        "extraction_ready": True,
        "status": "active",
        "ai_usage": [],
    }

    try:
        result = await discovery_pipeline.complete_discovery(session_id)

        assert result["status"] == "completed"
        assert gateway_double.calls == 1
        assert result["extracted"]["constraints"]["open_to_relocation"] is expected
        constraint_properties = next(
            params["properties"]
            for query, params in graph_batches[0]
            if "MERGE (c:Constraint" in query
        )
        assert constraint_properties["open_to_relocation"] is expected
        # Provider output is treated as immutable input to the repair.
        assert extraction_payload["constraints"]["open_to_relocation"] == (
            provider_value
        )
    finally:
        _sessions.pop(session_id, None)


@pytest.mark.parametrize(
    ("provider_value", "evidence_quote"),
    [
        ("maybe", "maybe"),
        ("yes", "I could relocate"),
        (1, "yes"),
        (None, "no"),
    ],
)
def test_malformed_optional_boolean_is_discarded_without_losing_grounded_facts(
    provider_value,
    evidence_quote,
):
    source_id = "optional-boolean-answer"
    answer = f"Staff Engineer; {evidence_quote}"
    payload = {
        "goals": {"target_role": "Staff Engineer"},
        "constraints": {"open_to_relocation": provider_value},
        "evidence": {
            "goals.target_role": {
                "source_interaction_id": source_id,
                "quote": "Staff Engineer",
            },
            "constraints.open_to_relocation": {
                "source_interaction_id": source_id,
                "quote": evidence_quote,
            },
        },
    }

    validated = discovery_pipeline._validate_grounded_discovery_extraction(
        payload,
        _accepted_interactions(source_id=source_id, answer=answer),
    )

    assert validated["goals"] == {"target_role": "Staff Engineer"}
    assert validated["constraints"] == {}
    assert set(validated["evidence"]) == {"goals.target_role"}
    assert payload["constraints"]["open_to_relocation"] is provider_value


def test_quoted_boolean_repair_requires_whole_evidence_tokens():
    source_id = "boolean-substring-answer"
    payload = {
        "goals": {"target_role": "Staff Engineer"},
        "constraints": {"open_to_relocation": "yes"},
        "evidence": {
            "goals.target_role": {
                "source_interaction_id": source_id,
                "quote": "Staff Engineer",
            },
            "constraints.open_to_relocation": {
                "source_interaction_id": source_id,
                "quote": "yes",
            },
        },
    }

    validated = discovery_pipeline._validate_grounded_discovery_extraction(
        payload,
        _accepted_interactions(
            source_id=source_id,
            answer="Staff Engineer; I considered moving yesterday.",
        ),
    )

    assert validated["constraints"] == {}
    assert set(validated["evidence"]) == {"goals.target_role"}


def test_discarded_boolean_does_not_hide_unmatched_evidence_or_empty_extraction():
    source_id = "discarded-boolean-answer"
    accepted = _accepted_interactions(source_id=source_id, answer="maybe")
    only_malformed_boolean = {
        "constraints": {"open_to_relocation": "maybe"},
        "evidence": {
            "constraints.open_to_relocation": {
                "source_interaction_id": source_id,
                "quote": "maybe",
            },
        },
    }

    with pytest.raises(
        discovery_pipeline.ProviderResponseError,
        match="must contain at least one career intelligence field",
    ):
        discovery_pipeline._validate_grounded_discovery_extraction(
            only_malformed_boolean,
            accepted,
        )

    with pytest.raises(
        discovery_pipeline.ProviderResponseError,
        match="evidence has no matching fact",
    ):
        discovery_pipeline._validate_grounded_discovery_extraction(
            {
                "goals": {"target_role": "Staff Engineer"},
                "constraints": {"open_to_relocation": "maybe"},
                "evidence": {
                    "goals.target_role": {
                        "source_interaction_id": source_id,
                        "quote": "Staff Engineer",
                    },
                    "constraints.open_to_relocation": {
                        "source_interaction_id": source_id,
                        "quote": "maybe",
                    },
                    "constraints.location_locked": {
                        "source_interaction_id": source_id,
                        "quote": "maybe",
                    },
                },
            },
            _accepted_interactions(
                source_id=source_id,
                answer="Staff Engineer; maybe",
            ),
        )


def test_strict_grounding_validator_still_rejects_missing_evidence():
    payload = {
        "goals": {"target_role": "Staff Engineer"},
        "risk_tolerance": "high",
        "evidence": {
            "goals.target_role": {
                "source_interaction_id": TEST_SOURCE_INTERACTION_ID,
                "quote": "Staff Engineer",
            },
        },
    }

    with pytest.raises(
        discovery_pipeline.ProviderResponseError,
        match="evidence is missing for: risk_tolerance",
    ):
        discovery_pipeline._validate_grounded_discovery_extraction(
            payload,
            _accepted_interactions(),
        )


@pytest.mark.asyncio
async def test_completion_discards_optional_facts_without_evidence(monkeypatch):
    payload = {
        "goals": {"target_role": "Staff Engineer"},
        "motivators": {
            "mission_driven": True,
            "growth_vs_stability": "growth",
        },
        "work_style": {
            "structure": "high_structure",
            "remote_preference": "hybrid",
        },
        "constraints": {"location_locked": False},
        "risk_tolerance": "high",
        "evidence": {
            "goals.target_role": {
                "source_interaction_id": TEST_SOURCE_INTERACTION_ID,
                "quote": "Staff Engineer",
            },
        },
        "confidence": 0.87,
    }

    result, graph_batches = await _complete_with_extraction_payload(
        monkeypatch,
        payload,
    )

    assert result["status"] == "completed"
    assert result["extracted"]["goals"] == {"target_role": "Staff Engineer"}
    assert result["extracted"]["motivators"] == {}
    assert result["extracted"]["work_style"] == {}
    assert result["extracted"]["constraints"] == {}
    assert "risk_tolerance" not in result["extracted"]
    assert set(result["extracted"]["evidence"]) == {"goals.target_role"}
    assert len(graph_batches) == 1
    assert any("MERGE (g:Goal" in query for query, _params in graph_batches[0])
    assert not any(
        "MERGE (m:Motivator" in query
        or "MERGE (ws:WorkStyle" in query
        or "MERGE (c:Constraint" in query
        for query, _params in graph_batches[0]
    )


@pytest.mark.asyncio
async def test_completion_discards_optional_facts_with_unsupported_evidence(
    monkeypatch,
):
    payload = {
        "goals": {"target_role": "Staff Engineer"},
        "work_style": {"structure": "high_structure"},
        "risk_tolerance": "high",
        "defining_story": "I learned to lead through a difficult migration.",
        "evidence": {
            "goals.target_role": {
                "source_interaction_id": TEST_SOURCE_INTERACTION_ID,
                "quote": "Staff Engineer",
            },
            "work_style.structure": {
                "source_interaction_id": TEST_SOURCE_INTERACTION_ID,
                "quote": "high",
            },
            "risk_tolerance": {
                "source_interaction_id": "unknown-interaction",
                "quote": "high",
            },
            "defining_story": {
                "source_interaction_id": TEST_SOURCE_INTERACTION_ID,
                "quote": "a migration shaped how I lead",
            },
        },
        "confidence": 0.82,
    }

    result, graph_batches = await _complete_with_extraction_payload(
        monkeypatch,
        payload,
    )

    assert result["status"] == "completed"
    assert result["extracted"]["goals"] == {"target_role": "Staff Engineer"}
    assert result["extracted"]["work_style"] == {}
    assert "risk_tolerance" not in result["extracted"]
    assert "defining_story" not in result["extracted"]
    assert set(result["extracted"]["evidence"]) == {"goals.target_role"}
    assert len(graph_batches) == 1

    with pytest.raises(
        discovery_pipeline.ProviderResponseError,
        match="quote is not verbatim",
    ):
        discovery_pipeline._validate_grounded_discovery_extraction(
            payload,
            _accepted_interactions(),
        )


@pytest.mark.asyncio
async def test_completion_reextracts_once_when_first_attempt_has_no_supported_facts(
    monkeypatch,
):
    unusable_payload = {
        "risk_tolerance": "high",
        "defining_story": "A paraphrased story",
        "evidence": {},
    }
    grounded_payload = {
        "goals": {"target_role": "Staff Engineer"},
        "evidence": {
            "goals.target_role": {
                "source_interaction_id": TEST_SOURCE_INTERACTION_ID,
                "quote": "Staff Engineer",
            },
        },
    }
    prompts = []

    result, graph_batches = await _complete_with_extraction_payload(
        monkeypatch,
        [unusable_payload, grounded_payload],
        gateway_prompts=prompts,
    )

    assert result["status"] == "completed"
    assert result["extracted"]["goals"] == {"target_role": "Staff Engineer"}
    assert result["ai_usage"]["extraction"]["calls"] == 2
    assert result["ai_usage"]["total"]["calls"] == 2
    assert len(graph_batches) == 1
    assert len(prompts) == 2
    assert "RE-EXTRACTION REQUIREMENT" not in prompts[0]
    assert "RE-EXTRACTION REQUIREMENT" in prompts[1]
    # The retry exists to correct citations, not to shrink the extraction.
    # Asking for a single fact turned every citation problem into a Career DNA
    # with one field in it, which is what people saw as "it did nothing".
    assert "do not reduce or narrow the extraction" in prompts[1]
    assert "exactly ONE" not in prompts[1]
    assert json.dumps(unusable_payload) not in prompts[1]


@pytest.mark.asyncio
async def test_completion_does_not_hide_unmatched_evidence(monkeypatch):
    payload = {
        "goals": {"target_role": "Staff Engineer"},
        "evidence": {
            "goals.target_role": {
                "source_interaction_id": TEST_SOURCE_INTERACTION_ID,
                "quote": "Staff Engineer",
            },
            "constraints.location_locked": {
                "source_interaction_id": TEST_SOURCE_INTERACTION_ID,
                "quote": "no",
            },
        },
    }

    result, graph_batches = await _complete_with_extraction_payload(
        monkeypatch,
        payload,
    )

    assert result["status"] == "error"
    assert result["reason"] == "extraction_validation_failed"
    assert "evidence has no matching fact" in result["detail"]
    assert graph_batches == []


@pytest.mark.asyncio
async def test_completion_does_not_hide_invalid_evidence(monkeypatch):
    payload = {
        "goals": {"target_role": "Staff Engineer"},
        "evidence": {
            "goals.target_role": {
                "source_interaction_id": TEST_SOURCE_INTERACTION_ID,
            },
        },
    }

    result, graph_batches = await _complete_with_extraction_payload(
        monkeypatch,
        payload,
    )

    assert result["status"] == "error"
    assert result["reason"] == "extraction_validation_failed"
    assert "must contain exactly source_interaction_id and quote" in result["detail"]
    assert graph_batches == []


@pytest.mark.asyncio
async def test_completion_rejects_when_every_fact_lacks_evidence(monkeypatch):
    result, graph_batches = await _complete_with_extraction_payload(
        monkeypatch,
        {
            "risk_tolerance": "high",
            "evidence": {},
            "confidence": 0.51,
        },
    )

    assert result["status"] == "error"
    assert result["reason"] == "extraction_validation_failed"
    assert "evidence is missing for: risk_tolerance" in result["detail"]
    assert result["ai_usage"]["extraction"]["calls"] == 2
    assert result["ai_usage"]["total"]["calls"] == 2
    assert graph_batches == []


@pytest.mark.asyncio
async def test_completion_uses_exact_story_answer_after_two_empty_extractions(
    monkeypatch,
):
    story = (
        "I led a difficult migration by aligning three teams, writing the plan, "
        "and keeping customers informed throughout the rollout."
    )
    result, graph_batches = await _complete_with_extraction_payload(
        monkeypatch,
        {"risk_tolerance": "high", "evidence": {}},
        raw_answer=story,
        assistant_question=(
            "Thinking back to a time at FinGrid, what did that experience teach "
            "you about how you lead?"
        ),
    )

    assert result["status"] == "completed"
    assert result["ai_usage"]["extraction"]["calls"] == 2
    assert result["extracted"] == {
        "defining_story": story,
        "evidence": {
            "defining_story": {
                "source_interaction_id": TEST_SOURCE_INTERACTION_ID,
                "quote": story,
            }
        },
    }
    assert len(graph_batches) == 1
    story_write = next(
        params
        for query, params in graph_batches[0]
        if "MERGE (ds:DefiningStory" in query
    )
    assert story_write["properties"]["story"] == story


@pytest.mark.asyncio
async def test_completion_keeps_strict_failure_without_story_led_interaction(
    monkeypatch,
):
    result, graph_batches = await _complete_with_extraction_payload(
        monkeypatch,
        {"risk_tolerance": "high", "evidence": {}},
        raw_answer=(
            "I prefer practical work with a steady pace and clear team ownership."
        ),
        assistant_question="What matters in your next role?",
    )

    assert result["status"] == "error"
    assert result["reason"] == "extraction_validation_failed"
    assert result["ai_usage"]["extraction"]["calls"] == 2
    assert graph_batches == []


def test_deterministic_story_fallback_does_not_mutate_accepted_interactions():
    story = (
        "I rebuilt a failing service while helping the team understand every "
        "tradeoff and own the final migration plan."
    )
    accepted = _accepted_interactions(answer=story)
    accepted[TEST_SOURCE_INTERACTION_ID]["question"] = (
        "Describe a time when your approach changed."
    )
    before = json.loads(json.dumps(accepted))

    fallback = discovery_pipeline._deterministic_grounded_story_fallback(accepted)

    assert fallback is not None
    assert fallback["defining_story"] == story
    assert accepted == before


@pytest.mark.asyncio
async def test_graph_boundary_never_applies_story_fallback(monkeypatch):
    async def fail_if_written(_statements):
        raise AssertionError("invalid extraction reached the graph")

    monkeypatch.setattr(
        discovery_pipeline,
        "run_write_batch",
        fail_if_written,
    )
    accepted = _accepted_interactions(
        answer=(
            "I led a difficult migration by aligning the team around one safe "
            "rollout plan and keeping every customer informed."
        )
    )
    accepted[TEST_SOURCE_INTERACTION_ID]["question"] = (
        "Tell me about a time when an experience shaped how you lead."
    )

    with pytest.raises(
        discovery_pipeline.ProviderResponseError,
        match="evidence is missing for: risk_tolerance",
    ):
        await discovery_pipeline._write_discovery_to_graph(
            PERSON_ID,
            {"risk_tolerance": "high", "evidence": {}},
            "strict-boundary-session",
            accepted_interactions=accepted,
        )


@pytest.mark.asyncio
async def test_completion_keeps_the_evidenced_members_of_a_list(
    monkeypatch,
):
    """One member without evidence must not discard the ones that have it."""
    payload = {
        "goals": {"target_role": "Staff Engineer"},
        "hidden_strengths": ["Systems thinking", "technical autonomy"],
        "evidence": {
            "goals.target_role": {
                "source_interaction_id": TEST_SOURCE_INTERACTION_ID,
                "quote": "Staff Engineer",
            },
            "hidden_strengths[0]": {
                "source_interaction_id": TEST_SOURCE_INTERACTION_ID,
                "quote": "Systems thinking",
            },
        },
    }

    result, graph_batches = await _complete_with_extraction_payload(
        monkeypatch,
        payload,
    )

    assert result["status"] == "completed"
    # "technical autonomy" carried no evidence and is gone; "Systems thinking"
    # was evidenced and survives rather than being thrown away with it.
    assert result["extracted"]["hidden_strengths"] == ["Systems thinking"]
    assert set(result["extracted"]["evidence"]) == {
        "goals.target_role",
        "hidden_strengths[0]",
    }
    assert len(graph_batches) == 1
    assert any(
        "MERGE (hs:HiddenStrength" in query
        for query, _params in graph_batches[0]
    )


@pytest.mark.asyncio
async def test_graph_writer_revalidates_grounding_before_batch(monkeypatch):
    graph_batches = []

    async def capture_graph_write(statements):
        graph_batches.append(statements)

    monkeypatch.setattr(
        discovery_pipeline,
        "run_write_batch",
        capture_graph_write,
    )
    payload = {
        "goals": {"target_role": "Invented executive role"},
        "evidence": {
            "goals.target_role": {
                "source_interaction_id": "not-in-ledger",
                "quote": "Invented executive role",
            }
        },
    }

    with pytest.raises(
        discovery_pipeline.ProviderResponseError,
        match="unknown accepted interaction",
    ):
        await _write_discovery_to_graph(
            PERSON_ID,
            payload,
            "direct-writer-grounding-check",
            accepted_interactions=_accepted_interactions(),
        )

    assert graph_batches == []


@pytest.mark.asyncio
@pytest.mark.parametrize("extracted_integer", [1, 5, 15])
async def test_decimal_quote_cannot_support_an_integer(
    monkeypatch,
    extracted_integer,
):
    graph_batches = []

    async def capture_graph_write(statements):
        graph_batches.append(statements)

    monkeypatch.setattr(
        discovery_pipeline,
        "run_write_batch",
        capture_graph_write,
    )
    source_id = "accepted-decimal-answer"
    payload = {
        "goals": {"target_timeline_months": extracted_integer},
        "evidence": {
            "goals.target_timeline_months": {
                "source_interaction_id": source_id,
                "quote": "1.5",
            }
        },
    }

    with pytest.raises(
        discovery_pipeline.ProviderResponseError,
        match="quote does not contain the extracted value",
    ):
        await _write_discovery_to_graph(
            PERSON_ID,
            payload,
            f"decimal-is-not-{extracted_integer}",
            accepted_interactions=_accepted_interactions(
                source_id=source_id,
                answer="My timeline is 1.5 years.",
            ),
        )

    assert graph_batches == []


@pytest.mark.parametrize(
    "quote",
    ["5,000,000", "50,00,000", "5_000_000"],
)
def test_integer_grounding_accepts_unambiguous_digit_grouping(quote):
    assert discovery_pipeline._evidence_quote_supports_value(5_000_000, quote)


@pytest.mark.asyncio
async def test_discovery_onboarding_audit_node_is_not_page_eligible(monkeypatch):
    graph_batches = []

    async def no_existing_evidence(_query, _params):
        return []

    async def capture_graph_write(statements):
        graph_batches.append(statements)

    monkeypatch.setattr(discovery_pipeline, "run_query", no_existing_evidence)
    monkeypatch.setattr(
        discovery_pipeline,
        "run_write_batch",
        capture_graph_write,
    )

    await _persist_onboarding_evidence(
        PERSON_ID,
        {"career_stage": "Growth Phase"},
    )

    assert len(graph_batches) == 1
    query, params = graph_batches[0][0]
    assert "ae.source = 'discovery_onboarding'" in query
    assert "ae.assertion_status = 'user_asserted'" in query
    assert "ae.provenance = 'explicit_onboarding_input'" in query
    assert "ae.profile_eligible = false" in query
    assert "ae.resume_eligible = false" in query
    assert json.loads(params["data_json"]) == {
        "career_stage": "Growth Phase"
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
                text=json.dumps(_grounded({
                    "goals": {"target_role": "Staff Engineer"},
                    "confidence": 0.9,
                })),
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
                text=json.dumps(_grounded({
                    "goals": {"target_role": "Staff Engineer"},
                    "hidden_strengths": ["Systems thinking"],
                    "confidence": 0.9,
                })),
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
            if "HiddenStrength" in query and "description" in params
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

    class InvalidThenValidGateway:
        calls = 0

        async def generate(self, **kwargs):
            self.calls += 1
            response_payload = payload if self.calls == 1 else _grounded({
                "goals": {"target_role": "Staff Engineer"},
                "confidence": 0.9,
            })
            return AIResponse(
                text=json.dumps(response_payload),
                provider="test-provider",
                model="extract-model",
            )

    gateway_double = InvalidThenValidGateway()
    graph_batches = []

    async def capture_graph_write(statements):
        graph_batches.append(statements)

    monkeypatch.setattr(discovery_pipeline, "gateway", gateway_double)
    monkeypatch.setattr(
        discovery_pipeline, "run_write_batch", capture_graph_write
    )

    try:
        first = await discovery_pipeline.complete_discovery(session_id)
        second = await discovery_pipeline.complete_discovery(session_id)

        assert first["status"] == "error"
        assert first["reason"] == "extraction_validation_failed"
        assert message in first["detail"]
        assert second["status"] == "completed"
        assert gateway_double.calls == 2
        assert len(graph_batches) == 1
        assert _sessions[session_id]["status"] == "completed"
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
                text=json.dumps(_grounded({
                    "goals": {"target_role": "Staff Engineer"},
                    "confidence": 0.9,
                })),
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
                    text=json.dumps(_grounded({
                        "goals": {"target_companies": ["Climate Works"]},
                        "confidence": 0.82,
                    })),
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

        for turn in range(MIN_TURNS - 1):
            message = await discovery_pipeline.send_message(session_id, f"Answer {turn}")
        assert message["ai_usage"]["cumulative"]["calls"] == MIN_TURNS
        assert message["ai_usage"]["cumulative"]["total_tokens"] == (
            MIN_TURNS * 15
        )

        completed = await discovery_pipeline.complete_discovery(session_id)
        assert completed["status"] == "completed"
        assert completed["tokens_used"] == (MIN_TURNS * 15) + 30
        assert completed["estimated_cost_usd"] == pytest.approx(
            (MIN_TURNS * 0.001) + 0.002
        )
        assert completed["ai_usage"]["discovery"]["calls"] == MIN_TURNS
        assert completed["ai_usage"]["extraction"]["model"] == "extract-model"
        assert completed["ai_usage"]["total"]["calls"] == MIN_TURNS + 1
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
                    text=json.dumps(_grounded({
                        "goals": {"target_role": "Product Lead"},
                        "confidence": 0.86,
                    })),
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
        allowlisted_onboarding = {
            key: value
            for key, value in onboarding.items()
            if key != "custom_answer"
        }
        assert json.dumps(
            allowlisted_onboarding,
            ensure_ascii=True,
            sort_keys=True,
        ) in extraction_call["user"]
        assert "custom_answer" not in extraction_call["user"]

        assert persisted == [(
            "onboarding-lossless-person",
            allowlisted_onboarding,
        )]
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
        def __init__(self):
            self.calls = []

        async def generate(self, **kwargs):
            self.calls.append(kwargs)
            return AIResponse(
                text='{"goals": {"target_role": "truncated"}',
                provider="test-provider",
                model="extract-model",
                input_tokens=40,
                output_tokens=9,
                metadata={"estimated_cost_usd": 0.0031, "usage_source": "provider"},
            )

    malformed = MalformedGateway()
    monkeypatch.setattr(discovery_pipeline, "gateway", malformed)

    try:
        result = await discovery_pipeline.complete_discovery(session_id)
    finally:
        _sessions.pop(session_id, None)

    # A reply cut off before it was valid JSON is usually a reply that ran out
    # of room, so it is retried once with more room before the session is
    # failed. Both attempts are billed, and a genuinely malformed provider
    # response still fails.
    assert len(malformed.calls) == 2
    assert malformed.calls[1]["max_tokens"] > malformed.calls[0]["max_tokens"]
    assert "cut off" in malformed.calls[1]["user"]
    assert result["status"] == "error"
    assert result["reason"] == "extraction_parse_failed"
    assert result["tokens_used"] == 98
    assert result["estimated_cost_usd"] == 0.0062
    assert result["ai_usage"]["extraction"]["provider"] == "test-provider"


class _FakeRedisPipeline:
    def __init__(self, redis):
        self.redis = redis
        self.operations = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    def setex(self, key, _ttl, value):
        self.operations.append(("set", key, value))

    def sadd(self, key, value):
        self.operations.append(("sadd", key, value))

    def expire(self, _key, _ttl):
        return None

    async def execute(self):
        for operation, key, value in self.operations:
            if operation == "set":
                self.redis.values[key] = value
            else:
                self.redis.sets.setdefault(key, set()).add(value)


class _FakeRedis:
    def __init__(self):
        self.values = {}
        self.sets = {}

    async def get(self, key):
        return self.values.get(key)

    def pipeline(self, *, transaction):
        # Must not be a transaction. The session, the person's session index
        # and the start-request keys hash to different slots, and the cache is
        # cluster mode, where MULTI/EXEC across slots is refused with
        # CROSSSLOT - so pinning transaction=True here pinned the bug that
        # failed every discovery start in production.
        assert transaction is False
        return _FakeRedisPipeline(self)

    async def smembers(self, key):
        return self.sets.get(key, set())

    async def delete(self, *keys):
        for key in keys:
            self.values.pop(key, None)
            self.sets.pop(key, None)


@pytest.mark.asyncio
async def test_current_discovery_session_is_owner_scoped_and_sanitized(monkeypatch):
    monkeypatch.setattr(discovery_pipeline, "_DISCOVERY_REDIS_URL", "")
    monkeypatch.setattr(discovery_pipeline, "_redis_pool", None)
    session_id = "resume-owned-session"
    foreign_id = "resume-foreign-session"
    _sessions[session_id] = {
        "person_id": "resume-owner",
        "system": "private system prompt",
        "onboarding_answers": {"salary_target": 25},
        "messages": [
            {
                "role": "user",
                "content": discovery_pipeline._DISCOVERY_KICKOFF_MESSAGE,
            },
            {"role": "assistant", "content": "What impact are you proud of?"},
            {"role": "user", "content": "I reduced latency by 40%."},
            {"role": "assistant", "content": "What made that meaningful?"},
        ],
        "turn_count": 2,
        "extraction_ready": False,
        "status": "active",
        "created_at_epoch": 10.0,
        "updated_at_epoch": 50.0,
        "message_results": {
            "stable-request-1": {
                "message_hash": "private",
                "result": {"message": "private replay data"},
                "accepted": True,
            },
            "legacy-request": {
                "message_hash": "legacy-private",
                "result": {"message": "legacy replay data"},
            },
        },
    }
    _sessions[foreign_id] = {
        "person_id": "another-owner",
        "messages": [{"role": "assistant", "content": "Foreign question"}],
        "turn_count": 9,
        "extraction_ready": False,
        "status": "active",
        "created_at_epoch": 30.0,
        "updated_at_epoch": 40.0,
    }
    try:
        state = await discovery_pipeline.get_current_discovery_session(
            "resume-owner",
            session_id_hint=foreign_id,
        )
    finally:
        _sessions.pop(session_id, None)
        _sessions.pop(foreign_id, None)

    assert state["session_id"] == session_id
    assert state["person_id"] == "resume-owner"
    assert state["messages"] == [
        {"role": "assistant", "content": "What impact are you proud of?"},
        {"role": "user", "content": "I reduced latency by 40%."},
        {"role": "assistant", "content": "What made that meaningful?"},
    ]
    assert state["message"] == "What made that meaningful?"
    assert state["completed_request_ids"] == [
        "stable-request-1",
        "legacy-request",
    ]
    assert "system" not in state
    assert "onboarding_answers" not in state
    assert "message_results" not in state


@pytest.mark.asyncio
async def test_current_discovery_session_uses_latest_started_server_state(monkeypatch):
    monkeypatch.setattr(discovery_pipeline, "_DISCOVERY_REDIS_URL", "")
    monkeypatch.setattr(discovery_pipeline, "_redis_pool", None)
    old_id = "resume-old-session"
    newest_id = "resume-newest-session"
    _sessions[old_id] = {
        "person_id": "resume-owner",
        "messages": [{"role": "assistant", "content": "Old question"}],
        "turn_count": 5,
        "extraction_ready": False,
        "status": "active",
        "created_at_epoch": 10.0,
        "updated_at_epoch": 100.0,
    }
    _sessions[newest_id] = {
        "person_id": "resume-owner",
        "messages": [{"role": "assistant", "content": "New question"}],
        "turn_count": 1,
        "extraction_ready": False,
        "status": "active",
        "created_at_epoch": 30.0,
        "updated_at_epoch": 40.0,
    }
    try:
        state = await discovery_pipeline.get_current_discovery_session(
            "resume-owner",
            session_id_hint=old_id,
        )
    finally:
        _sessions.pop(old_id, None)
        _sessions.pop(newest_id, None)

    assert state["session_id"] == newest_id


@pytest.mark.asyncio
async def test_completed_latest_session_does_not_resurrect_older_active(monkeypatch):
    monkeypatch.setattr(discovery_pipeline, "_DISCOVERY_REDIS_URL", "")
    monkeypatch.setattr(discovery_pipeline, "_redis_pool", None)
    old_id = "resume-abandoned-session"
    completed_id = "resume-completed-session"
    _sessions[old_id] = {
        "person_id": "resume-owner",
        "messages": [{"role": "assistant", "content": "Abandoned question"}],
        "turn_count": 5,
        "extraction_ready": False,
        "status": "active",
        "created_at_epoch": 10.0,
        "updated_at_epoch": 100.0,
    }
    _sessions[completed_id] = {
        "person_id": "resume-owner",
        "messages": [{"role": "assistant", "content": "Finished"}],
        "turn_count": MIN_TURNS,
        "extraction_ready": True,
        "status": "completed",
        "created_at_epoch": 30.0,
        "updated_at_epoch": 40.0,
    }
    try:
        state = await discovery_pipeline.get_current_discovery_session(
            "resume-owner",
            session_id_hint=old_id,
        )
    finally:
        _sessions.pop(old_id, None)
        _sessions.pop(completed_id, None)

    assert state is None


@pytest.mark.asyncio
async def test_request_hint_recovers_completed_session_for_lost_voice_response(
    monkeypatch,
):
    monkeypatch.setattr(discovery_pipeline, "_DISCOVERY_REDIS_URL", "")
    monkeypatch.setattr(discovery_pipeline, "_redis_pool", None)
    old_id = "resume-abandoned-session"
    completed_id = "voice-completed-session"
    request_id = "voice-final-answer-request"
    _sessions[old_id] = {
        "person_id": "resume-owner",
        "messages": [{"role": "assistant", "content": "Abandoned question"}],
        "turn_count": 5,
        "extraction_ready": False,
        "status": "active",
        "created_at_epoch": 10.0,
        "updated_at_epoch": 100.0,
    }
    _sessions[completed_id] = {
        "person_id": "resume-owner",
        "messages": [
            {"role": "assistant", "content": "What is your constraint?"},
            {"role": "user", "content": "I need to stay in Pune."},
            {"role": "assistant", "content": "Thanks, I have enough context."},
        ],
        "turn_count": MIN_TURNS,
        "extraction_ready": True,
        "status": "completed",
        "created_at_epoch": 30.0,
        "updated_at_epoch": 40.0,
        "message_results": {
            request_id: {
                "message_hash": "private",
                "result": {
                    "message": "Thanks, I have enough context.",
                    "turn": MIN_TURNS,
                },
                "accepted": True,
            }
        },
    }
    try:
        state = await discovery_pipeline.get_current_discovery_session(
            "resume-owner",
            session_id_hint=old_id,
            request_id_hint=request_id,
        )
    finally:
        _sessions.pop(old_id, None)
        _sessions.pop(completed_id, None)

    assert state["session_id"] == completed_id
    assert state["status"] == "completed"
    assert state["completed_request_ids"] == [request_id]


@pytest.mark.asyncio
async def test_current_discovery_session_recovers_through_redis_index(monkeypatch):
    fake_redis = _FakeRedis()
    monkeypatch.setattr(discovery_pipeline, "_DISCOVERY_REDIS_URL", "redis://shared")
    monkeypatch.setattr(discovery_pipeline, "_redis_pool", fake_redis)
    session_id = "resume-shared-session"
    await discovery_pipeline._set_session(session_id, {
        "person_id": "resume-shared-owner",
        "messages": [{"role": "assistant", "content": "Shared question"}],
        "turn_count": 1,
        "extraction_ready": False,
        "status": "active",
    })
    _sessions.clear()

    try:
        state = await discovery_pipeline.get_current_discovery_session(
            "resume-shared-owner"
        )
    finally:
        _sessions.pop(session_id, None)

    assert state["session_id"] == session_id
    assert state["messages"] == [
        {"role": "assistant", "content": "Shared question"}
    ]


@pytest.mark.asyncio
async def test_recovery_keeps_request_pending_until_acceptance_marker_is_durable(
    monkeypatch,
):
    fake_redis = _FakeRedis()
    monkeypatch.setattr(discovery_pipeline, "_DISCOVERY_REDIS_URL", "redis://shared")
    monkeypatch.setattr(discovery_pipeline, "_redis_pool", fake_redis)
    session_id = "acceptance-repair-session"
    request_id = "acceptance-repair-request"
    await discovery_pipeline._set_session(session_id, {
        "person_id": "acceptance-repair-owner",
        "system": "system",
        "career_dna_summary": "",
        "onboarding_answers": {},
        "messages": [{"role": "assistant", "content": "What changed?"}],
        "turn_count": 1,
        "extraction_ready": False,
        "status": "active",
        "ai_usage": [],
    })

    class CountingGateway:
        calls = 0

        async def generate(self, **_kwargs):
            self.calls += 1
            return AIResponse(
                text="What did you learn from that result?",
                provider="test-provider",
                model="test-model",
                input_tokens=5,
                output_tokens=5,
                metadata={},
            )

    gateway = CountingGateway()
    acceptance_calls = 0

    async def persist_answer(*_args, **_kwargs):
        return "durable-answer-event"

    async def record_acceptance(*_args, **_kwargs):
        nonlocal acceptance_calls
        acceptance_calls += 1
        if acceptance_calls == 1:
            raise discovery_pipeline.DiscoveryAnswerStoredError(
                "acceptance marker unavailable"
            )

    @asynccontextmanager
    async def person_guard(_person_id, **_kwargs):
        yield

    monkeypatch.setattr(discovery_pipeline, "gateway", gateway)
    monkeypatch.setattr(
        discovery_pipeline,
        "_persist_discovery_answer",
        persist_answer,
    )
    monkeypatch.setattr(
        discovery_pipeline,
        "_record_discovery_answer_accepted",
        record_acceptance,
    )
    monkeypatch.setattr(
        discovery_pipeline.semantic_memory,
        "person_ingestion_guard",
        person_guard,
    )

    try:
        with pytest.raises(discovery_pipeline.DiscoveryAnswerStoredError):
            await send_message(
                session_id,
                "I reduced deployment time by 40%.",
                request_id=request_id,
            )

        cached_session = await discovery_pipeline._get_session(session_id)
        cached_entry = cached_session["message_results"][request_id]
        assert cached_entry["accepted"] is False
        assert "accepted_interactions" not in cached_session
        pending_state = discovery_pipeline._public_session_state(
            session_id,
            cached_session,
        )
        assert pending_state["completed_request_ids"] == []

        _sessions.clear()  # Recovery lands on another worker.
        recovered_state = await discovery_pipeline.get_current_discovery_session(
            "acceptance-repair-owner"
        )
        assert recovered_state["completed_request_ids"] == [request_id]

        replay = await send_message(
            session_id,
            "I reduced deployment time by 40%.",
            request_id=request_id,
        )
        repaired_state = await discovery_pipeline.get_current_discovery_session(
            "acceptance-repair-owner"
        )
    finally:
        _sessions.pop(session_id, None)
        discovery_pipeline._message_tasks.pop((session_id, request_id), None)

    assert replay["turn"] == 2
    assert gateway.calls == 1
    assert acceptance_calls == 3
    assert repaired_state["completed_request_ids"] == [request_id]


@pytest.mark.asyncio
async def test_request_id_replays_across_worker_cache_loss(monkeypatch):
    fake_redis = _FakeRedis()
    monkeypatch.setattr(discovery_pipeline, "_DISCOVERY_REDIS_URL", "redis://shared")
    monkeypatch.setattr(discovery_pipeline, "_redis_pool", fake_redis)

    class CountingGateway:
        calls = 0

        async def generate(self, **_kwargs):
            self.calls += 1
            return AIResponse(
                text="What measurable result are you proudest of?",
                provider="test-provider",
                model="test-model",
                input_tokens=10,
                output_tokens=8,
                metadata={},
            )

    gateway = CountingGateway()
    monkeypatch.setattr(discovery_pipeline, "gateway", gateway)
    session_id = "shared-session"
    await discovery_pipeline._set_session(session_id, {
        "person_id": "shared-person",
        "system": "system",
        "messages": [{"role": "assistant", "content": "First question?"}],
        "turn_count": 1,
        "extraction_ready": False,
        "status": "active",
        "ai_usage": [],
    })

    first = await send_message(
        session_id,
        "I reduced latency by 40%.",
        request_id="request-1234",
    )
    _sessions.clear()  # Simulate the retry landing on a fresh ECS worker.
    second = await send_message(
        session_id,
        "I reduced latency by 40%.",
        request_id="request-1234",
    )

    assert second == first
    assert second["turn"] == 2
    assert gateway.calls == 1
    restored = await discovery_pipeline._get_session(session_id)
    assert restored["turn_count"] == 2
    assert len(restored["messages"]) == 3


@pytest.mark.asyncio
async def test_redo_invalidates_cached_completion_extraction(monkeypatch):
    session_id = "redo-stale-extraction"
    _sessions[session_id] = {
        "person_id": "redo-person",
        "system": "system",
        "messages": [
            {"role": "assistant", "content": "First?"},
            {"role": "user", "content": "Old answer"},
            {"role": "assistant", "content": "Second?"},
            {"role": "user", "content": "Changed later"},
            {"role": "assistant", "content": "Third?"},
        ],
        "turn_count": MIN_TURNS,
        "extraction_ready": True,
        "status": "ready_to_complete",
        "ai_usage": [],
        "completion_extraction": {"goals": {"target_role": "Old role"}},
        "completion_extraction_usage": {"total_tokens": 10},
        "last_completion_error": {"reason": "graph unavailable"},
        "message_results": {"old-request": {"result": {"turn": MIN_TURNS}}},
    }
    try:
        result = await discovery_pipeline.redo_last_question(
            session_id,
            request_id="redo-request-1234",
        )
        session = _sessions[session_id]
        assert result["message"] == "Second?"
        assert session["status"] == "active"
        assert "completion_extraction" not in session
        assert "completion_extraction_usage" not in session
        assert "last_completion_error" not in session
        assert "message_results" not in session
        message_count = len(session["messages"])
        replay = await discovery_pipeline.redo_last_question(
            session_id,
            request_id="redo-request-1234",
        )
        assert replay == result
        assert len(_sessions[session_id]["messages"]) == message_count
    finally:
        _sessions.pop(session_id, None)


@pytest.mark.asyncio
async def test_discovery_live_neo4j_round_trip_preserves_provenance(monkeypatch):
    if os.environ.get("RUN_NEO4J_INTEGRATION_TESTS") != "1":
        pytest.skip("Set RUN_NEO4J_INTEGRATION_TESTS=1 to run live Neo4j discovery")

    from career_dna_service.graph.neo4j_client import close_driver, run_write
    from career_dna_service.graph.queries.profile import get_full_profile

    person_id = f"discovery-integration-{uuid.uuid4().hex}"
    payload = _grounded({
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
    })

    try:
        await _write_discovery_to_graph(
            person_id,
            payload,
            "integration-session",
            accepted_interactions=_accepted_interactions(),
        )
        await _write_discovery_to_graph(
            person_id,
            payload,
            "integration-session",
            accepted_interactions=_accepted_interactions(),
        )
        profile = await get_full_profile(person_id)

        assert len(profile["goals"]) == 1
        assert profile["goals"][0]["target_companies"] == ["Climate Works"]
        assert profile["goals"][0]["source"] == "discovery_chat"
        assert profile["goals"][0]["assertion_status"] == (
            "grounded_ai_extracted"
        )
        assert profile["goals"][0]["source_interaction_ids"] == [
            TEST_SOURCE_INTERACTION_ID
        ]
        assert profile["goals"][0]["evidence_json"]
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

        replacement = _grounded({
            "goals": {"target_role": "Principal Platform Engineer"},
            "motivators": {"primary": ["technical autonomy"]},
            "confidence": 0.93,
        })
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
                accepted_interactions=_accepted_interactions(),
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
            accepted_interactions=_accepted_interactions(),
        )
        merged = await get_full_profile(person_id)

        assert len(merged["goals"]) == 1
        assert merged["goals"][0]["target_role"] == "Principal Platform Engineer"
        assert merged["goals"][0]["target_companies"] is None
        assert merged["goals"][0]["source"] == "discovery_chat"
        assert merged["goals"][0]["session_id"] == "replacement-session"
        assert merged["goals"][0]["confidence"] == 0.93
        assert len(merged["motivators"]) == 1
        assert merged["motivators"][0]["primary_drivers"] == [
            "technical autonomy"
        ]
        assert merged["motivators"][0]["drains"] is None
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
            "I am proudest when a platform change removes toil for several teams.",
            "The strongest evidence is a migration I led across four services.",
        ]

        last_response = None
        for answer in answers:
            last_response = await send_message(sid, answer)
            assert last_response["turn"] <= MAX_TURNS
            # can_complete should be true once we've hit MIN_TURNS
            if last_response["turn"] >= MIN_TURNS:
                assert last_response["can_complete"] is True

        assert last_response is not None
        # Opening plus seven answered questions reaches the enforced minimum.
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
            "A difficult launch taught me to make trade-offs explicit before committing.",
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


@pytest.mark.asyncio
async def test_completion_treats_null_optional_facts_as_omitted(monkeypatch):
    """A nulled optional fact must not fail an otherwise grounded extraction.

    The extraction prompt offers null as a way to say "this fact is absent", so
    a provider that nulls the facts it did not find must still complete on the
    facts it did find.
    """
    extraction_payload = {
        "goals": {
            "target_role": "Staff Engineer",
            "target_industries": None,
            "target_companies": None,
        },
        "work_style": None,
        "risk_tolerance": None,
        "hidden_strengths": None,
        "defining_story": "I learned to lead through a difficult migration.",
        "evidence": {
            "goals.target_role": {
                "source_interaction_id": TEST_SOURCE_INTERACTION_ID,
                "quote": "Staff Engineer",
            },
            "defining_story": {
                "source_interaction_id": TEST_SOURCE_INTERACTION_ID,
                "quote": "I learned to lead through a difficult migration.",
            },
        },
        "confidence": 0.72,
    }

    result, graph_batches = await _complete_with_extraction_payload(
        monkeypatch,
        extraction_payload,
    )

    assert result["status"] == "completed"
    assert result["extracted"]["goals"]["target_role"] == "Staff Engineer"
    assert (
        result["extracted"]["defining_story"]
        == "I learned to lead through a difficult migration."
    )
    # A null is an absent fact, never a stored one.
    assert "target_industries" not in result["extracted"]["goals"]
    assert "target_companies" not in result["extracted"]["goals"]
    assert "work_style" not in result["extracted"]
    assert "risk_tolerance" not in result["extracted"]
    assert "hidden_strengths" not in result["extracted"]

    writes = [
        (query, params or {})
        for statements in graph_batches
        for query, params in statements
    ]
    by_label = {
        label: params["properties"]
        for query, params in writes
        for label in ("Goal", "WorkStyle", "DefiningStory")
        if f":{label}" in query
    }
    assert by_label["Goal"]["target_role"] == "Staff Engineer"
    assert "target_industries" not in by_label["Goal"]
    assert "WorkStyle" not in by_label


def test_null_object_discards_its_orphaned_evidence():
    """Evidence under a nulled object cannot survive as an unmatched path."""
    accepted = _accepted_interactions()
    candidate = {
        "goals": None,
        "defining_story": "I learned to lead through a difficult migration.",
        "evidence": {
            "goals.target_role": {
                "source_interaction_id": TEST_SOURCE_INTERACTION_ID,
                "quote": "Staff Engineer",
            },
            "defining_story": {
                "source_interaction_id": TEST_SOURCE_INTERACTION_ID,
                "quote": "I learned to lead through a difficult migration.",
            },
        },
    }

    validated, has_supported_facts = (
        discovery_pipeline._admit_supported_discovery_facts_for_completion(
            candidate,
            accepted,
        )
    )

    assert has_supported_facts is True
    assert "goals" not in validated
    assert set(validated["evidence"]) == {"defining_story"}
    # The graph boundary revalidates independently and must agree.
    assert discovery_pipeline._validate_grounded_discovery_extraction(
        validated,
        accepted,
    ) == validated


@pytest.mark.parametrize(
    "candidate,expected_error",
    [
        pytest.param(
            {"goals": {"target_industries": ["fintech", None]}, "evidence": {}},
            "goals.target_industries must contain only non-empty strings",
            id="null_inside_a_list_is_a_malformed_list",
        ),
        pytest.param(
            {"defining_story": "a story", "evidence": None},
            "evidence must be a JSON object",
            id="null_evidence_keeps_its_own_message",
        ),
        pytest.param(
            {"goals": {"target_role": None}, "risk_tolerance": None},
            "Discovery extraction must contain at least one career "
            "intelligence field",
            id="an_all_null_extraction_still_fails",
        ),
    ],
)
def test_null_handling_does_not_weaken_strict_validation(candidate, expected_error):
    with pytest.raises(
        discovery_pipeline.ProviderResponseError,
        match=re.escape(expected_error),
    ):
        discovery_pipeline._admit_supported_discovery_facts_for_completion(
            candidate,
            _accepted_interactions(),
        )


def test_null_drop_preserves_the_nullable_integer_kind():
    """``integer or null`` stores null, so it must not be dropped as absent."""
    accepted = _accepted_interactions()
    candidate = {
        "goals": {"target_role": "Staff Engineer", "salary_floor_inr": None},
        "evidence": {
            "goals.target_role": {
                "source_interaction_id": TEST_SOURCE_INTERACTION_ID,
                "quote": "Staff Engineer",
            },
        },
    }

    validated, has_supported_facts = (
        discovery_pipeline._admit_supported_discovery_facts_for_completion(
            candidate,
            accepted,
        )
    )

    assert has_supported_facts is True
    assert validated["goals"]["salary_floor_inr"] is None


def _plan_profile(*, roles: int, sections: tuple[str, ...] = (), gaps_filled=()):
    profile = {
        "roles": [
            {"title": f"Engineer {index}", "company": f"Company {index}"}
            for index in range(roles)
        ],
    }
    for section in sections:
        profile[section] = [{"name": f"{section} item"}]
    for field in gaps_filled:
        profile[field] = {"filled": "yes"} if field != "hidden_strengths" else ["x"]
    return profile


def test_interview_plan_asks_three_questions_per_role_and_section():
    plan = discovery_pipeline._interview_plan_from_profile(
        _plan_profile(roles=2, sections=("education", "skills"))
    )

    role_targets = [t for t in plan["targets"] if t["kind"] == "role"]
    section_targets = [t for t in plan["targets"] if t["kind"] == "section"]
    assert len(plan["roles"]) == 2
    assert len(role_targets) == 2 * discovery_pipeline._QUESTIONS_PER_ROLE
    assert len(section_targets) == 2 * discovery_pipeline._QUESTIONS_PER_SECTION
    # Every role is covered by name, most recent first.
    assert role_targets[0]["focus"] == "Engineer 0 at Company 0"
    assert plan["planned_questions"] == (
        discovery_pipeline._WARM_UP_TURNS + len(plan["targets"])
    )
    assert plan["planned_questions"] > discovery_pipeline.MAX_TURNS


def test_interview_plan_never_exceeds_the_onboarding_ceiling():
    plan = discovery_pipeline._interview_plan_from_profile(
        _plan_profile(
            roles=9,
            sections=("education", "skills", "certifications", "achievements"),
        )
    )

    assert plan["planned_questions"] <= discovery_pipeline.MAX_PLANNED_TURNS
    # A long resume is trimmed from the oldest role, never from the newest.
    assert plan["roles"][0] == "Engineer 0 at Company 0"
    assert len(plan["roles"]) < 9


def test_interview_plan_spends_role_questions_on_positions_not_projects():
    profile = {
        "roles": [
            {
                "title": "Scrum Master AI Agent", "company": "Acme",
                "entry_kind": "project", "is_current": True,
            },
            {
                "title": "Principal Engineer", "company": "Acme",
                "entry_kind": "employment", "is_current": True,
            },
            {
                "title": "Software Engineer", "company": "Beta",
                "entry_kind": "employment", "start_date": "2018-01",
                "end_date": "2020-01",
            },
        ],
    }

    plan = discovery_pipeline._interview_plan_from_profile(profile)

    assert plan["roles"] == [
        "Principal Engineer at Acme", "Software Engineer at Beta",
    ]
    assert all("Scrum Master" not in target.get("focus", "") for target in plan["targets"])


def test_interview_plan_aims_questions_at_unfilled_career_dna_fields():
    plan = discovery_pipeline._interview_plan_from_profile(
        _plan_profile(roles=1, gaps_filled=("goals", "motivators"))
    )

    assert "career goals and target role" not in plan["gaps"]
    assert "what energises them and what drains them" not in plan["gaps"]
    assert "appetite for risk" in plan["gaps"]
    # Each planned question names a gap, cycling so one cannot absorb them all.
    assert all(target["gap"] for target in plan["targets"])


def test_interview_plan_without_a_resume_keeps_the_previous_ceiling():
    plan = discovery_pipeline._interview_plan_from_profile({})

    # Nothing to cover, but the two required questions still open and close it.
    assert [target["kind"] for target in plan["targets"]] == ["goal", "compensation"]
    assert plan["planned_questions"] == discovery_pipeline.MAX_TURNS


def test_deep_dive_turn_names_its_coverage_target():
    plan = discovery_pipeline._interview_plan_from_profile(
        _plan_profile(roles=1, sections=("education",))
    )
    first_deep_turn = discovery_pipeline._WARM_UP_TURNS + 1

    # The target role is asked first; the resume coverage starts on the next turn.
    goal_instruction = discovery_pipeline._turn_instruction(first_deep_turn, plan)
    assert "role or kind of work" in goal_instruction
    instruction = discovery_pipeline._turn_instruction(first_deep_turn + 1, plan)

    assert "COVERAGE TARGET FOR THIS TURN" in instruction
    assert "Engineer 0 at Company 0" in instruction
    # Coverage is unfinished, so the model must not be told it may wrap up.
    assert "Do not emit JSON or the extraction-ready marker yet." in instruction


def test_plan_context_lists_every_role_and_section_to_cover():
    plan = discovery_pipeline._interview_plan_from_profile(
        _plan_profile(roles=2, sections=("skills",))
    )

    context = discovery_pipeline._plan_context(plan)

    assert "exp-0: Engineer 0 at Company 0" in context
    assert "exp-1: Engineer 1 at Company 1" in context
    assert "skills and how they were built" in context
    assert str(plan["planned_questions"]) in context


def test_interview_plan_gives_up_sections_before_it_gives_up_jobs():
    plan = discovery_pipeline._interview_plan_from_profile(
        _plan_profile(
            roles=9,
            sections=("education", "skills", "certifications", "achievements"),
        )
    )

    # A long resume must still cover most of the person's actual jobs; the two
    # required questions hold two of the slots.
    assert len(plan["roles"]) >= 5
    assert len(plan["sections"]) == 1
    assert plan["planned_questions"] <= discovery_pipeline.MAX_PLANNED_TURNS


@pytest.mark.asyncio
async def test_plan_falls_back_to_caller_supplied_resume_sections(monkeypatch):
    """A resume still landing must not produce an unshaped interview.

    The signup UI has always posted the resume's roles. Nothing on the server
    declared the field, so Pydantic dropped it and a person whose graph roles
    had not been written yet got the flat generic interview.
    """
    async def empty_profile(_person_id):
        return {}

    from career_dna_service.graph.queries import profile as profile_queries

    monkeypatch.setattr(profile_queries, "get_full_profile", empty_profile)

    plan = await discovery_pipeline._load_interview_plan(
        PERSON_ID,
        ["Staff Engineer @ Swiggy", "Engineer @ Zoho"],
    )

    assert plan["roles"] == ["Staff Engineer @ Swiggy", "Engineer @ Zoho"]
    role_targets = [t for t in plan["targets"] if t["kind"] == "role"]
    assert len(role_targets) == 2 * discovery_pipeline._QUESTIONS_PER_ROLE
    assert plan["planned_questions"] == (
        discovery_pipeline._WARM_UP_TURNS + len(plan["targets"])
    )


@pytest.mark.asyncio
async def test_project_only_partial_graph_does_not_discard_resume_positions(monkeypatch):
    """A partial ingest may expose a project before its position is written.

    The project is not a reason to throw away the caller's already filtered
    position labels; doing so reverts the interview to generic questions.
    """
    async def project_only_profile(_person_id):
        return {
            "roles": [
                {
                    "title": "Scrum Master AI Agent",
                    "entry_kind": "project",
                    "is_current": True,
                }
            ]
        }

    from career_dna_service.graph.queries import profile as profile_queries

    monkeypatch.setattr(profile_queries, "get_full_profile", project_only_profile)

    plan = await discovery_pipeline._load_interview_plan(
        PERSON_ID,
        ["Staff Engineer @ Acme"],
    )

    assert plan["roles"] == ["Staff Engineer @ Acme"]
    assert all(
        "Scrum Master AI Agent" not in target.get("focus", "")
        for target in plan["targets"]
    )


def test_extraction_budget_grows_with_the_interview():
    """A resume-shaped interview must not be summarised into a truncated reply."""
    short = discovery_pipeline._extraction_token_budget({str(i): {} for i in range(7)})
    long_ = discovery_pipeline._extraction_token_budget({str(i): {} for i in range(23)})
    retry = discovery_pipeline._extraction_token_budget(
        {str(i): {} for i in range(23)}, attempt=1
    )

    assert long_ > short > 0
    # The flat 2048 that shipped was set for a twelve-turn interview and cut a
    # twenty-four-turn extraction off mid-JSON.
    assert long_ > 2048
    assert retry > long_
    assert retry <= discovery_pipeline._EXTRACTION_TOKENS_CEILING
    assert discovery_pipeline._extraction_token_budget(None) >= 2048


def test_one_unsupported_list_member_does_not_discard_the_rest():
    """A single paraphrased motivator must not throw away the whole list."""
    accepted = {
        "int-1": {
            "turn_index": 1,
            "question": "What energises you?",
            "message": (
                "What gives me energy is mentoring junior engineers and solving "
                "hard architecture problems. What drains me is status meetings."
            ),
        }
    }
    payload = {
        "motivators": {
            "primary": [
                "mentoring junior engineers",      # verbatim - keep
                "a deep sense of craft",           # invented  - drop
                "solving hard architecture problems",  # verbatim - keep
            ],
        },
        "evidence": {
            "motivators.primary[0]": {
                "source_interaction_id": "int-1",
                "quote": "mentoring junior engineers",
            },
            "motivators.primary[1]": {
                "source_interaction_id": "int-1",
                "quote": "mentoring junior engineers",
            },
            "motivators.primary[2]": {
                "source_interaction_id": "int-1",
                "quote": "solving hard architecture problems",
            },
        },
    }

    kept, supported = discovery_pipeline._admit_supported_discovery_facts_for_completion(
        payload, accepted
    )

    assert supported is True
    assert kept["motivators"]["primary"] == [
        "mentoring junior engineers",
        "solving hard architecture problems",
    ]
    # Evidence is renumbered onto the surviving positions, so the strict
    # validator still sees exactly one entry per remaining fact.
    ev = kept["evidence"]
    assert set(ev) == {"motivators.primary[0]", "motivators.primary[1]"}
    assert ev["motivators.primary[1]"]["quote"] == "solving hard architecture problems"
    discovery_pipeline._validate_grounded_discovery_extraction(kept, accepted)


def test_a_list_with_no_supported_member_is_still_dropped():
    accepted = {
        "int-1": {
            "turn_index": 1,
            "question": "q",
            "message": "I want to be a Head of Engineering eventually.",
        }
    }
    payload = {
        "goals": {"target_role": "Head of Engineering"},
        "hidden_strengths": ["invented strength"],
        "evidence": {
            "goals.target_role": {
                "source_interaction_id": "int-1",
                "quote": "Head of Engineering",
            },
            "hidden_strengths[0]": {
                "source_interaction_id": "int-1",
                "quote": "nowhere in the answer",
            },
        },
    }

    kept, supported = discovery_pipeline._admit_supported_discovery_facts_for_completion(
        payload, accepted
    )

    assert "hidden_strengths" not in kept
    assert not any(k.startswith("hidden_strengths") for k in kept["evidence"])


# ── Required questions: the target role first, pay last ──────────────────────


def test_interview_plan_opens_with_the_target_role_when_none_is_stated():
    plan = discovery_pipeline._interview_plan_from_profile(_plan_profile(roles=1))

    assert plan["targets"][0]["kind"] == "goal"
    assert plan["targets"][0]["gap"] == "career goals and target role"
    assert plan["targets"][1]["kind"] == "role"


@pytest.mark.parametrize(
    "goal",
    [{"target_role": "Head of Platform"}, {"direction_status": "undecided"}],
)
def test_a_stated_or_declined_target_role_is_not_asked_again(goal):
    plan = discovery_pipeline._interview_plan_from_profile(
        {**_plan_profile(roles=1), "goals": [goal]}
    )

    assert all(target["kind"] != "goal" for target in plan["targets"])


def test_interview_plan_closes_with_pay_unless_the_profile_has_it():
    asked = discovery_pipeline._interview_plan_from_profile(_plan_profile(roles=1))
    known = discovery_pipeline._interview_plan_from_profile(
        {**_plan_profile(roles=1), "salary_expectation": {"current_lpa": 18}}
    )

    assert asked["targets"][-1]["kind"] == "compensation"
    assert all(target["kind"] != "compensation" for target in known["targets"])
    # The required question takes one planned turn of its own.
    assert len(asked["targets"]) == len(known["targets"]) + 1


def test_required_turns_are_instructed_validated_and_backed_by_a_fallback():
    plan = discovery_pipeline._interview_plan_from_profile(_plan_profile(roles=1))
    goal_turn = discovery_pipeline._WARM_UP_TURNS + 1
    pay_turn = discovery_pipeline._WARM_UP_TURNS + len(plan["targets"])

    assert "on what timeline" in discovery_pipeline._turn_instruction(goal_turn, plan)
    assert "figures in lakhs" in discovery_pipeline._turn_instruction(pay_turn, plan)

    # A direction question names no resume line, and must not be replaced for it.
    question = "Which kind of role do you want to move into next?"
    common = dict(
        phase="deep_dive",
        canonical_summary="Current: Engineer 0 at Company 0",
        onboarding_answers={"company": "Company 0"},
    )
    assert not discovery_pipeline._message_matches_stage(question, **common)
    assert discovery_pipeline._message_matches_stage(
        question, target={"kind": "goal"}, **common
    )

    fallback = discovery_pipeline._stage_fallback_message(
        turn=pay_turn, target={"kind": "compensation"}, **common
    )
    assert "what do you earn now" in fallback
    assert "joined Company 0" in fallback
    assert fallback.count("?") == 1


def test_plan_context_names_the_required_questions():
    plan = discovery_pipeline._interview_plan_from_profile(_plan_profile(roles=1))

    context = discovery_pipeline._plan_context(plan)

    assert "required, asked first: the role they want next" in context
    assert "required, asked last: what they earn now" in context


def test_extraction_accepts_direction_status_and_compensation():
    grounded = _grounded({
        "goals": {"target_role": "Product Lead", "direction_status": "decided"},
        "compensation": {"current_lpa": 18, "current_role_start_lpa": 12},
        "confidence": 0.9,
    })

    validated = discovery_pipeline._validate_discovery_extraction(grounded)

    assert validated["goals"]["direction_status"] == "decided"
    assert validated["compensation"] == {"current_lpa": 18, "current_role_start_lpa": 12}
    assert set(grounded["evidence"]) >= {
        "goals.direction_status",
        "compensation.current_lpa",
        "compensation.current_role_start_lpa",
    }


@pytest.mark.asyncio
async def test_completion_projects_pay_and_direction_from_quoted_answers(monkeypatch):
    """The two new facts travel the same grounded path as every other one."""
    session_id = "grounded-pay-and-direction"
    source_id = "accepted-pay-answer"
    raw_answer = (
        "I want to move into a Staff Engineer role. I earn about 18 lakhs now "
        "and started on 12 lakhs when I joined Northstar."
    )
    raw_content = {
        "question": "What next, and what do you earn?",
        "message": raw_answer,
        "turn_index": 3,
        "profile_eligible": False,
        "resume_eligible": False,
    }
    ledger_events = [
        {
            "id": source_id,
            "turn_type": "discovery_answer",
            "source": "user",
            "content": raw_content,
        },
        {
            "id": "accepted-pay-marker",
            "turn_type": "discovery_answer_accepted",
            "source": "user",
            "content": {
                **raw_content,
                "source_interaction_id": source_id,
                "coaching_eligible": True,
            },
        },
    ]
    extraction_payload = {
        "goals": {"target_role": "Staff Engineer", "direction_status": "decided"},
        "compensation": {"current_lpa": 18, "current_role_start_lpa": 12},
        "evidence": {
            "goals.target_role": {
                "source_interaction_id": source_id, "quote": "Staff Engineer",
            },
            "goals.direction_status": {
                "source_interaction_id": source_id, "quote": "want to move into",
            },
            "compensation.current_lpa": {
                "source_interaction_id": source_id, "quote": "18 lakhs now",
            },
            "compensation.current_role_start_lpa": {
                "source_interaction_id": source_id, "quote": "started on 12 lakhs",
            },
        },
        "confidence": 0.9,
    }

    async def load_ledger(_person_id, _session_id, *, limit):
        return ledger_events

    class GroundedGateway:
        async def generate(self, **kwargs):
            return AIResponse(
                text=json.dumps(extraction_payload),
                provider="test-provider",
                model="extract-model",
            )

    graph_batches = []

    async def capture_graph_write(statements):
        graph_batches.append(statements)

    monkeypatch.setattr(
        discovery_pipeline.episodic_memory, "get_session_events", load_ledger,
    )
    monkeypatch.setattr(discovery_pipeline, "gateway", GroundedGateway())
    monkeypatch.setattr(discovery_pipeline, "run_write_batch", capture_graph_write)
    _sessions[session_id] = {
        "person_id": PERSON_ID,
        "system": "system",
        "messages": [],
        "turn_count": MIN_TURNS,
        "extraction_ready": True,
        "status": "active",
        "ai_usage": [],
    }

    try:
        result = await discovery_pipeline.complete_discovery(session_id)

        assert result["status"] == "completed"
        statements = graph_batches[0]
        nodes = {
            label: params["properties"]
            for query, params in statements
            for label in ("Goal", "Compensation")
            if f":{label}" in query
        }
        assert nodes["Goal"]["direction_status"] == "decided"
        assert nodes["Compensation"]["current_lpa"] == 18
        assert nodes["Compensation"]["current_role_start_lpa"] == 12
        assert nodes["Compensation"]["source_interaction_ids"] == [source_id]
        assert set(json.loads(nodes["Compensation"]["evidence_json"])) == {
            "compensation.current_lpa",
            "compensation.current_role_start_lpa",
        }
        # A rerun clears the previous projection of pay along with the rest.
        assert "'Compensation' IN labels(node)" in statements[0][0]
    finally:
        _sessions.pop(session_id, None)


# ── Completion handoff: the 95% stall ─────────────────────────────────────────
#
# Building the Career DNA can outrun the CloudFront origin read timeout on a
# perfectly healthy provider. When it does, the edge returns a bodyless 504,
# the browser loses the session and the progress bar stops where it was. The
# request is bounded; the work is not.


def _completion_session(session_id):
    _sessions[session_id] = {
        "person_id": PERSON_ID,
        "system": "system",
        "messages": [{"role": "user", "content": TEST_SOURCE_ANSWER}],
        "turn_count": MIN_TURNS,
        "extraction_ready": True,
        "status": "active",
        "ai_usage": [],
    }


def _career_main_with_budget(monkeypatch, budget_seconds):
    """career_dna_service.main with auth stubbed and a tiny completion budget."""
    import dataclasses

    import career_dna_service.main as career_main

    async def allow(*_args, **_kwargs):
        return None

    monkeypatch.setattr(career_main, "authorize_person", allow)
    monkeypatch.setattr(career_main, "_require_graph_person_active", allow)
    monkeypatch.setattr(career_main, "_require_active_person", allow)
    monkeypatch.setattr(
        career_main,
        "app_settings",
        dataclasses.replace(
            career_main.app_settings,
            discovery_completion_budget_seconds=budget_seconds,
        ),
    )
    return career_main


@pytest.mark.asyncio
async def test_slow_completion_answers_in_progress_and_finishes_in_background(
    monkeypatch,
):
    session_id = "completion-over-budget"
    career_main = _career_main_with_budget(monkeypatch, 0.05)
    release = asyncio.Event()

    class SlowGateway:
        calls = 0

        async def generate(self, **kwargs):
            self.calls += 1
            await release.wait()
            return AIResponse(
                text=json.dumps(_grounded({
                    "goals": {"target_role": "Staff Engineer"},
                    "confidence": 0.9,
                })),
                provider="test-provider",
                model="extract-model",
            )

    gateway_double = SlowGateway()
    graph_batches = []

    async def fake_batch(statements):
        graph_batches.append(statements)

    monkeypatch.setattr(discovery_pipeline, "gateway", gateway_double)
    monkeypatch.setattr(discovery_pipeline, "run_write_batch", fake_batch)
    _completion_session(session_id)

    try:
        response = await career_main.discovery_complete(session_id)

        assert response.status_code == 202
        assert json.loads(response.body) == {
            "status": "in_progress",
            "session_id": session_id,
            "poll": f"/career-dna/discovery/{session_id}/status",
        }

        pending = await discovery_pipeline.get_session_status(session_id)
        assert pending["completion_state"] == "in_progress"
        assert pending["completion_error_reason"] is None

        # The extraction the caller stopped waiting for is still running.
        release.set()
        result = await discovery_pipeline.complete_discovery(session_id)

        assert result["status"] == "completed"
        assert gateway_double.calls == 1
        assert len(graph_batches) == 1

        finished = await discovery_pipeline.get_session_status(session_id)
        assert finished["completion_state"] == "completed"
        assert finished["completion_error_reason"] is None
        # Every field the voice flow already reads is still there.
        assert finished["status"] == "completed"
        assert finished["can_complete"] is True
        assert finished["session_id"] == session_id
    finally:
        release.set()
        _sessions.pop(session_id, None)


@pytest.mark.asyncio
async def test_completed_session_is_still_readable_after_it_stops_being_resumable(
    monkeypatch,
):
    session_id = "completion-readable-after-finish"
    career_main = _career_main_with_budget(monkeypatch, 30.0)

    class ReadyGateway:
        async def generate(self, **kwargs):
            return AIResponse(
                text=json.dumps(_grounded({
                    "goals": {"target_role": "Staff Engineer"},
                    "confidence": 0.9,
                })),
                provider="test-provider",
                model="extract-model",
            )

    async def fake_batch(_statements):
        return None

    monkeypatch.setattr(discovery_pipeline, "gateway", ReadyGateway())
    monkeypatch.setattr(discovery_pipeline, "run_write_batch", fake_batch)
    _completion_session(session_id)

    try:
        result = await career_main.discovery_complete(session_id)
        assert result["status"] == "completed"

        # A completed session has left the resumable set, so recovery reports
        # no active session. Asking about the session directly still answers.
        assert (
            _sessions[session_id]["status"]
            not in discovery_pipeline._RESUMABLE_DISCOVERY_STATUSES
        )
        status = await career_main.discovery_status(session_id)
        assert status["completion_state"] == "completed"
        assert status["completion_error_reason"] is None
    finally:
        _sessions.pop(session_id, None)


@pytest.mark.asyncio
async def test_extraction_provider_timeout_becomes_a_recorded_failure(monkeypatch):
    session_id = "completion-provider-timeout"

    class TimingOutGateway:
        calls = 0

        async def generate(self, **kwargs):
            self.calls += 1
            raise asyncio.TimeoutError("provider deadline exceeded")

    gateway_double = TimingOutGateway()
    graph_batches = []

    async def fake_batch(statements):
        graph_batches.append(statements)

    monkeypatch.setattr(discovery_pipeline, "gateway", gateway_double)
    monkeypatch.setattr(discovery_pipeline, "run_write_batch", fake_batch)
    _completion_session(session_id)

    try:
        result = await discovery_pipeline.complete_discovery(session_id)

        # Structured and retryable, not an exception escaping the pipeline.
        assert result["status"] == "error"
        assert result["reason"] == "extraction_provider_timeout"
        assert result["session_id"] == session_id
        assert result["raw"] == ""
        assert gateway_double.calls == 1
        assert graph_batches == []

        status = await discovery_pipeline.get_session_status(session_id)
        assert status["completion_state"] == "failed"
        assert status["completion_error_reason"] == "extraction_provider_timeout"
        assert status["status"] == "ready_to_complete"
    finally:
        _sessions.pop(session_id, None)


@pytest.mark.asyncio
async def test_failed_completion_surfaces_as_a_retryable_502(monkeypatch):
    session_id = "completion-timeout-endpoint"
    career_main = _career_main_with_budget(monkeypatch, 30.0)

    class TimingOutGateway:
        async def generate(self, **kwargs):
            raise asyncio.TimeoutError("provider deadline exceeded")

    async def fake_batch(_statements):
        return None

    monkeypatch.setattr(discovery_pipeline, "gateway", TimingOutGateway())
    monkeypatch.setattr(discovery_pipeline, "run_write_batch", fake_batch)
    _completion_session(session_id)

    try:
        with pytest.raises(career_main.HTTPException) as error:
            await career_main.discovery_complete(session_id)

        assert error.value.status_code == 502
        assert error.value.detail["error"] == "discovery_extraction_failed"
        assert error.value.detail["reason"] == "extraction_provider_timeout"
        assert error.value.detail["retryable"] is True
    finally:
        _sessions.pop(session_id, None)


@pytest.mark.asyncio
async def test_graph_write_failure_is_recorded_without_leaking_provider_text(
    monkeypatch,
):
    session_id = "completion-graph-failure"

    class ReadyGateway:
        async def generate(self, **kwargs):
            return AIResponse(
                text=json.dumps(_grounded({
                    "goals": {"target_role": "Staff Engineer"},
                    "confidence": 0.9,
                })),
                provider="test-provider",
                model="extract-model",
            )

    async def failing_batch(_statements):
        raise RuntimeError("neo4j says no: secret-ish detail")

    monkeypatch.setattr(discovery_pipeline, "gateway", ReadyGateway())
    monkeypatch.setattr(discovery_pipeline, "run_write_batch", failing_batch)
    _completion_session(session_id)

    try:
        with pytest.raises(RuntimeError):
            await discovery_pipeline.complete_discovery(session_id)

        status = await discovery_pipeline.get_session_status(session_id)
        assert status["completion_state"] == "failed"
        assert status["completion_error_reason"] == "completion_failed"
        assert "neo4j" not in json.dumps(status)
    finally:
        _sessions.pop(session_id, None)


@pytest.mark.asyncio
async def test_too_few_turns_is_not_recorded_as_a_failed_completion(monkeypatch):
    session_id = "completion-too-early"
    _sessions[session_id] = {
        "person_id": PERSON_ID,
        "system": "system",
        "messages": [{"role": "user", "content": "answer"}],
        "turn_count": 1,
        "extraction_ready": False,
        "status": "active",
        "ai_usage": [],
    }

    try:
        with pytest.raises(ValueError, match="Too few turns"):
            await discovery_pipeline.complete_discovery(session_id)

        status = await discovery_pipeline.get_session_status(session_id)
        assert status["completion_state"] == "not_started"
        assert status["completion_error_reason"] is None
    finally:
        _sessions.pop(session_id, None)


@pytest.mark.asyncio
async def test_ready_turn_never_returns_an_empty_message(monkeypatch):
    """A reply that is only the readiness marker must still say something."""
    session_id = "ready-marker-only"
    _sessions[session_id] = {
        "person_id": PERSON_ID,
        "system": "system",
        "career_dna_summary": "Platform Engineer at Northstar",
        "onboarding_answers": {},
        "messages": [{"role": "assistant", "content": "Deep question?"}],
        "turn_count": MIN_TURNS - 1,
        "extraction_ready": False,
        "status": "active",
        "ai_usage": [],
    }

    class MarkerOnlyGateway:
        async def generate(self, **kwargs):
            return AIResponse(
                text='{"extraction_ready": true}',
                provider="test-provider",
                model="discovery-model",
            )

    monkeypatch.setattr(discovery_pipeline, "gateway", MarkerOnlyGateway())

    try:
        result = await discovery_pipeline.send_message(session_id, "Final answer")

        assert result["extraction_ready"] is True
        assert result["message"].strip() != ""
        assert "extraction_ready" not in result["message"]
        # The stored transcript keeps the same closing line.
        assert _sessions[session_id]["messages"][-1]["content"] == result["message"]
    finally:
        _sessions.pop(session_id, None)


@pytest.mark.asyncio
async def test_abandoned_completion_marker_stops_claiming_to_be_running():
    """The process carrying the work can die; the spinner must not outlive it."""
    session_id = "completion-interrupted"
    _completion_session(session_id)
    _sessions[session_id]["completion_in_progress"] = True
    _sessions[session_id]["completion_started_at"] = (
        time.time() - discovery_pipeline._COMPLETION_STALE_SECONDS - 1
    )

    try:
        status = await discovery_pipeline.get_session_status(session_id)
        assert status["completion_state"] == "failed"
        assert status["completion_error_reason"] == "completion_interrupted"

        # A fresh marker still reads as running.
        _sessions[session_id]["completion_started_at"] = time.time()
        running = await discovery_pipeline.get_session_status(session_id)
        assert running["completion_state"] == "in_progress"
        assert running["completion_error_reason"] is None
    finally:
        _sessions.pop(session_id, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "started_at",
    [
        None,
        "2026-01-01T00:00:00Z",
        float("nan"),
        float("inf"),
        float("-inf"),
        10**400,
        4_102_444_800.0,
    ],
    ids=[
        "missing",
        "unparseable",
        "not-a-number",
        "infinite",
        "negative-infinite",
        "too-large-to-be-a-time",
        "far-future",
    ],
)
async def test_completion_marker_without_a_usable_start_time_reads_as_stale(
    started_at,
):
    """A marker that can never age out is the permanent spinner, not progress.

    A start time in the future ages *backwards* under a one-sided check, so an
    infinity or a far-future stamp reads as eternally live — the exact failure
    the staleness window exists to prevent. Being too large to be a time at all
    has to read as stale as well, not raise out of a status poll.
    """
    session_id = "completion-marker-unusable-timestamp"
    _completion_session(session_id)
    _sessions[session_id]["completion_in_progress"] = True
    if started_at is not None:
        _sessions[session_id]["completion_started_at"] = started_at

    try:
        status = await discovery_pipeline.get_session_status(session_id)
        assert status["completion_state"] == "failed"
        assert status["completion_error_reason"] == "completion_interrupted"
    finally:
        _sessions.pop(session_id, None)


@pytest.mark.asyncio
async def test_redo_clears_the_failure_the_session_already_recovered_from():
    """Redoing an answer repairs the session; status must stop reporting failed."""
    session_id = "redo-clears-completion-failure"
    _sessions[session_id] = {
        "person_id": "redo-person",
        "system": "system",
        "messages": [
            {"role": "assistant", "content": "First?"},
            {"role": "user", "content": "Old answer"},
            {"role": "assistant", "content": "Second?"},
            {"role": "user", "content": "Changed later"},
            {"role": "assistant", "content": "Third?"},
        ],
        "turn_count": MIN_TURNS,
        "extraction_ready": True,
        "status": "ready_to_complete",
        "ai_usage": [],
        "last_completion_error": {"reason": "extraction_parse_failed"},
        "completion_error_reason": "extraction_parse_failed",
        "completion_in_progress": True,
        "completion_started_at": time.time(),
    }
    try:
        failed = await discovery_pipeline.get_session_status(session_id)
        assert failed["completion_state"] == "in_progress"

        await discovery_pipeline.redo_last_question(
            session_id,
            request_id="redo-clears-failure-1234",
        )

        session = _sessions[session_id]
        for completion_key in (
            "last_completion_error",
            "completion_error_reason",
            "completion_in_progress",
            "completion_started_at",
        ):
            assert completion_key not in session

        repaired = await discovery_pipeline.get_session_status(session_id)
        assert repaired["status"] == "active"
        assert repaired["completion_state"] == "not_started"
        assert repaired["completion_error_reason"] is None
    finally:
        _sessions.pop(session_id, None)


@pytest.mark.asyncio
async def test_the_interview_greets_the_person_the_resume_names(monkeypatch):
    """The onboarding form sends the login's name; the resume's subject wins.

    A signup greeted "Hi Sneha" over a resume headed PRAJESH MESHRAM.
    """
    class Gateway:
        async def generate(self, **kwargs):
            return AIResponse(
                text="What measurable impact are you most proud of?",
                provider="test-provider",
                model="discovery-model",
            )

    async def canonical_summary(_person_id):
        return "Current: Senior Backend Engineer at FinGrid"

    async def plan(_person_id, _resume_sections=None):
        return discovery_pipeline._interview_plan_from_profile({
            "identity": {"name": "Prajesh Meshram", "name_source": "resume"},
        })

    monkeypatch.setattr(discovery_pipeline, "gateway", Gateway())
    monkeypatch.setattr(discovery_pipeline, "_load_canonical_summary", canonical_summary)
    monkeypatch.setattr(discovery_pipeline, "_load_interview_plan", plan)

    started = await discovery_pipeline.start_discovery(
        "greeting-person", onboarding_answers={"name": "Sneha Kulkarni"},
    )
    try:
        assert "Hi Prajesh" in started["message"]
        assert "Sneha" not in started["message"]
    finally:
        discovery_pipeline._sessions.pop(started["session_id"], None)
