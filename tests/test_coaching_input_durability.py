from __future__ import annotations

import importlib
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from fastapi import HTTPException


@pytest.mark.asyncio
async def test_conversation_turn_replay_rejects_changed_text(monkeypatch):
    from brain_api.coaching import memory

    state = {"row": None, "inserts": 0}

    class Connection:
        @asynccontextmanager
        async def transaction(self):
            yield

        async def execute(self, query, *args):
            if "INSERT INTO episodic_memory" in query:
                state["row"] = {
                    "session_id": args[1],
                    "surface": args[2],
                    "content": args[3],
                }
                state["inserts"] += 1

        async def fetchrow(self, *_args):
            return state["row"]

        async def close(self):
            return None

    async def connect():
        return Connection()

    async def writable(_conn, _person_id):
        return True

    monkeypatch.setattr(memory, "connect", connect)
    monkeypatch.setattr(memory, "person_write_allowed", writable)

    for _ in range(2):
        await memory.write_turn(
            "person-1",
            role="user",
            text="Original text",
            surface="webapp",
            session_id="session-1",
            idempotency_key="turn-request-1",
            raise_on_error=True,
        )

    with pytest.raises(memory.MemoryIdempotencyConflict):
        await memory.write_turn(
            "person-1",
            role="user",
            text="Changed text",
            surface="webapp",
            session_id="session-1",
            idempotency_key="turn-request-1",
            raise_on_error=True,
        )

    assert state["inserts"] == 1
    assert json.loads(state["row"]["content"])["text"] == "Original text"


@pytest.mark.asyncio
async def test_get_turn_by_idempotency_key_returns_exact_durable_turn(monkeypatch):
    from brain_api.coaching import memory

    observed = {}

    class Connection:
        async def fetchrow(self, query, *args):
            observed["query"] = query
            observed["args"] = args
            return {
                "session_id": "session-1",
                "surface": "webapp",
                "content": json.dumps({
                    "role": "assistant",
                    "text": "Original durable response",
                    "idempotency_key": "request-1:assistant",
                }),
                "occurred_at": "now",
            }

        async def close(self):
            observed["closed"] = True

    async def connect():
        return Connection()

    monkeypatch.setattr(memory, "connect", connect)

    result = await memory.get_turn_by_idempotency_key(
        "person-1",
        "request-1:assistant",
    )

    assert result == {
        "session_id": "session-1",
        "surface": "webapp",
        "role": "assistant",
        "text": "Original durable response",
        "idempotency_key": "request-1:assistant",
        "occurred_at": "now",
    }
    assert "privacy_erasure_tombstones" in observed["query"]
    assert observed["args"][:2] == (
        "person-1",
        "request-1:assistant",
    )
    assert observed["closed"] is True


@pytest.mark.asyncio
async def test_coach_excludes_the_just_persisted_turn_from_recalled_history(
    monkeypatch,
):
    from brain_api.coaching import reply

    observed = {}

    async def recall(_person_id, **kwargs):
        observed["recall"] = kwargs
        return "Earlier Career DNA context"

    async def history(_person_id, **kwargs):
        observed["history"] = kwargs
        return [{"role": "assistant", "text": "Earlier reply"}]

    async def generate(**kwargs):
        observed["messages"] = kwargs["messages"]
        return "Current reply"

    monkeypatch.setattr(reply, "recall_context", recall)
    monkeypatch.setattr(reply, "get_history", history)
    monkeypatch.setattr(reply, "_research_loop", generate)

    result = await reply.coach_reply_text(
        person_id="person-1",
        message="Current exact question",
        surface="webapp",
        session_id="session-1",
        persist=False,
        input_idempotency_key="request-1:user",
    )

    assert result == "Current reply"
    assert observed["recall"]["exclude_idempotency_key"] == "request-1:user"
    assert observed["history"]["exclude_idempotency_key"] == "request-1:user"
    assert [
        item for item in observed["messages"]
        if item == {"role": "user", "content": "Current exact question"}
    ] == [{"role": "user", "content": "Current exact question"}]


@pytest.mark.asyncio
async def test_brain_chat_keeps_user_turn_when_provider_fails(monkeypatch):
    main = importlib.import_module("brain_api.main")
    from brain_api.coaching.idempotency import CoachingOperationUnavailable

    events: list[tuple] = []
    provider_args = {}

    async def allow_owner(*_args, **_kwargs):
        return "person-1"

    async def active(*_args, **_kwargs):
        return None

    async def write_turn(person_id, **kwargs):
        events.append(
            (
                "write",
                person_id,
                kwargs["role"],
                kwargs["text"],
                kwargs["idempotency_key"],
            )
        )

    async def no_replay(*_args, **_kwargs):
        return None

    async def consume(*_args, **_kwargs):
        events.append(("quota",))

    async def selected_model(*_args, **_kwargs):
        events.append(("model",))
        return "configured-model"

    async def provider_failure(**_kwargs):
        provider_args.update(_kwargs)
        events.append(("provider",))
        raise RuntimeError("provider offline")

    async def run_once(*, operation, **_kwargs):
        try:
            return await operation()
        except Exception as exc:
            raise CoachingOperationUnavailable("operation failed") from exc

    async def release(*_args, **_kwargs):
        return None

    monkeypatch.setattr(main, "_require_person_owner", allow_owner)
    monkeypatch.setattr(main, "_ensure_person_active", active)
    monkeypatch.setattr("brain_api.coaching.memory.write_turn", write_turn)
    monkeypatch.setattr(
        "brain_api.coaching.memory.get_turn_by_idempotency_key",
        no_replay,
    )
    monkeypatch.setattr("brain_api.entitlements.usage.check_and_consume", consume)
    monkeypatch.setattr("brain_api.entitlements.usage.coaching_model_for", selected_model)
    monkeypatch.setattr("brain_api.coaching.reply.coach_reply_text", provider_failure)
    monkeypatch.setattr("brain_api.coaching.idempotency.run_once", run_once)
    monkeypatch.setattr("brain_api.entitlements.usage.release_consumption", release)

    with pytest.raises(HTTPException) as error:
        await main.brain_chat(
            main.ChatRequest(
                user_id="person-1",
                message="Help me plan my next move",
                session_id="session-1",
                request_id="request-1234",
            ),
            SimpleNamespace(),
        )

    assert error.value.status_code == 503
    assert error.value.detail["interaction_stored"] is True
    assert "was saved" in error.value.detail["message"]
    assert provider_args["input_idempotency_key"] == "request-1234:user"
    assert events == [
        (
            "write",
            "person-1",
            "user",
            "Help me plan my next move",
            "request-1234:user",
        ),
        ("quota",),
        ("model",),
        ("provider",),
    ]


@pytest.mark.asyncio
async def test_brain_chat_does_not_cache_an_empty_provider_response(monkeypatch):
    main = importlib.import_module("brain_api.main")
    from brain_api.coaching.idempotency import CoachingOperationUnavailable

    calls = {"provider": 0, "quota": 0, "release": 0}
    written_roles = []

    async def allow_owner(*_args, **_kwargs):
        return "person-1"

    async def write_turn(_person_id, **kwargs):
        written_roles.append(kwargs["role"])

    async def no_replay(*_args, **_kwargs):
        return None

    async def consume(*_args, **_kwargs):
        calls["quota"] += 1

    async def release(*_args, **_kwargs):
        calls["release"] += 1

    async def selected_model(*_args, **_kwargs):
        return "configured-model"

    async def empty_reply(**_kwargs):
        calls["provider"] += 1
        return "   "

    async def run_once(*, operation, **_kwargs):
        try:
            return await operation()
        except Exception as exc:
            raise CoachingOperationUnavailable("operation failed") from exc

    monkeypatch.setattr(main, "_require_person_owner", allow_owner)
    monkeypatch.setattr("brain_api.coaching.memory.write_turn", write_turn)
    monkeypatch.setattr(
        "brain_api.coaching.memory.get_turn_by_idempotency_key",
        no_replay,
    )
    monkeypatch.setattr("brain_api.entitlements.usage.check_and_consume", consume)
    monkeypatch.setattr("brain_api.entitlements.usage.release_consumption", release)
    monkeypatch.setattr("brain_api.entitlements.usage.coaching_model_for", selected_model)
    monkeypatch.setattr("brain_api.coaching.reply.coach_reply_text", empty_reply)
    monkeypatch.setattr("brain_api.coaching.idempotency.run_once", run_once)

    request = main.ChatRequest(
        user_id="person-1",
        message="Give me a response",
        session_id="session-1",
        request_id="request-empty-response",
    )
    for _ in range(2):
        with pytest.raises(HTTPException) as error:
            await main.brain_chat(request, SimpleNamespace())
        assert error.value.status_code == 503
        assert error.value.detail["interaction_stored"] is True
        assert error.value.detail["retryable"] is True

    assert calls == {"provider": 2, "quota": 2, "release": 2}
    assert written_roles == ["user", "user"]


@pytest.mark.asyncio
async def test_brain_chat_replays_durable_assistant_without_quota_or_provider(
    monkeypatch,
):
    main = importlib.import_module("brain_api.main")
    turns: dict[str, dict] = {}
    calls = {"quota": 0, "model": 0, "provider": 0}

    async def allow_owner(*_args, **_kwargs):
        return "person-1"

    async def active(*_args, **_kwargs):
        return None

    async def write_turn(person_id, **kwargs):
        assert person_id == "person-1"
        key = kwargs["idempotency_key"]
        turn = {
            "role": kwargs["role"],
            "text": kwargs["text"],
            "surface": kwargs["surface"],
            "session_id": kwargs["session_id"],
        }
        if key in turns:
            assert turns[key] == turn
            return
        turns[key] = turn

    async def get_turn(_person_id, key):
        return turns.get(key)

    async def consume(*_args, **_kwargs):
        calls["quota"] += 1

    async def selected_model(*_args, **_kwargs):
        calls["model"] += 1
        return "configured-model"

    async def coach_reply(**_kwargs):
        calls["provider"] += 1
        return "The response saved before the client disconnected."

    async def run_without_receipt(*, operation, **_kwargs):
        # Simulate loss of the separate run-once receipt: durable conversation
        # memory must still make the next HTTP attempt a pure replay.
        return await operation()

    monkeypatch.setattr(main, "_require_person_owner", allow_owner)
    monkeypatch.setattr(main, "_ensure_person_active", active)
    monkeypatch.setattr("brain_api.coaching.memory.write_turn", write_turn)
    monkeypatch.setattr(
        "brain_api.coaching.memory.get_turn_by_idempotency_key",
        get_turn,
    )
    monkeypatch.setattr("brain_api.entitlements.usage.check_and_consume", consume)
    monkeypatch.setattr("brain_api.entitlements.usage.coaching_model_for", selected_model)
    monkeypatch.setattr("brain_api.coaching.reply.coach_reply_text", coach_reply)
    monkeypatch.setattr(
        "brain_api.coaching.idempotency.run_once",
        run_without_receipt,
    )

    request = main.ChatRequest(
        user_id="person-1",
        message="Give me one next step",
        session_id="session-1",
        request_id="request-replay-1",
    )
    first = await main.brain_chat(request, SimpleNamespace())
    second = await main.brain_chat(request, SimpleNamespace())

    assert first == second == {
        "reply": "The response saved before the client disconnected.",
        "session_id": "session-1",
    }
    assert calls == {"quota": 1, "model": 1, "provider": 1}
    assert turns["request-replay-1:assistant"]["text"] == first["reply"]


@pytest.mark.asyncio
async def test_voice_stream_replays_durable_assistant_without_provider_rerun(
    monkeypatch,
):
    main = importlib.import_module("brain_api.main")
    turns: dict[str, dict] = {}
    calls = {"recall": 0, "provider": 0}

    async def allow_owner(*_args, **_kwargs):
        return "person-1"

    async def active(*_args, **_kwargs):
        return None

    async def write_turn(person_id, **kwargs):
        assert person_id == "person-1"
        key = kwargs["idempotency_key"]
        turn = {
            "role": kwargs["role"],
            "text": kwargs["text"],
            "surface": kwargs["surface"],
            "session_id": kwargs["session_id"],
        }
        if key in turns:
            assert turns[key] == turn
            return
        turns[key] = turn

    async def get_turn(_person_id, key):
        return turns.get(key)

    async def recall(*_args, **_kwargs):
        calls["recall"] += 1
        return "Existing context"

    async def stream_reply(**_kwargs):
        calls["provider"] += 1
        yield "Durable "
        yield "voice reply"

    def response_text(chunks):
        text = []
        for chunk in chunks:
            data = chunk.removeprefix("data: ").strip()
            if not data or data == "[DONE]":
                continue
            payload = json.loads(data)
            if payload.get("delta"):
                text.append(payload["delta"])
        return "".join(text)

    monkeypatch.setattr(main, "_require_person_owner", allow_owner)
    monkeypatch.setattr(main, "_ensure_person_active", active)
    monkeypatch.setattr("brain_api.coaching.memory.write_turn", write_turn)
    monkeypatch.setattr(
        "brain_api.coaching.memory.get_turn_by_idempotency_key",
        get_turn,
    )
    monkeypatch.setattr("brain_api.coaching.memory.recall_context", recall)
    monkeypatch.setattr("brain_api.voice_chat.stream_voice_reply", stream_reply)

    request = main.ConverseRequest(
        user_id="person-1",
        message="Say my next step",
        session_id="voice-session-1",
        request_id="voice-replay-1",
    )
    first_response = await main.converse_stream(request, SimpleNamespace())
    first_chunks = [chunk async for chunk in first_response.body_iterator]
    second_response = await main.converse_stream(request, SimpleNamespace())
    second_chunks = [chunk async for chunk in second_response.body_iterator]

    assert response_text(first_chunks) == "Durable voice reply"
    assert response_text(second_chunks) == "Durable voice reply"
    assert calls == {"recall": 1, "provider": 1}
    assert first_chunks[-1] == second_chunks[-1] == "data: [DONE]\n\n"
    assert turns["voice-replay-1:assistant"]["text"] == "Durable voice reply"


@pytest.mark.asyncio
async def test_voice_stream_reports_empty_provider_response_as_retryable(
    monkeypatch,
):
    main = importlib.import_module("brain_api.main")
    written_roles = []

    async def allow_owner(*_args, **_kwargs):
        return "person-1"

    async def active(*_args, **_kwargs):
        return None

    async def write_turn(_person_id, **kwargs):
        written_roles.append(kwargs["role"])

    async def no_replay(*_args, **_kwargs):
        return None

    async def recall(*_args, **_kwargs):
        return "Existing context"

    async def empty_stream(**_kwargs):
        if False:
            yield "unreachable"

    monkeypatch.setattr(main, "_require_person_owner", allow_owner)
    monkeypatch.setattr(main, "_ensure_person_active", active)
    monkeypatch.setattr("brain_api.coaching.memory.write_turn", write_turn)
    monkeypatch.setattr(
        "brain_api.coaching.memory.get_turn_by_idempotency_key",
        no_replay,
    )
    monkeypatch.setattr("brain_api.coaching.memory.recall_context", recall)
    monkeypatch.setattr("brain_api.voice_chat.stream_voice_reply", empty_stream)

    response = await main.converse_stream(
        main.ConverseRequest(
            user_id="person-1",
            message="Please answer",
            session_id="voice-session-1",
            request_id="voice-empty-response",
        ),
        SimpleNamespace(),
    )
    chunks = [chunk async for chunk in response.body_iterator]
    payloads = [
        json.loads(chunk.removeprefix("data: ").strip())
        for chunk in chunks
        if chunk.startswith("data: {")
    ]

    assert payloads == [{
        "error": "voice_empty_response",
        "message": (
            "Your voice input was saved, but the coach returned no response. "
            "Please retry."
        ),
        "interaction_stored": True,
        "assistant_stored": False,
        "retryable": True,
    }]
    assert chunks[-1] == "data: [DONE]\n\n"
    assert written_roles == ["user"]


@pytest.mark.asyncio
async def test_brain_chat_reports_post_write_verification_failure_truthfully(
    monkeypatch,
):
    main = importlib.import_module("brain_api.main")
    events = []
    active_checks = 0

    async def allow_owner(*_args, **_kwargs):
        return "person-1"

    async def active(*_args, **_kwargs):
        nonlocal active_checks
        active_checks += 1
        if active_checks == 2:
            raise HTTPException(status_code=502, detail="privacy backend unavailable")

    async def write_turn(_person_id, **kwargs):
        events.append(("write", kwargs["role"]))

    async def no_replay(*_args, **_kwargs):
        return None

    async def no_quota(*_args, **_kwargs):
        return None

    async def selected_model(*_args, **_kwargs):
        return "configured-model"

    async def coach_reply(**_kwargs):
        events.append(("provider",))
        return "Saved response"

    async def run_once(*, operation, **_kwargs):
        return await operation()

    monkeypatch.setattr(main, "_require_person_owner", allow_owner)
    monkeypatch.setattr(main, "_ensure_person_active", active)
    monkeypatch.setattr("brain_api.coaching.memory.write_turn", write_turn)
    monkeypatch.setattr(
        "brain_api.coaching.memory.get_turn_by_idempotency_key",
        no_replay,
    )
    monkeypatch.setattr("brain_api.entitlements.usage.check_and_consume", no_quota)
    monkeypatch.setattr("brain_api.entitlements.usage.coaching_model_for", selected_model)
    monkeypatch.setattr("brain_api.coaching.reply.coach_reply_text", coach_reply)
    monkeypatch.setattr("brain_api.coaching.idempotency.run_once", run_once)

    with pytest.raises(HTTPException) as error:
        await main.brain_chat(
            main.ChatRequest(
                user_id="person-1",
                message="Keep this",
                session_id="session-1",
                request_id="request-post-write",
            ),
            SimpleNamespace(),
        )

    assert events == [("write", "user"), ("provider",), ("write", "assistant")]
    assert error.value.status_code == 503
    assert error.value.detail == {
        "error": "chat_post_write_verification_unavailable",
        "message": (
            "Your message and the coach response were saved, but account-state "
            "verification is temporarily unavailable. Please retry."
        ),
        "interaction_stored": True,
        "assistant_stored": True,
        "retryable": True,
    }


@pytest.mark.asyncio
async def test_brain_chat_preserves_erasure_after_post_write_check(monkeypatch):
    main = importlib.import_module("brain_api.main")
    active_checks = 0

    async def allow_owner(*_args, **_kwargs):
        return "person-1"

    async def active(*_args, **_kwargs):
        nonlocal active_checks
        active_checks += 1
        if active_checks == 2:
            raise HTTPException(status_code=410, detail="account has been erased")

    async def noop(*_args, **_kwargs):
        return None

    async def no_replay(*_args, **_kwargs):
        return None

    async def selected_model(*_args, **_kwargs):
        return "configured-model"

    async def coach_reply(**_kwargs):
        return "Saved response"

    async def run_once(*, operation, **_kwargs):
        return await operation()

    monkeypatch.setattr(main, "_require_person_owner", allow_owner)
    monkeypatch.setattr(main, "_ensure_person_active", active)
    monkeypatch.setattr("brain_api.coaching.memory.write_turn", noop)
    monkeypatch.setattr(
        "brain_api.coaching.memory.get_turn_by_idempotency_key",
        no_replay,
    )
    monkeypatch.setattr("brain_api.entitlements.usage.check_and_consume", noop)
    monkeypatch.setattr("brain_api.entitlements.usage.coaching_model_for", selected_model)
    monkeypatch.setattr("brain_api.coaching.reply.coach_reply_text", coach_reply)
    monkeypatch.setattr("brain_api.coaching.idempotency.run_once", run_once)

    with pytest.raises(HTTPException) as error:
        await main.brain_chat(
            main.ChatRequest(
                user_id="person-1",
                message="Erase race",
                session_id="session-1",
                request_id="request-erasure-race",
            ),
            SimpleNamespace(),
        )

    assert error.value.status_code == 410
    assert error.value.detail == "account has been erased"


@pytest.mark.asyncio
async def test_voice_stream_reports_post_write_verification_failure_in_band(
    monkeypatch,
):
    main = importlib.import_module("brain_api.main")
    active_checks = 0

    async def allow_owner(*_args, **_kwargs):
        return "person-1"

    async def active(*_args, **_kwargs):
        nonlocal active_checks
        active_checks += 1
        if active_checks == 2:
            raise RuntimeError("privacy backend unavailable")

    async def noop(*_args, **_kwargs):
        return None

    async def no_replay(*_args, **_kwargs):
        return None

    async def recall(*_args, **_kwargs):
        return "Existing context"

    async def stream_reply(**_kwargs):
        yield "Saved voice response"

    monkeypatch.setattr(main, "_require_person_owner", allow_owner)
    monkeypatch.setattr(main, "_ensure_person_active", active)
    monkeypatch.setattr("brain_api.coaching.memory.write_turn", noop)
    monkeypatch.setattr(
        "brain_api.coaching.memory.get_turn_by_idempotency_key",
        no_replay,
    )
    monkeypatch.setattr("brain_api.coaching.memory.recall_context", recall)
    monkeypatch.setattr("brain_api.voice_chat.stream_voice_reply", stream_reply)

    response = await main.converse_stream(
        main.ConverseRequest(
            user_id="person-1",
            message="Keep this voice input",
            session_id="voice-session-1",
            request_id="voice-post-write",
        ),
        SimpleNamespace(),
    )
    chunks = [chunk async for chunk in response.body_iterator]
    payloads = [
        json.loads(chunk.removeprefix("data: ").strip())
        for chunk in chunks
        if chunk.startswith("data: {")
    ]

    assert payloads[-1] == {
        "error": "voice_post_write_verification_unavailable",
        "message": (
            "Your voice interaction was saved, but account-state verification "
            "is temporarily unavailable. Please retry."
        ),
        "interaction_stored": True,
        "assistant_stored": True,
        "retryable": True,
    }
    assert chunks[-1] == "data: [DONE]\n\n"


@pytest.mark.asyncio
async def test_brain_chat_stops_before_ai_when_user_turn_cannot_be_saved(monkeypatch):
    main = importlib.import_module("brain_api.main")
    from brain_api.coaching.idempotency import CoachingOperationUnavailable
    from brain_api.coaching.memory import MemoryPersistenceUnavailable

    downstream_calls = []

    async def allow_owner(*_args, **_kwargs):
        return "person-1"

    async def unavailable(*_args, **_kwargs):
        raise MemoryPersistenceUnavailable("postgres offline")

    async def consume(*_args, **_kwargs):
        downstream_calls.append("quota")

    async def release(*_args, **_kwargs):
        downstream_calls.append("release")

    async def run_once(*, operation, **_kwargs):
        try:
            return await operation()
        except Exception as exc:
            raise CoachingOperationUnavailable("operation failed") from exc

    monkeypatch.setattr(main, "_require_person_owner", allow_owner)
    monkeypatch.setattr("brain_api.coaching.memory.write_turn", unavailable)
    monkeypatch.setattr("brain_api.entitlements.usage.check_and_consume", consume)
    monkeypatch.setattr("brain_api.coaching.idempotency.run_once", run_once)
    monkeypatch.setattr(
        "brain_api.entitlements.usage.release_consumption",
        release,
    )

    with pytest.raises(HTTPException) as error:
        await main.brain_chat(
            main.ChatRequest(
                user_id="person-1",
                message="Keep this input",
                session_id="session-1",
                request_id="request-5678",
            ),
            SimpleNamespace(),
        )

    assert error.value.status_code == 503
    assert error.value.detail["interaction_stored"] is False
    assert "could not be saved" in error.value.detail["message"]
    # The only downstream call is best-effort quota cleanup; generation never starts.
    assert downstream_calls == ["release"]


@pytest.mark.asyncio
async def test_voice_turn_requires_durable_idempotent_write(monkeypatch):
    main = importlib.import_module("brain_api.main")
    observed = {}

    async def allow_owner(*_args, **_kwargs):
        return "person-1"

    async def active(*_args, **_kwargs):
        return None

    async def write_turn(person_id, **kwargs):
        observed["person_id"] = person_id
        observed.update(kwargs)

    monkeypatch.setattr(main, "_require_person_owner", allow_owner)
    monkeypatch.setattr(main, "_ensure_person_active", active)
    monkeypatch.setattr("brain_api.coaching.memory.write_turn", write_turn)

    result = await main.brain_record_turn(
        main.RecordTurnRequest(
            user_id="person-1",
            role="user",
            text="My exact spoken answer",
            surface="voice",
            session_id="voice-session",
            request_id="voice-request-1",
        ),
        SimpleNamespace(),
    )

    assert result == {"ok": True, "interaction_stored": True}
    assert observed == {
        "person_id": "person-1",
        "role": "user",
        "text": "My exact spoken answer",
        "surface": "voice",
        "session_id": "voice-session",
        "idempotency_key": "voice-request-1",
        "raise_on_error": True,
    }


@pytest.mark.asyncio
async def test_voice_turn_reports_persistence_failure(monkeypatch):
    main = importlib.import_module("brain_api.main")
    from brain_api.coaching.memory import MemoryPersistenceUnavailable

    async def allow_owner(*_args, **_kwargs):
        return "person-1"

    async def unavailable(*_args, **_kwargs):
        raise MemoryPersistenceUnavailable("postgres offline")

    monkeypatch.setattr(main, "_require_person_owner", allow_owner)
    monkeypatch.setattr("brain_api.coaching.memory.write_turn", unavailable)

    with pytest.raises(HTTPException) as error:
        await main.brain_record_turn(
            main.RecordTurnRequest(
                user_id="person-1",
                role="user",
                text="Do not lose this",
                request_id="voice-request-2",
            ),
            SimpleNamespace(),
        )

    assert error.value.status_code == 503
    assert error.value.detail["interaction_stored"] is False
