from __future__ import annotations

from datetime import datetime, timezone

import pytest

from brain_api.coaching import memory, reply


class _HistoryConnection:
    def __init__(self) -> None:
        self.query = ""
        self.args: tuple[object, ...] = ()
        self.closed = False

    async def fetch(self, query: str, *args: object) -> list[dict]:
        self.query = query
        self.args = args
        return [
            {
                "surface": "webapp",
                "content": {"role": "user", "text": "newer user turn"},
                "occurred_at": datetime(2026, 9, 3, 10, 0, tzinfo=timezone.utc),
            },
            {
                "surface": "webapp",
                "content": {"role": "assistant", "text": "newest reply"},
                "occurred_at": datetime(2026, 9, 3, 10, 1, tzinfo=timezone.utc),
            },
        ]

    async def close(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_history_limits_newest_rows_then_returns_them_chronologically(
    monkeypatch,
):
    connection = _HistoryConnection()

    async def connect():
        return connection

    monkeypatch.setattr(memory, "connect", connect)

    turns = await memory.get_history(
        "person-1",
        session_id="session-1",
        limit=2,
        exclude_idempotency_key="current-request:user",
    )

    normalized_query = " ".join(connection.query.split())
    assert "ORDER BY occurred_at DESC, id DESC LIMIT $3" in normalized_query
    assert normalized_query.endswith("ORDER BY occurred_at ASC, id ASC")
    assert connection.args == (
        "person-1",
        "session-1",
        2,
        "current-request:user",
    )
    assert [turn["text"] for turn in turns] == [
        "newer user turn",
        "newest reply",
    ]
    assert connection.closed is True


class _SessionConnection:
    def __init__(self) -> None:
        self.query = ""
        self.args: tuple[object, ...] = ()
        self.closed = False

    async def fetch(self, query: str, *args: object) -> list[dict]:
        self.query = query
        self.args = args
        return [
            {
                "session_id": "recent-session",
                "content": {
                    "role": "user",
                    "text": "The first question the user asked",
                },
                "started_at": datetime(
                    2026, 9, 3, 11, 0, tzinfo=timezone.utc
                ),
                "updated_at": datetime(
                    2026, 9, 3, 11, 30, tzinfo=timezone.utc
                ),
            }
        ]

    async def close(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_sessions_use_first_user_turn_and_order_by_recent_activity(monkeypatch):
    connection = _SessionConnection()

    async def connect():
        return connection

    monkeypatch.setattr(memory, "connect", connect)

    sessions = await memory.list_sessions("person-1", limit=7)

    normalized_query = " ".join(connection.query.split())
    assert "SELECT DISTINCT ON (session_id) session_id, content" in normalized_query
    assert "COALESCE(content->>'role', 'user') = 'user'" in normalized_query
    assert "ORDER BY session_id, occurred_at ASC, id ASC" in normalized_query
    assert "ORDER BY bounds.updated_at DESC, bounds.session_id ASC" in normalized_query
    assert connection.args == ("person-1", 7)
    assert sessions == [
        {
            "session_id": "recent-session",
            "title": "The first question the user asked",
            "started_at": "2026-09-03T11:00:00+00:00",
        }
    ]
    assert connection.closed is True


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_stage", ["context", "history"])
async def test_reply_fails_closed_when_coaching_memory_cannot_be_loaded(
    monkeypatch,
    failure_stage,
):
    provider_calls = 0

    async def context(*_args, **_kwargs):
        if failure_stage == "context":
            raise memory.MemoryPersistenceUnavailable("context unavailable")
        return "Verified context"

    async def unavailable_history(*_args, **_kwargs):
        if failure_stage == "history":
            raise memory.MemoryPersistenceUnavailable("history unavailable")
        return []

    async def provider(**_kwargs):
        nonlocal provider_calls
        provider_calls += 1
        return "This response must not be generated"

    monkeypatch.setattr(reply, "recall_context", context)
    monkeypatch.setattr(reply, "get_history", unavailable_history)
    monkeypatch.setattr(reply, "_research_loop", provider)

    with pytest.raises(memory.MemoryPersistenceUnavailable):
        await reply.coach_reply_text(
            person_id="person-1",
            message="Use my earlier conversation",
            surface="webapp",
            session_id="session-1",
            persist=False,
            raise_on_error=True,
        )

    assert provider_calls == 0
