"""
Integration tests for Pipeline 2 — Discovery Chat
Tests cover: session start, multi-turn conversation, early-complete guard, extraction, Neo4j writes.

Run with:
    pytest tests/test_discovery_pipeline.py -v
    (requires: ANTHROPIC_API_KEY set, Neo4j reachable at bolt://localhost:7687)
"""
from __future__ import annotations

import asyncio
import os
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
)


# ── Helpers ───────────────────────────────────────────────────────────────────

PERSON_ID = "test-discovery-person-001"


def _require_api_key():
    key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not key:
        pytest.skip("ANTHROPIC_API_KEY not set")


# ── Unit tests (no API calls) ──────────────────────────────────────────────────

class TestSessionManagement:
    def test_unknown_session_raises(self):
        async def _run():
            with pytest.raises(ValueError, match="not found"):
                await send_message("nonexistent-session-id", "hello")
        asyncio.get_event_loop().run_until_complete(_run())

    def test_status_unknown_session_raises(self):
        async def _run():
            with pytest.raises(ValueError, match="not found"):
                await get_session_status("nonexistent-id")
        asyncio.get_event_loop().run_until_complete(_run())

    def test_complete_too_early_raises(self):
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
        async def _run():
            with pytest.raises(ValueError, match="Too few turns"):
                await complete_discovery(fake_id)
        asyncio.get_event_loop().run_until_complete(_run())
        del _sessions[fake_id]

    def test_completed_session_rejects_new_messages(self):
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
        async def _run():
            with pytest.raises(ValueError, match="completed"):
                await send_message(fake_id, "one more question")
        asyncio.get_event_loop().run_until_complete(_run())
        del _sessions[fake_id]


# ── Integration tests (requires API key + Neo4j) ─────────────────────────────

class TestDiscoveryE2E:
    """Live tests — skipped automatically when ANTHROPIC_API_KEY is not set."""

    @pytest.mark.asyncio
    async def test_start_returns_first_question(self):
        _require_api_key()
        result = await start_discovery(PERSON_ID)
        assert result["session_id"]
        assert result["person_id"] == PERSON_ID
        assert len(result["message"]) > 20
        assert result["turn"] == 1
        assert result["status"] == "active"

    @pytest.mark.asyncio
    async def test_multi_turn_conversation(self):
        _require_api_key()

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
        _require_api_key()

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
