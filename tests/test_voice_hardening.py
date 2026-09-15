from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

import voice_agent_service.main as voice_main
from voice_agent_service.orchestration import brain_bridge


ROOT = Path(__file__).resolve().parents[1]
WIDGET = ROOT / "voice_agent_service" / "widget" / "voice-coach-widget.js"
WIDGET_README = ROOT / "voice_agent_service" / "widget" / "README.md"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("discovery", "discovery"),
        ("ONBOARDING", "onboarding"),
        ("coaching", None),
        ("unknown", None),
        (42, None),
    ],
)
def test_bridge_normalizes_only_supported_voice_modes(value, expected):
    assert brain_bridge._extract_mode(
        {"elevenlabs_extra_body": {"mode": value}}
    ) == expected


@pytest.mark.asyncio
async def test_fast_voice_bridge_forwards_mode_and_stable_request_id(monkeypatch):
    requests = []

    class Response:
        def raise_for_status(self):
            return None

        async def aiter_lines(self):
            yield 'data: {"delta": "hello"}'
            yield "data: [DONE]"

    class StreamContext:
        async def __aenter__(self):
            return Response()

        async def __aexit__(self, *_args):
            return None

    class Client:
        def __init__(self, *_args, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def stream(self, method, url, **kwargs):
            requests.append((method, url, kwargs))
            return StreamContext()

    async def unexpected_summary(_person_id):
        raise AssertionError(
            "fast bridge must let Brain load grounding after saving the user turn"
        )

    monkeypatch.setattr(brain_bridge.httpx, "AsyncClient", Client)
    monkeypatch.setattr(
        brain_bridge,
        "get_career_dna_summary",
        unexpected_summary,
    )

    async def run_once():
        return "".join(
            [
                delta
                async for delta in brain_bridge._stream_brain_fast(
                    person_id="person-from-token",
                    session_id="voice-session-1",
                    message="Help me get started",
                    history=[],
                    mode="onboarding",
                )
            ]
        )

    assert await run_once() == "hello"
    assert await run_once() == "hello"

    first_body = requests[0][2]["json"]
    second_body = requests[1][2]["json"]
    assert requests[0][:2] == (
        "POST",
        f"{brain_bridge.config.BRAIN_API_URL}/v1/chat/completions",
    )
    assert first_body["user_id"] == "person-from-token"
    assert first_body["session_id"] == "voice-session-1"
    assert first_body["mode"] == "onboarding"
    assert first_body["career_dna_summary"] == "No Career DNA available yet."
    assert first_body["request_id"] == second_body["request_id"]


def test_brain_exposes_voice_chat_completions_route():
    from brain_api.main import app as brain_app

    paths = brain_app.openapi()["paths"]
    assert "post" in paths["/v1/chat/completions"]
    assert paths["/brain/converse/stream"]["post"]["deprecated"] is True


@pytest.mark.asyncio
async def test_fast_voice_bridge_preserves_non_2xx_input_storage_state(monkeypatch):
    class Response:
        status_code = 503

        async def aread(self):
            return (
                b'{"detail":{"error":"voice_input_persistence_unavailable",'
                b'"interaction_stored":false,"retryable":true}}'
            )

        async def aiter_lines(self):
            raise AssertionError("an error response must not be read as SSE")
            yield ""  # pragma: no cover

    class StreamContext:
        async def __aenter__(self):
            return Response()

        async def __aexit__(self, *_args):
            return None

    class Client:
        def __init__(self, *_args, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def stream(self, *_args, **_kwargs):
            return StreamContext()

    monkeypatch.setattr(brain_bridge.httpx, "AsyncClient", Client)

    with pytest.raises(brain_bridge.BrainStreamFailure) as error:
        _ = [
            delta
            async for delta in brain_bridge._stream_brain_fast(
                person_id="person-1",
                session_id="voice-session-1",
                message="Unsaved input",
                history=[],
                mode=None,
            )
        ]

    assert error.value.status_code == 503
    assert error.value.payload["code"] == "voice_input_persistence_unavailable"
    assert error.value.payload["interaction_stored"] is False
    assert error.value.payload["retryable"] is True
    assert error.value.payload["request_id"]


@pytest.mark.asyncio
async def test_streaming_bridge_emits_pre_delta_failure_without_success_finish(
    monkeypatch,
):
    async def resolve(_token):
        return SimpleNamespace(person_id="person-1", session_id="voice-session-1")

    async def failed_stream(**_kwargs):
        raise brain_bridge.BrainStreamFailure(
            code="voice_input_persistence_unavailable",
            message="Your voice input could not be saved. Please retry.",
            request_id="voice-request-1",
            interaction_stored=False,
            retryable=True,
        )
        yield ""  # pragma: no cover

    monkeypatch.setattr(brain_bridge, "resolve_record", resolve)
    monkeypatch.setattr(brain_bridge, "_stream_brain_fast", failed_stream)
    monkeypatch.setattr(brain_bridge.config, "ENVIRONMENT", "development")
    monkeypatch.setattr(brain_bridge.config, "BRIDGE_SHARED_SECRET", "")
    monkeypatch.setattr(brain_bridge.config, "VOICE_FAST_PATH", True)

    transport = httpx.ASGITransport(app=voice_main.app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://voice.test",
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "stream": True,
                "messages": [{"role": "user", "content": "Unsaved input"}],
                "elevenlabs_extra_body": {"session_token": "opaque-token"},
            },
        )

    assert response.status_code == 200
    assert "voice_input_persistence_unavailable" in response.text
    assert '"interaction_stored": false' in response.text
    assert "[DONE]" not in response.text
    assert '"finish_reason": "stop"' not in response.text
    assert "having trouble reaching my knowledge" not in response.text


@pytest.mark.asyncio
async def test_streaming_bridge_keeps_retry_identity_for_ambiguous_network_failure(
    monkeypatch,
):
    async def resolve(_token):
        return SimpleNamespace(person_id="person-1", session_id="voice-session-1")

    async def failed_stream(**_kwargs):
        raise OSError("connection dropped before response headers")
        yield ""  # pragma: no cover

    monkeypatch.setattr(brain_bridge, "resolve_record", resolve)
    monkeypatch.setattr(brain_bridge, "_stream_brain_fast", failed_stream)
    monkeypatch.setattr(brain_bridge.config, "ENVIRONMENT", "development")
    monkeypatch.setattr(brain_bridge.config, "BRIDGE_SHARED_SECRET", "")
    monkeypatch.setattr(brain_bridge.config, "VOICE_FAST_PATH", True)

    transport = httpx.ASGITransport(app=voice_main.app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://voice.test",
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "stream": True,
                "messages": [{"role": "user", "content": "Keep this input"}],
                "elevenlabs_extra_body": {"session_token": "opaque-token"},
            },
        )

    assert response.status_code == 200
    assert "brain_stream_unavailable" in response.text
    assert '"request_id":' in response.text
    assert '"retryable": true' in response.text
    assert "interaction_stored" not in response.text
    assert "[DONE]" not in response.text
    assert '"finish_reason": "stop"' not in response.text


@pytest.mark.asyncio
async def test_streaming_bridge_emits_post_delta_storage_failure_without_done(
    monkeypatch,
):
    async def resolve(_token):
        return SimpleNamespace(person_id="person-1", session_id="voice-session-1")

    async def failed_stream(**_kwargs):
        yield "Spoken but not saved"
        raise brain_bridge.BrainStreamFailure(
            code="assistant_persistence_unavailable",
            message=(
                "Your voice input was saved, but the coach response could not "
                "be saved. Please retry."
            ),
            request_id="voice-request-2",
            interaction_stored=True,
            assistant_stored=False,
            retryable=True,
        )

    monkeypatch.setattr(brain_bridge, "resolve_record", resolve)
    monkeypatch.setattr(brain_bridge, "_stream_brain_fast", failed_stream)
    monkeypatch.setattr(brain_bridge.config, "ENVIRONMENT", "development")
    monkeypatch.setattr(brain_bridge.config, "BRIDGE_SHARED_SECRET", "")
    monkeypatch.setattr(brain_bridge.config, "VOICE_FAST_PATH", True)

    transport = httpx.ASGITransport(app=voice_main.app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://voice.test",
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "stream": True,
                "messages": [{"role": "user", "content": "Saved input"}],
                "elevenlabs_extra_body": {"session_token": "opaque-token"},
            },
        )

    assert response.status_code == 200
    assert "Spoken but not saved" in response.text
    assert "assistant_persistence_unavailable" in response.text
    assert '"interaction_stored": true' in response.text
    assert '"assistant_stored": false' in response.text
    assert "[DONE]" not in response.text
    assert '"finish_reason": "stop"' not in response.text


@pytest.mark.asyncio
async def test_bridge_uses_opaque_session_identity_and_not_client_person_id(
    monkeypatch,
):
    observed = {}

    async def resolve(token):
        assert token == "opaque-token"
        return SimpleNamespace(
            person_id="person-from-session",
            session_id="voice-session-1",
        )

    async def stream_brain(**kwargs):
        observed.update(kwargs)
        yield "safe response"

    async def unexpected_record(**_kwargs):
        raise AssertionError("fast-path turns must not be recorded twice")

    monkeypatch.setattr(brain_bridge, "resolve_record", resolve)
    monkeypatch.setattr(brain_bridge, "_stream_brain_fast", stream_brain)
    monkeypatch.setattr(brain_bridge, "_record_brain_turn", unexpected_record)
    monkeypatch.setattr(brain_bridge.config, "ENVIRONMENT", "development")
    monkeypatch.setattr(brain_bridge.config, "BRIDGE_SHARED_SECRET", "")
    monkeypatch.setattr(brain_bridge.config, "VOICE_FAST_PATH", True)

    transport = httpx.ASGITransport(app=voice_main.app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://voice.test",
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            headers={"X-Person-Id": "forged-client-person"},
            json={
                "stream": True,
                "messages": [{"role": "user", "content": "My answer"}],
                "elevenlabs_extra_body": {
                    "session_token": "opaque-token",
                    "mode": "onboarding",
                },
            },
        )

    assert response.status_code == 200
    assert "safe response" in response.text
    assert observed == {
        "person_id": "person-from-session",
        "session_id": "voice-session-1",
        "message": "My answer",
        "history": [],
        "mode": "onboarding",
    }


@pytest.mark.asyncio
async def test_slow_voice_bridge_is_the_single_transcript_writer(monkeypatch):
    events = []

    async def resolve(token):
        assert token == "opaque-token"
        return SimpleNamespace(person_id="person-1", session_id="voice-session-1")

    async def record_turn(**kwargs):
        events.append(("record", kwargs))

    async def call_brain(**kwargs):
        events.append(("provider", kwargs))
        return "A durable reply"

    monkeypatch.setattr(brain_bridge, "resolve_record", resolve)
    monkeypatch.setattr(brain_bridge, "_record_brain_turn", record_turn)
    monkeypatch.setattr(brain_bridge, "_call_brain", call_brain)
    monkeypatch.setattr(brain_bridge.config, "ENVIRONMENT", "development")
    monkeypatch.setattr(brain_bridge.config, "BRIDGE_SHARED_SECRET", "")
    monkeypatch.setattr(brain_bridge.config, "VOICE_FAST_PATH", False)

    transport = httpx.ASGITransport(app=voice_main.app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://voice.test",
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "stream": False,
                "messages": [{"role": "user", "content": "My answer"}],
                "dynamic_variables": {
                    "session_token": "opaque-token",
                    "mode": "onboarding",
                },
            },
        )

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "A durable reply"
    assert [event[0] for event in events] == ["record", "provider", "record"]
    user_write = events[0][1]
    provider_call = events[1][1]
    assistant_write = events[2][1]
    assert user_write["person_id"] == "person-1"
    assert user_write["session_id"] == "voice-session-1"
    assert user_write["role"] == "user"
    assert user_write["text"] == "My answer"
    assert user_write["request_id"].endswith(":user")
    assert provider_call["mode"] == "onboarding"
    assert assistant_write["role"] == "assistant"
    assert assistant_write["text"] == "A durable reply"
    assert assistant_write["request_id"] == (
        user_write["request_id"].removesuffix(":user") + ":assistant"
    )


@pytest.mark.asyncio
async def test_voice_discovery_uses_shared_pipeline_with_internal_auth_and_retries(
    monkeypatch,
):
    calls = []

    class Response:
        def __init__(self, payload, status_code=200):
            self.payload = payload
            self.status_code = status_code

        def json(self):
            return self.payload

    class Client:
        def __init__(self, *_args, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, url, **kwargs):
            calls.append(("GET", url, kwargs))
            # A completed session is not "active". The stable start request
            # still replays the same durable discovery session on retry.
            return Response({"active": False, "session": None})

        async def post(self, url, **kwargs):
            calls.append(("POST", url, kwargs))
            if url.endswith("/discovery/start"):
                return Response({
                    "session_id": "career-discovery-1",
                    "message": "Opening question from Career DNA",
                    "status": "active",
                })
            if url.endswith("/message"):
                return Response({
                    "session_id": "career-discovery-1",
                    "message": "Evidence-grounded follow-up",
                    "status": "ready_to_complete",
                    "extraction_ready": True,
                })
            if url.endswith("/complete"):
                return Response({
                    "session_id": "career-discovery-1",
                    "status": "completed",
                    "extracted": {"confidence": 0.9},
                })
            raise AssertionError(f"unexpected URL {url}")

    async def unexpected_summary(_person_id):
        raise AssertionError("Career DNA must load its own canonical context")

    monkeypatch.setattr(brain_bridge.httpx, "AsyncClient", Client)
    monkeypatch.setattr(brain_bridge, "get_career_dna_summary", unexpected_summary)
    monkeypatch.setattr(
        brain_bridge.config,
        "BRAIN_INTERNAL_SHARED_SECRET",
        "voice-to-career-dna",
    )

    first = await brain_bridge._handle_discovery(
        "person /1",
        "voice-session-1",
        "My exact spoken answer",
        request_id="voice-discovery-request-1",
    )
    second = await brain_bridge._handle_discovery(
        "person /1",
        "voice-session-1",
        "My exact spoken answer",
        request_id="voice-discovery-request-1",
    )

    assert first == second == "Evidence-grounded follow-up"
    assert not hasattr(brain_bridge, "_discovery_sessions")
    assert all(
        kwargs["headers"] == {
            "X-Brain-Internal-Secret": "voice-to-career-dna"
        }
        for _, _, kwargs in calls
    )
    assert all("person%20%2F1" in url for method, url, _ in calls if method == "GET")
    start_calls = [call for call in calls if call[1].endswith("/discovery/start")]
    assert len(start_calls) == 2
    assert start_calls[0][2]["json"] == start_calls[1][2]["json"]
    assert start_calls[0][2]["json"]["person_id"] == "person /1"
    message_calls = [call for call in calls if call[1].endswith("/message")]
    assert len(message_calls) == 2
    assert message_calls[0][2]["json"] == message_calls[1][2]["json"] == {
        "message": "My exact spoken answer",
        "request_id": "voice-discovery-request-1",
    }
    assert len([call for call in calls if call[1].endswith("/complete")]) == 2


@pytest.mark.asyncio
async def test_voice_discovery_resumes_active_session_without_starting_another(
    monkeypatch,
):
    calls = []

    class Response:
        status_code = 200

        def __init__(self, payload):
            self.payload = payload

        def json(self):
            return self.payload

    class Client:
        def __init__(self, *_args, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, url, **kwargs):
            calls.append(("GET", url, kwargs))
            return Response({
                "active": True,
                "session": {
                    "session_id": "text-started-discovery",
                    "person_id": "person-1",
                    "message": "Question already shown in Coach",
                    "status": "active",
                },
            })

        async def post(self, url, **kwargs):
            calls.append(("POST", url, kwargs))
            assert url.endswith("/text-started-discovery/message")
            return Response({
                "session_id": "text-started-discovery",
                "message": "Next shared question",
                "status": "active",
                "extraction_ready": False,
            })

    monkeypatch.setattr(brain_bridge.httpx, "AsyncClient", Client)
    monkeypatch.setattr(
        brain_bridge.config,
        "BRAIN_INTERNAL_SHARED_SECRET",
        "voice-to-career-dna",
    )

    answer = await brain_bridge._handle_discovery(
        "person-1",
        "new-voice-session",
        "Answer to the question on screen",
        request_id="voice-discovery-request-2",
    )

    assert answer == "Next shared question"
    assert not any(url.endswith("/discovery/start") for _, url, _ in calls)


@pytest.mark.asyncio
async def test_voice_discovery_propagates_saved_answer_failure_without_fallback(
    monkeypatch,
):
    class Response:
        def __init__(self, payload, status_code=200):
            self.payload = payload
            self.status_code = status_code

        def json(self):
            return self.payload

    class Client:
        def __init__(self, *_args, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, *_args, **_kwargs):
            return Response({
                "active": True,
                "session": {
                    "session_id": "career-discovery-1",
                    "person_id": "person-1",
                    "status": "active",
                },
            })

        async def post(self, url, **_kwargs):
            assert url.endswith("/message")
            return Response(
                {
                    "detail": {
                        "error": "discovery_processing_unavailable",
                        "interaction_stored": True,
                        "retryable": True,
                        "provider_output": "must not escape",
                    }
                },
                status_code=503,
            )

    monkeypatch.setattr(brain_bridge.httpx, "AsyncClient", Client)

    with pytest.raises(brain_bridge.BrainStreamFailure) as error:
        await brain_bridge._handle_discovery(
            "person-1",
            "voice-session-1",
            "This exact answer survived",
            request_id="voice-discovery-request-3",
        )

    assert error.value.payload == {
        "code": "discovery_processing_unavailable",
        "message": (
            "Your answer was saved, but Career Discovery could not continue. "
            "Please retry."
        ),
        "request_id": "voice-discovery-request-3",
        "retryable": True,
        "interaction_stored": True,
    }
    assert "provider_output" not in str(error.value.payload)


@pytest.mark.asyncio
async def test_streaming_discovery_bridge_bypasses_generic_brain(monkeypatch):
    observed = {}

    async def resolve(_token):
        return SimpleNamespace(person_id="person-1", session_id="voice-session-1")

    async def handle(person_id, voice_session_id, message, *, request_id):
        observed.update({
            "person_id": person_id,
            "voice_session_id": voice_session_id,
            "message": message,
            "request_id": request_id,
        })
        return "Next question from durable discovery"

    async def unexpected_stream(**_kwargs):
        raise AssertionError("discovery must bypass generic Brain streaming")
        yield ""  # pragma: no cover

    monkeypatch.setattr(brain_bridge, "resolve_record", resolve)
    monkeypatch.setattr(brain_bridge, "_handle_discovery", handle)
    monkeypatch.setattr(brain_bridge, "_stream_brain_fast", unexpected_stream)
    monkeypatch.setattr(brain_bridge.config, "ENVIRONMENT", "development")
    monkeypatch.setattr(brain_bridge.config, "BRIDGE_SHARED_SECRET", "")
    monkeypatch.setattr(brain_bridge.config, "VOICE_FAST_PATH", True)

    transport = httpx.ASGITransport(app=voice_main.app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://voice.test",
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "stream": True,
                "messages": [{"role": "user", "content": "My discovery answer"}],
                "elevenlabs_extra_body": {
                    "session_token": "opaque-token",
                    "mode": "discovery",
                },
            },
        )

    assert response.status_code == 200
    assert "Next question from durable discovery" in response.text
    assert "[DONE]" in response.text
    assert observed["person_id"] == "person-1"
    assert observed["voice_session_id"] == "voice-session-1"
    assert observed["message"] == "My discovery answer"
    assert observed["request_id"]


@pytest.mark.asyncio
async def test_verify_session_accepts_only_bearer_header(monkeypatch):
    resolved_tokens: list[str] = []

    async def resolve(token: str):
        resolved_tokens.append(token)
        return SimpleNamespace(person_id="person-1", session_id="session-1")

    monkeypatch.setattr(voice_main, "resolve_record", resolve)
    transport = httpx.ASGITransport(app=voice_main.app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://voice.test",
    ) as client:
        query_response = await client.get(
            "/voice/session/verify?token=query-token"
        )
        header_response = await client.get(
            "/voice/session/verify",
            headers={"Authorization": "Bearer header-token"},
        )

    assert query_response.status_code == 401
    assert header_response.status_code == 200
    assert header_response.json() == {
        "valid": True,
        "user_id": "person-1",
        "session_id": "session-1",
    }
    assert resolved_tokens == ["header-token"]


@pytest.mark.parametrize(
    "authorization",
    ["", "token", "Basic token", "Bearer", "Bearer ", "Bearer two tokens"],
)
def test_verify_session_rejects_malformed_authorization(authorization):
    with pytest.raises(HTTPException) as error:
        voice_main._bearer_session_token(authorization)

    assert error.value.status_code == 401


def test_verify_openapi_exposes_header_not_query_token():
    operation = voice_main.app.openapi()["paths"]["/voice/session/verify"]["get"]
    parameters = {
        (parameter["name"], parameter["in"])
        for parameter in operation["parameters"]
    }

    assert ("authorization", "header") in parameters
    assert ("token", "query") not in parameters


class _AllowanceResponse:
    status_code = 200

    def raise_for_status(self):
        return None

    def json(self):
        return {"allowed": True, "remaining": 10}


class _AllowanceClient:
    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def get(self, *args, **kwargs):
        return _AllowanceResponse()


@pytest.mark.asyncio
async def test_provider_creation_failure_revokes_minted_token_once(monkeypatch):
    revoked: list[str] = []

    class Provider:
        name = "portable-provider"

        async def create_session(self, **kwargs):
            raise RuntimeError("provider unavailable")

    async def mint(*args, **kwargs):
        return "minted-token"

    async def revoke(token):
        revoked.append(token)

    monkeypatch.setattr(voice_main.httpx, "AsyncClient", _AllowanceClient)
    monkeypatch.setattr(voice_main, "mint_session", mint)
    monkeypatch.setattr(voice_main, "revoke", revoke)
    monkeypatch.setattr(voice_main, "get_provider", lambda: Provider())
    monkeypatch.setattr(voice_main.config, "VOICE_SESSION_SHARED_SECRET", "")
    monkeypatch.setattr(voice_main.config, "ENVIRONMENT", "development")

    with pytest.raises(HTTPException) as error:
        await voice_main.start_session(
            voice_main.StartSessionRequest(user_id="person-1")
        )

    assert error.value.status_code == 503
    assert revoked == ["minted-token"]


@pytest.mark.asyncio
async def test_missing_connection_url_revokes_minted_token_once(monkeypatch):
    revoked: list[str] = []

    class Provider:
        name = "portable-provider"

        async def create_session(self, **kwargs):
            return SimpleNamespace(
                provider=self.name,
                connection_url=None,
                connection_token=None,
                metadata={"reason": "transport unavailable"},
            )

    async def mint(*args, **kwargs):
        return "minted-token"

    async def revoke(token):
        revoked.append(token)

    monkeypatch.setattr(voice_main.httpx, "AsyncClient", _AllowanceClient)
    monkeypatch.setattr(voice_main, "mint_session", mint)
    monkeypatch.setattr(voice_main, "revoke", revoke)
    monkeypatch.setattr(voice_main, "get_provider", lambda: Provider())
    monkeypatch.setattr(voice_main.config, "VOICE_SESSION_SHARED_SECRET", "")
    monkeypatch.setattr(voice_main.config, "ENVIRONMENT", "development")

    response = await voice_main.start_session(
        voice_main.StartSessionRequest(user_id="person-1")
    )

    assert response["session_token"] is None
    assert response["connection_url"] is None
    assert revoked == ["minted-token"]


NODE_LIFECYCLE_TEST = r"""
import fs from "node:fs";

globalThis.HTMLElement = class {
  constructor() {
    this._attrs = {};
    this.shadowRoot = {};
  }
  attachShadow() { return this.shadowRoot; }
  getAttribute(name) { return this._attrs[name] || null; }
};
globalThis.CustomEvent = class {
  constructor(name, options) { this.name = name; this.detail = options?.detail; }
};
globalThis.customElements = { define() {} };
globalThis.addEventListener = () => {};
globalThis.removeEventListener = () => {};

const source = fs.readFileSync(process.argv[1], "utf8");
const moduleUrl = "data:text/javascript;base64," + Buffer.from(source).toString("base64");
const { default: VoiceCoach } = await import(moduleUrl);

function assert(condition, message) {
  if (!condition) throw new Error(message);
}

async function assertRejects(operation, message) {
  try {
    await operation();
  } catch (_) {
    return;
  }
  throw new Error(message);
}

async function exercise(name, trigger, setup = {}) {
  let endCalls = 0;
  let providerEnds = 0;
  let callbacks = null;
  let lastRequest = null;
  const widget = new VoiceCoach();
  widget._attrs = {
    "api-base": "https://voice.test",
    "user-id": "person-1",
  };
  widget._setState = (state, message) => {
    widget._state = state;
    widget._message = message;
  };
  widget._startSession = async () => ({
    session_token: "token-" + name,
    connection_url: setup.missingUrl ? null : "wss://provider.test/session",
    provider_note: setup.missingUrl ? "provider unavailable" : null,
  });
  widget._loadConversation = async () => {
    if (setup.importFailure) throw new Error("sdk import failed");
    return {
      Conversation: {
        startSession: async (options) => {
          callbacks = options;
          if (setup.startFailure) throw new Error("provider start failed");
          return {
            endSession: async () => {
              providerEnds += 1;
              if (setup.disconnectOnEnd) options.onDisconnect();
            },
          };
        },
      },
    };
  };
  globalThis.fetch = async (url, options) => {
    endCalls += 1;
    lastRequest = { url, options };
    return { ok: true, status: 200 };
  };

  await widget._start();
  await trigger(widget, callbacks);
  if (widget._terminationPromise) await widget._terminationPromise;

  assert(endCalls === 1, `${name}: expected one finalization, got ${endCalls}`);
  assert(lastRequest.options.keepalive === true, `${name}: missing keepalive`);
  const body = JSON.parse(lastRequest.options.body);
  assert(body.session_token === "token-" + name, `${name}: wrong token`);
  if (setup.expectProviderEnd) {
    assert(providerEnds === 1, `${name}: provider ended ${providerEnds} times`);
  }
}

await exercise("missing-url", async () => {}, { missingUrl: true });
await exercise("sdk-import", async () => {}, { importFailure: true });
await exercise("provider-start", async () => {}, { startFailure: true });
await exercise(
  "provider-error",
  async (widget, callbacks) => {
    callbacks.onError(new Error("provider failed"));
  },
  { expectProviderEnd: true }
);
await exercise(
  "explicit-stop",
  async (widget) => {
    await Promise.all([widget._stop(), widget._stop(), widget._handleDisconnect()]);
  },
  { expectProviderEnd: true, disconnectOnEnd: true }
);
await exercise(
  "provider-disconnect",
  async (widget, callbacks) => {
    callbacks.onDisconnect();
  }
);
await exercise(
  "page-hide",
  async (widget) => {
    widget._pageHideHandler();
  }
);
await exercise(
  "element-disconnect",
  async (widget) => {
    widget.disconnectedCallback();
  },
  { expectProviderEnd: true }
);

{
  let mintCalls = 0;
  const widget = new VoiceCoach();
  widget._attrs = { "token-endpoint": "/api/voice/session" };
  widget._setState = (state, message) => {
    widget._state = state;
    widget._message = message;
  };
  widget._startSession = async () => {
    mintCalls += 1;
    throw new Error("must not be called");
  };

  await widget._start();

  assert(mintCalls === 0, "token endpoint called without an end endpoint");
  assert(widget._state === "error", "missing end endpoint must show an error");
  assert(
    widget._message.includes("end-endpoint is required"),
    "missing end endpoint error is not actionable"
  );
}

{
  let fetchCalls = 0;
  const widget = new VoiceCoach();
  widget._attrs = { "token-endpoint": "/api/voice/session" };
  globalThis.fetch = async () => {
    fetchCalls += 1;
    return { ok: true, json: async () => ({}) };
  };

  await assertRejects(
    () => widget._startSession(),
    "programmatic token request should require an end endpoint"
  );
  assert(fetchCalls === 0, "programmatic token request bypassed validation");
}

{
  let calls = 0;
  const widget = new VoiceCoach();
  widget._attrs = {
    "api-base": "https://voice.test",
    "user-id": "person-1",
  };
  widget._sessionToken = "response-lost-token";
  globalThis.fetch = async () => {
    calls += 1;
    if (calls === 1) throw new TypeError("network response lost");
    return {
      ok: false,
      status: 401,
      json: async () => ({ detail: "invalid or expired session" }),
    };
  };

  await assertRejects(
    () => widget._finalizeSession(),
    "network failure should reject"
  );
  assert(
    widget._sessionToken === "response-lost-token",
    "network failure discarded the token"
  );
  assert(
    widget._finalizationPromise === null,
    "network failure retained a rejected promise"
  );

  await widget._finalizeSession();
  assert(calls === 2, "network failure was not retryable");
  assert(widget._sessionToken === null, "idempotent retry was not terminal");
}

{
  let calls = 0;
  const widget = new VoiceCoach();
  widget._attrs = {
    "api-base": "https://voice.test",
    "user-id": "person-1",
  };
  widget._sessionToken = "unauthorized-token";
  globalThis.fetch = async () => {
    calls += 1;
    if (calls === 1) {
      return {
        ok: false,
        status: 401,
        json: async () => ({ detail: "Not authenticated" }),
      };
    }
    return { ok: true, status: 200 };
  };

  await assertRejects(
    () => widget._finalizeSession(),
    "first-response authorization failure should reject"
  );
  assert(
    widget._sessionToken === "unauthorized-token",
    "first-response authorization failure discarded the token"
  );
  await widget._finalizeSession();
  assert(calls === 2, "authorization failure was not retryable");
  assert(widget._sessionToken === null, "successful retry retained the token");
}

{
  const widget = new VoiceCoach();
  widget._attrs = {
    "api-base": "https://voice.test",
    "user-id": "person-1",
  };
  widget._sessionToken = "erased-token";
  globalThis.fetch = async () => ({ ok: false, status: 410 });

  await widget._finalizeSession();
  assert(widget._sessionToken === null, "410 must terminate finalization");
}
"""


def test_widget_lifecycle_and_production_endpoint_contracts():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for the widget lifecycle contract test")

    result = subprocess.run(
        [node, "--input-type=module", "-e", NODE_LIFECYCLE_TEST, str(WIDGET)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, result.stderr or result.stdout


def test_widget_readme_configures_both_production_endpoints():
    documentation = WIDGET_README.read_text(encoding="utf-8")

    assert 'token-endpoint="/api/voice/session"' in documentation
    assert 'end-endpoint="/api/voice/session/end"' in documentation
    assert "Required with `token-endpoint`" in documentation


class _ClusterRedis:
    """A Valkey/Redis standing in for cluster mode.

    ElastiCache Serverless runs clustered, where every key of one command must
    hash to the same slot. The in-memory fakes elsewhere answer eval() happily,
    which is why a script spanning the erasure barrier and the session token
    passed every test and returned 500 in production.
    """

    def __init__(self, erased=()):
        self.values: dict[str, str] = {}
        self.erased = set(erased)
        self.erase_on_read: str | None = None

    @staticmethod
    def _slot(key: str) -> str:
        start = key.find("{")
        end = key.find("}", start + 1)
        return key[start + 1:end] if start >= 0 and end > start else key

    async def eval(self, _script, numkeys, *args):
        keys = list(args[:numkeys])
        if len({self._slot(key) for key in keys}) > 1:
            raise RuntimeError("CROSSSLOT Keys in request don't hash to the same slot")
        raise AssertionError("unreachable in these tests")

    async def exists(self, key):
        hit = 1 if key in self.erased else 0
        # Lets a test land an erasure between the write and the re-read.
        if self.erase_on_read and key == self.erase_on_read:
            self.erased.add(key)
            self.erase_on_read = None
        return hit

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.values:
            return None
        self.values[key] = value
        return True

    async def get(self, key):
        return self.values.get(key)

    async def delete(self, *keys):
        for key in keys:
            self.values.pop(key, None)
        return len(keys)

    async def aclose(self):
        return None


@pytest.mark.asyncio
async def test_minting_a_token_survives_cluster_mode(monkeypatch):
    """The erasure barrier is keyed by person and the token by itself, so they
    never share a slot. One script over both is refused outright."""
    from voice_agent_service.session import store

    redis = _ClusterRedis()
    monkeypatch.setattr(store, "_redis", lambda: redis)

    token = await store.mint("person-1", session_id="session-1")

    assert token
    assert store._PREFIX + token in redis.values


@pytest.mark.asyncio
async def test_an_erased_person_still_gets_no_token(monkeypatch):
    from voice_agent_service.session import store

    redis = _ClusterRedis(erased={store._erasure_key("person-1")})
    monkeypatch.setattr(store, "_redis", lambda: redis)

    with pytest.raises(store.PersonErasedError):
        await store.mint("person-1", session_id="session-1")

    assert redis.values == {}


@pytest.mark.asyncio
async def test_an_erasure_landing_mid_write_withdraws_the_token(monkeypatch):
    """Dropping the single script gave up atomicity, so the barrier is re-read
    afterwards and the token withdrawn. No token may outlive an erasure."""
    from voice_agent_service.session import store

    redis = _ClusterRedis()
    redis.erase_on_read = store._erasure_key("person-1")

    monkeypatch.setattr(store, "_redis", lambda: redis)

    with pytest.raises(store.PersonErasedError):
        await store.mint("person-1", session_id="session-1")

    assert redis.values == {}


@pytest.mark.parametrize(
    "key",
    ["elevenlabs_extra_body", "custom_llm_extra_body", "extra_body", "dynamic_variables"],
)
@pytest.mark.asyncio
async def test_bridge_reads_session_token_from_every_extra_body_key(monkeypatch, key):
    """ElevenLabs forwards the widget's extra body as `elevenlabs_extra_body`.

    Production never saw a token before this key was read: every call fell
    through to the `X-Person-Id` header and minted a new session per request.
    """
    seen = {}

    async def resolve(token):
        seen["token"] = token
        return SimpleNamespace(person_id="person-1", session_id="voice-session-1")

    async def stream_brain(**kwargs):
        seen["session_id"] = kwargs["session_id"]
        yield "ok"

    monkeypatch.setattr(brain_bridge, "resolve_record", resolve)
    monkeypatch.setattr(brain_bridge, "_stream_brain_fast", stream_brain)
    monkeypatch.setattr(brain_bridge.config, "ENVIRONMENT", "production")
    monkeypatch.setattr(brain_bridge.config, "BRIDGE_SHARED_SECRET", "bridge-secret")
    monkeypatch.setattr(brain_bridge.config, "VOICE_FAST_PATH", True)

    transport = httpx.ASGITransport(app=voice_main.app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://voice.test",
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            headers={"X-Coach-Secret": "bridge-secret", "X-Person-Id": "header-person"},
            json={
                "stream": True,
                "messages": [{"role": "user", "content": "Hello"}],
                key: {"session_token": "opaque-token"},
            },
        )

    assert response.status_code == 200
    assert seen == {"token": "opaque-token", "session_id": "voice-session-1"}


def _sse_events(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.startswith("data: ")]


@pytest.mark.asyncio
async def test_streaming_bridge_speaks_buffer_phrase_before_brain_replies(monkeypatch):
    async def resolve(_token):
        return SimpleNamespace(person_id="person-1", session_id="voice-session-1")

    async def stream_brain(**_kwargs):
        yield "real answer"

    monkeypatch.setattr(brain_bridge, "resolve_record", resolve)
    monkeypatch.setattr(brain_bridge, "_stream_brain_fast", stream_brain)
    monkeypatch.setattr(brain_bridge.config, "ENVIRONMENT", "development")
    monkeypatch.setattr(brain_bridge.config, "BRIDGE_SHARED_SECRET", "")
    monkeypatch.setattr(brain_bridge.config, "VOICE_FAST_PATH", True)
    monkeypatch.setattr(brain_bridge.config, "VOICE_BUFFER_PHRASE", "One moment... ")

    transport = httpx.ASGITransport(app=voice_main.app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://voice.test",
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "stream": True,
                "messages": [{"role": "user", "content": "Hello"}],
                "elevenlabs_extra_body": {"session_token": "opaque-token"},
            },
        )

    events = _sse_events(response.text)
    assert '"role": "assistant"' in events[0]
    assert '"content": "One moment... "' in events[1]
    assert '"content": "real answer"' in events[2]
    assert '"finish_reason": "stop"' in events[3]
    assert events[4] == "data: [DONE]"


@pytest.mark.asyncio
async def test_streaming_bridge_omits_buffer_phrase_when_disabled(monkeypatch):
    async def resolve(_token):
        return SimpleNamespace(person_id="person-1", session_id="voice-session-1")

    async def stream_brain(**_kwargs):
        yield "real answer"

    monkeypatch.setattr(brain_bridge, "resolve_record", resolve)
    monkeypatch.setattr(brain_bridge, "_stream_brain_fast", stream_brain)
    monkeypatch.setattr(brain_bridge.config, "ENVIRONMENT", "development")
    monkeypatch.setattr(brain_bridge.config, "BRIDGE_SHARED_SECRET", "")
    monkeypatch.setattr(brain_bridge.config, "VOICE_FAST_PATH", True)
    monkeypatch.setattr(brain_bridge.config, "VOICE_BUFFER_PHRASE", "")

    transport = httpx.ASGITransport(app=voice_main.app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://voice.test",
    ) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "stream": True,
                "messages": [{"role": "user", "content": "Hello"}],
                "elevenlabs_extra_body": {"session_token": "opaque-token"},
            },
        )

    events = _sse_events(response.text)
    assert '"role": "assistant"' in events[0]
    assert '"content": "real answer"' in events[1]
    assert "One moment" not in response.text
