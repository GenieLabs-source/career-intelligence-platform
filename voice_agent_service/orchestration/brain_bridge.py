from __future__ import annotations

import json
import logging
import hmac
import time
import uuid
from typing import Any, Optional
from urllib.parse import quote, urljoin

logger = logging.getLogger("voice_agent.brain_bridge")

import httpx
from fastapi import APIRouter, Header, Request
from fastapi.responses import StreamingResponse, JSONResponse

from ..config import config
from ..knowledge.retriever import get_career_dna_summary
from ..audio_tags.tagger import annotate
from ..session.store import resolve_record

router = APIRouter()

# ElevenLabs forwards the widget's `customLlmExtraBody` to the Custom LLM under
# `elevenlabs_extra_body`. The older names stay accepted for direct callers and
# tests that post the body themselves.
_EXTRA_BODY_KEYS = (
    "elevenlabs_extra_body",
    "custom_llm_extra_body",
    "extra_body",
    "dynamic_variables",
)


class BrainStreamFailure(RuntimeError):
    """A public, structured Brain failure safe to forward through voice SSE."""

    def __init__(
        self,
        *,
        code: str,
        message: str,
        request_id: str,
        status_code: int = 503,
        interaction_stored: bool | None = None,
        assistant_stored: bool | None = None,
        retryable: bool = True,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.payload: dict[str, Any] = {
            "code": code,
            "message": message,
            "request_id": request_id,
            "retryable": retryable,
        }
        if interaction_stored is not None:
            self.payload["interaction_stored"] = interaction_stored
        if assistant_stored is not None:
            self.payload["assistant_stored"] = assistant_stored


_BRAIN_ERROR_MESSAGES = {
    "voice_input_persistence_unavailable": (
        "Your voice input could not be saved. Please retry."
    ),
    "voice_replay_unavailable": (
        "Your voice input was saved, but its earlier response could not be "
        "checked. Please retry."
    ),
    "voice_context_unavailable": (
        "Your voice input was saved, but its context could not be loaded. "
        "Please retry."
    ),
    "assistant_persistence_unavailable": (
        "Your voice input was saved, but the coach response could not be saved. "
        "Please retry."
    ),
    "voice_empty_response": (
        "Your voice input was saved, but the coach returned no response. "
        "Please retry."
    ),
    "voice_post_write_verification_unavailable": (
        "Your voice interaction was saved, but account-state verification is "
        "temporarily unavailable. Please retry."
    ),
    "assistant_replay_conflict": (
        "This voice request conflicts with an earlier saved response."
    ),
    "discovery_recovery_unavailable": (
        "Career discovery state is temporarily unavailable. Please retry."
    ),
    "discovery_start_unavailable": (
        "Career discovery could not be started. Please retry."
    ),
    "discovery_start_post_write_verification_unavailable": (
        "Career discovery was started, but account-state verification is "
        "temporarily unavailable. Please retry."
    ),
    "discovery_processing_unavailable": (
        "Your answer was saved, but Career Discovery could not continue. "
        "Please retry."
    ),
    "discovery_post_write_verification_unavailable": (
        "Your answer was saved, but account-state verification is temporarily "
        "unavailable. Please retry."
    ),
    "discovery_message_unavailable": (
        "Your discovery answer could not be processed. Please retry."
    ),
    "discovery_completion_unavailable": (
        "Your answers were saved, but Career Discovery could not be completed. "
        "Please retry."
    ),
    "discovery_completion_post_write_verification_unavailable": (
        "Career discovery was completed, but account-state verification is "
        "temporarily unavailable. Please retry."
    ),
    "discovery_extraction_failed": (
        "Your answers were saved, but Career DNA extraction could not be "
        "completed. Please retry."
    ),
    "discovery_state_invalid": (
        "Career discovery returned invalid state. Please retry."
    ),
    "discovery_empty_response": (
        "Your discovery answer was saved, but no follow-up question was "
        "available. Please retry."
    ),
    "account_erased": "This account has been erased.",
}


def _structured_brain_failure(
    detail: Any,
    *,
    request_id: str,
    status_code: int = 503,
) -> BrainStreamFailure:
    """Convert upstream state to a bounded error without leaking provider text."""
    source = detail if isinstance(detail, dict) else {}
    raw_code = source.get("error") or source.get("code")
    code = (
        raw_code
        if isinstance(raw_code, str) and raw_code in _BRAIN_ERROR_MESSAGES
        else "brain_stream_unavailable"
    )
    message = _BRAIN_ERROR_MESSAGES.get(
        code,
        "The voice coach is temporarily unavailable. Please retry.",
    )
    interaction_stored = source.get("interaction_stored")
    assistant_stored = source.get("assistant_stored")
    return BrainStreamFailure(
        code=code,
        message=message,
        request_id=request_id,
        status_code=status_code,
        interaction_stored=(
            interaction_stored if isinstance(interaction_stored, bool) else None
        ),
        assistant_stored=(
            assistant_stored if isinstance(assistant_stored, bool) else None
        ),
        retryable=(
            source["retryable"]
            if isinstance(source.get("retryable"), bool)
            else status_code not in {409, 410}
        ),
    )


def _structured_discovery_failure(
    detail: Any,
    *,
    request_id: str,
    status_code: int,
    interaction_stored: bool | None = None,
) -> BrainStreamFailure:
    """Sanitize Career DNA failures while retaining durable-write state."""
    if status_code == 410:
        source: dict[str, Any] = {"error": "account_erased"}
    else:
        source = detail if isinstance(detail, dict) else {}
    raw_code = source.get("error") or source.get("code")
    code = (
        raw_code
        if isinstance(raw_code, str) and raw_code in _BRAIN_ERROR_MESSAGES
        else "discovery_message_unavailable"
    )
    stored = source.get("interaction_stored")
    if not isinstance(stored, bool):
        stored = interaction_stored
    retryable = source.get("retryable")
    if not isinstance(retryable, bool):
        retryable = status_code not in {400, 409, 410}
    return BrainStreamFailure(
        code=code,
        message=_BRAIN_ERROR_MESSAGES[code],
        request_id=request_id,
        status_code=status_code,
        interaction_stored=stored,
        retryable=retryable,
    )


def _brain_headers() -> dict[str, str]:
    if not config.BRAIN_INTERNAL_SHARED_SECRET:
        return {}
    return {
        "X-Brain-Internal-Secret": config.BRAIN_INTERNAL_SHARED_SECRET,
    }


def _career_dna_url(path: str) -> str:
    base = config.CAREER_DNA_SERVICE_URL.rstrip("/") + "/"
    return urljoin(base, path.lstrip("/"))


def _brain_url(path: str) -> str:
    base = config.BRAIN_API_URL.rstrip("/") + "/"
    return urljoin(base, path.lstrip("/"))


# ── Extraction helpers ────────────────────────────────────────────────────────

def _split_messages(messages: list[dict[str, Any]]) -> tuple[str, list[dict[str, str]]]:
    """From an OpenAI message list, get (latest user message, prior history)."""
    latest_user = ""
    history: list[dict[str, str]] = []
    for m in messages:
        role, content = m.get("role"), m.get("content", "")
        if isinstance(content, list):  # OpenAI content-parts form
            content = " ".join(
                p.get("text", "") for p in content if isinstance(p, dict)
            )
        if role == "user":
            latest_user = content
        if role in ("user", "assistant"):
            history.append({"role": role, "content": content})
    # history excludes the final user turn (that's the "current message")
    if history and history[-1]["role"] == "user":
        history = history[:-1]
    return latest_user, history


def _extract_response_text(brain_json: dict[str, Any]) -> str:
    """
    The Brain's synthesized result can take a few shapes depending on the
    synthesis engine. Pull the human-facing text defensively.
    """
    result = brain_json.get("result", brain_json)
    if isinstance(result, dict):
        for key in ("response", "message", "text", "summary", "answer"):
            val = result.get(key)
            if isinstance(val, str) and val.strip():
                return val
        # nested {result: {response: ...}}
        inner = result.get("result")
        if isinstance(inner, dict):
            for key in ("response", "message", "text"):
                val = inner.get(key)
                if isinstance(val, str) and val.strip():
                    return val
    if isinstance(result, str):
        return result
    # last resort — an explanation summary is better than raw JSON
    expl = brain_json.get("explanation") or {}
    if isinstance(expl, dict) and expl.get("summary"):
        return expl["summary"]
    return "Sorry, I didn't quite catch that — could you say it another way?"


def _voice_turn_request_id(
    *,
    person_id: str,
    session_id: str,
    message: str,
    history: list[dict[str, str]],
    mode: str | None,
) -> str:
    """Return one retry-stable identity for a spoken user/assistant turn pair."""
    request_identity = json.dumps(
        {
            "person_id": person_id,
            "session_id": session_id,
            "history": history,
            "message": message,
            "mode": mode,
        },
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )
    return str(
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"starity:voice-turn:{request_identity}",
        )
    )


async def _stream_brain_fast(
    *,
    person_id: str,
    session_id: str,
    message: str,
    history: list[dict[str, str]],
    mode: str | None,
):
    """
    Low-latency path: stream the mentor's spoken reply from Brain's
    /v1/chat/completions endpoint, yielding text deltas as they arrive.
    """
    request_id = _voice_turn_request_id(
        person_id=person_id,
        session_id=session_id,
        message=message,
        history=history,
        mode=mode,
    )
    body = {
        "user_id": person_id or "anonymous",
        "message": message,
        "conversation_history": history,
        # Brain loads canonical grounding itself. Do not put a second Career-DNA
        # network dependency in front of its durable user-turn write.
        "career_dna_summary": "No Career DNA available yet.",
        "session_id": session_id,
        "mode": mode,
        "request_id": request_id,
    }
    url = _brain_url(config.BRAIN_CHAT_COMPLETIONS_PATH)
    async with httpx.AsyncClient(timeout=120) as client:
        async with client.stream(
            "POST",
            url,
            json=body,
            headers=_brain_headers(),
        ) as resp:
            status_code = int(getattr(resp, "status_code", 200))
            if status_code >= 400:
                try:
                    raw_body = await resp.aread()
                    error_body = json.loads(raw_body)
                except (AttributeError, TypeError, ValueError, json.JSONDecodeError):
                    error_body = {}
                detail = (
                    error_body.get("detail", error_body)
                    if isinstance(error_body, dict)
                    else {}
                )
                raise _structured_brain_failure(
                    detail,
                    request_id=request_id,
                    status_code=status_code,
                )
            async for line in resp.aiter_lines():
                if not line or not line.startswith("data:"):
                    continue
                data = line[len("data:"):].strip()
                if data == "[DONE]":
                    break
                try:
                    obj = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if obj.get("error"):
                    raise _structured_brain_failure(
                        obj,
                        request_id=request_id,
                    )
                delta = obj.get("delta")
                if delta:
                    yield delta


async def _call_brain(
    *,
    person_id: str,
    session_id: str,
    message: str,
    history: list[dict[str, str]],
    mode: str | None,
) -> str:
    career_dna_summary = await get_career_dna_summary(person_id)
    request_body = {
        "user_id": person_id or "anonymous",
        "surface": config.BRAIN_SURFACE,
        "brain": config.BRAIN_NAME,
        "request_type": config.MENTOR_REQUEST_TYPE,
        "session_id": session_id,
        "confidence_required": 0.7,
        "max_latency_ms": config.BRAIN_MAX_LATENCY_MS,
        "max_cost_usd": config.BRAIN_MAX_COST_USD,
        "payload": {
            "message": message,
            "conversation_history": history,
            "career_dna_summary": career_dna_summary,
            "mode": mode,
        },
    }
    async with httpx.AsyncClient(timeout=config.BRAIN_MAX_LATENCY_MS / 1000 + 5) as client:
        resp = await client.post(
            f"{config.BRAIN_API_URL}/brain/invoke",
            json=request_body,
            headers=_brain_headers(),
        )
        resp.raise_for_status()
        text = _extract_response_text(resp.json())
    # Expressive delivery hint for the TTS layer (no-op on the low-latency path).
    return annotate(text)


async def _record_brain_turn(
    *,
    person_id: str,
    session_id: str,
    role: str,
    text: str,
    request_id: str,
) -> None:
    """Persist a slow-path turn through Brain's existing idempotent endpoint."""
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.post(
            f"{config.BRAIN_API_URL}/brain/record-turn",
            json={
                "user_id": person_id,
                "role": role,
                "text": text,
                "surface": "voice",
                "session_id": session_id,
                "request_id": request_id,
            },
            headers=_brain_headers(),
        )
        response.raise_for_status()


# ── OpenAI-compatible chat completions (what ElevenLabs Custom LLM calls) ──────

def _openai_chunk(cid: str, created: int, model: str, delta: dict,
                  finish: str | None = None) -> str:
    payload = {
        "id": cid, "object": "chat.completion.chunk", "created": created, "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    return f"data: {json.dumps(payload)}\n\n"


def _openai_error(failure: BrainStreamFailure) -> str:
    return f"data: {json.dumps({'error': {'type': 'starity_voice_error', **failure.payload}})}\n\n"


def _opening_chunks(cid: str, created: int, model: str):
    """Chunks sent before Brain has produced anything.

    The provider reads time-to-first-token as the health of the LLM: ElevenLabs
    cascades to a backup model after `cascade_timeout_seconds` (8 s by default)
    and Brain's grounded reply routinely takes longer than that. A short buffer
    phrase, spoken while Brain works, keeps the turn inside that window and
    gives the caller an audible cue not to repeat themselves.
    """
    yield _openai_chunk(cid, created, model, {"role": "assistant"})
    phrase = config.VOICE_BUFFER_PHRASE
    if phrase:
        yield _openai_chunk(cid, created, model, {"content": phrase})


@router.post("/v1/chat/completions")
async def chat_completions(
    request: Request,
    x_person_id: Optional[str] = Header(default=None),
    x_session_id: Optional[str] = Header(default=None),
    x_session_token: Optional[str] = Header(default=None),
    x_coach_secret: Optional[str] = Header(default=None),
):
    # ── AuthN: only callers holding the shared secret may invoke the public bridge.
    # (Set BRIDGE_SHARED_SECRET and configure it as a custom header on the
    # ElevenLabs Custom LLM. Empty secret = disabled, for local dev only.)
    if (
        config.ENVIRONMENT in {"staging", "production"}
        and not config.BRIDGE_SHARED_SECRET
    ):
        return JSONResponse(
            {"error": "bridge_not_configured"},
            status_code=503,
        )
    if config.BRIDGE_SHARED_SECRET and not hmac.compare_digest(
        x_coach_secret or "",
        config.BRIDGE_SHARED_SECRET,
    ):
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    body = await request.json()
    messages = body.get("messages", [])
    stream = bool(body.get("stream", False))
    model = body.get("model", "genie-coach")
    mode = _extract_mode(body)

    # ── Identity: resolve an OPAQUE session token → person_id, server-side. We never
    # trust a client-supplied person_id unless the caller already passed the shared
    # secret (i.e. is trusted infrastructure).
    token = x_session_token or body.get("session_token") or body.get("user")
    if not token:
        # ElevenLabs forwards per-conversation data here (enable "Custom LLM extra
        # body" on the agent). We read several shapes defensively.
        for key in _EXTRA_BODY_KEYS:
            d = body.get(key)
            if isinstance(d, dict) and d.get("session_token"):
                token = d["session_token"]
                break
    if config.VOICE_DEBUG and not token:
        logger.info("bridge: no session_token found; incoming body keys=%s", list(body.keys()))
    session_record = await resolve_record(token) if token else None
    person_id = session_record.person_id if session_record else None
    if not person_id and x_person_id and config.BRIDGE_SHARED_SECRET:
        person_id = x_person_id  # trusted backend may name the person directly
    if not person_id:
        if config.ENVIRONMENT in {"staging", "production"}:
            return JSONResponse({"error": "invalid_session"}, status_code=401)
        person_id = config.VOICE_DEFAULT_PERSON_ID or "anonymous"
    session_id = (
        x_session_id
        or (session_record.session_id if session_record else "")
        or str(uuid.uuid4())
    )

    message, history = _split_messages(messages)
    voice_request_id = _voice_turn_request_id(
        person_id=person_id,
        session_id=session_id,
        message=message,
        history=history,
        mode=mode,
    )
    completion_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    created = int(time.time())
    FALLBACK = "I'm having trouble reaching my knowledge right now. Let's try that again in a moment."

    # Career Discovery owns a separate durable answer ledger and evidence-
    # grounded extraction pipeline. Never send these turns to the generic
    # onboarding prompt, which would reply conversationally without advancing
    # or completing the user's Career DNA session.
    if mode == "discovery":
        async def _discovery_answer() -> str:
            try:
                return await _handle_discovery(
                    person_id,
                    session_id,
                    message,
                    request_id=voice_request_id,
                )
            except BrainStreamFailure:
                raise
            except Exception as exc:  # noqa: BLE001 - sanitize boundary failures
                raise BrainStreamFailure(
                    code="discovery_message_unavailable",
                    message=_BRAIN_ERROR_MESSAGES["discovery_message_unavailable"],
                    request_id=voice_request_id,
                ) from exc

        if stream:
            async def _discovery_sse():
                for chunk in _opening_chunks(completion_id, created, model):
                    yield chunk
                try:
                    discovery_answer = await _discovery_answer()
                except BrainStreamFailure as exc:
                    logger.warning(
                        "voice discovery failed code=%s",
                        exc.payload["code"],
                    )
                    yield _openai_error(exc)
                    return
                yield _openai_chunk(
                    completion_id,
                    created,
                    model,
                    {"content": discovery_answer},
                )
                yield _openai_chunk(
                    completion_id,
                    created,
                    model,
                    {},
                    finish="stop",
                )
                yield "data: [DONE]\n\n"

            return StreamingResponse(
                _discovery_sse(),
                media_type="text/event-stream",
            )

        try:
            answer = await _discovery_answer()
        except BrainStreamFailure as exc:
            logger.warning(
                "voice discovery failed code=%s",
                exc.payload["code"],
            )
            return JSONResponse(
                {"error": {"type": "starity_voice_error", **exc.payload}},
                status_code=exc.status_code,
            )
        return JSONResponse({
            "id": completion_id,
            "object": "chat.completion",
            "created": created,
            "model": model,
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": answer},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        })

    # ── Fast path + streaming: forward mentor tokens as they generate (low latency) ──
    if config.VOICE_FAST_PATH and stream:
        async def _sse_stream():
            for chunk in _opening_chunks(completion_id, created, model):
                yield chunk
            try:
                async for delta in _stream_brain_fast(
                    person_id=person_id, session_id=session_id,
                    message=message, history=history, mode=mode,
                ):
                    yield _openai_chunk(completion_id, created, model, {"content": delta})
            except BrainStreamFailure as exc:
                logger.warning(
                    "fast brain stream failed code=%s",
                    exc.payload["code"],
                )
                yield _openai_error(exc)
                return
            except Exception as exc:  # noqa: BLE001 — never hang the voice loop
                logger.warning(
                    "fast brain stream failed error_type=%s",
                    type(exc).__name__,
                )
                yield _openai_error(
                    BrainStreamFailure(
                        code="brain_stream_unavailable",
                        message=(
                            "The voice coach is temporarily unavailable. "
                            "Please retry."
                        ),
                        request_id=voice_request_id,
                    )
                )
                return
            yield _openai_chunk(completion_id, created, model, {}, finish="stop")
            yield "data: [DONE]\n\n"

        return StreamingResponse(_sse_stream(), media_type="text/event-stream")

    # ── Otherwise compute a complete answer ──
    try:
        if config.VOICE_FAST_PATH:
            parts = [d async for d in _stream_brain_fast(
                person_id=person_id, session_id=session_id,
                message=message, history=history, mode=mode)]
            answer = annotate("".join(parts).strip()) or FALLBACK
        else:
            turn_request_id = _voice_turn_request_id(
                person_id=person_id,
                session_id=session_id,
                message=message,
                history=history,
                mode=mode,
            )
            # The full /brain/invoke path does not own coaching transcript
            # persistence. Record its user turn before model work and its
            # assistant turn only after a complete response. The browser must
            # not duplicate these writes from display callbacks.
            await _record_brain_turn(
                person_id=person_id,
                session_id=session_id,
                role="user",
                text=message,
                request_id=f"{turn_request_id}:user",
            )
            answer = await _call_brain(
                person_id=person_id, session_id=session_id,
                message=message, history=history, mode=mode,
            )
            await _record_brain_turn(
                person_id=person_id,
                session_id=session_id,
                role="assistant",
                text=answer,
                request_id=f"{turn_request_id}:assistant",
            )
    except BrainStreamFailure as exc:
        logger.warning("brain round-trip failed code=%s", exc.payload["code"])
        return JSONResponse(
            {"error": {"type": "starity_voice_error", **exc.payload}},
            status_code=exc.status_code,
        )
    except Exception as exc:  # noqa: BLE001 — never hang the voice loop
        logger.warning("brain round-trip failed error_type=%s", type(exc).__name__)
        failure = BrainStreamFailure(
            code="brain_stream_unavailable",
            message="The voice coach is temporarily unavailable. Please retry.",
            request_id=voice_request_id,
        )
        return JSONResponse(
            {"error": {"type": "starity_voice_error", **failure.payload}},
            status_code=503,
        )

    if not stream:
        return JSONResponse({
            "id": completion_id,
            "object": "chat.completion",
            "created": created,
            "model": model,
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": answer},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        })

    async def _sse():
        yield _openai_chunk(completion_id, created, model, {"role": "assistant"})
        yield _openai_chunk(completion_id, created, model, {"content": answer})
        yield _openai_chunk(completion_id, created, model, {}, finish="stop")
        yield "data: [DONE]\n\n"

    return StreamingResponse(_sse(), media_type="text/event-stream")


# ── Ported from Updated-Starity-Merged ──

def _extract_mode(body: dict[str, Any]) -> str | None:
    """Extract the bounded mode sent by the authenticated voice client.

    Discovery is intentionally distinct from Brain's onboarding prompt: it is
    handled by Career DNA's durable discovery workflow below. Mode is part of
    the retry identity so the same request cannot silently change workflows.
    """
    allowed = {
        "coach": None,
        "coaching": None,
        "onboarding": "onboarding",
        "discovery": "discovery",
    }
    for key in _EXTRA_BODY_KEYS:
        d = body.get(key)
        if not isinstance(d, dict):
            continue
        value = d.get("mode")
        if not isinstance(value, str):
            continue
        normalized = value.strip().lower()
        if normalized in allowed:
            return allowed[normalized]
    return None


def _discovery_start_request_id(person_id: str, voice_session_id: str) -> str:
    return str(
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"starity:voice-discovery-start:{person_id}:{voice_session_id}",
        )
    )


def _discovery_response_json(
    response: Any,
    *,
    request_id: str,
    interaction_stored: bool | None = None,
    trust_upstream_storage: bool = True,
) -> dict[str, Any]:
    """Validate one Career DNA response without reflecting provider output."""
    status_code = int(getattr(response, "status_code", 200))
    try:
        payload = response.json()
    except (AttributeError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise BrainStreamFailure(
            code="discovery_state_invalid",
            message=_BRAIN_ERROR_MESSAGES["discovery_state_invalid"],
            request_id=request_id,
            interaction_stored=interaction_stored,
        ) from exc
    if status_code >= 400:
        detail = payload.get("detail", payload) if isinstance(payload, dict) else {}
        if not trust_upstream_storage and isinstance(detail, dict):
            detail = {
                key: value
                for key, value in detail.items()
                if key != "interaction_stored"
            }
        raise _structured_discovery_failure(
            detail,
            request_id=request_id,
            status_code=status_code,
            interaction_stored=interaction_stored,
        )
    if not isinstance(payload, dict):
        raise BrainStreamFailure(
            code="discovery_state_invalid",
            message=_BRAIN_ERROR_MESSAGES["discovery_state_invalid"],
            request_id=request_id,
            interaction_stored=interaction_stored,
        )
    return payload


async def _active_discovery(
    person_id: str,
    *,
    request_id: str,
) -> dict[str, Any] | None:
    """Resolve shared discovery state; never rely on the voice worker process."""
    url = _career_dna_url(
        "career-dna/discovery/active/" + quote(person_id, safe="")
    )
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(
                url,
                params={"request_id_hint": request_id},
                headers=_brain_headers(),
            )
        result = _discovery_response_json(response, request_id=request_id)
    except BrainStreamFailure:
        raise
    except Exception as exc:
        raise BrainStreamFailure(
            code="discovery_recovery_unavailable",
            message=_BRAIN_ERROR_MESSAGES["discovery_recovery_unavailable"],
            request_id=request_id,
        ) from exc
    if result.get("active") is not True:
        return None
    session = result.get("session")
    if not isinstance(session, dict):
        raise BrainStreamFailure(
            code="discovery_state_invalid",
            message=_BRAIN_ERROR_MESSAGES["discovery_state_invalid"],
            request_id=request_id,
        )
    return session


async def _discovery_start(
    person_id: str,
    voice_session_id: str,
    *,
    request_id: str,
) -> dict[str, Any]:
    """Start or replay the session durably bound to this voice session."""
    url = _career_dna_url("career-dna/discovery/start")
    body = {
        "person_id": person_id,
        "request_id": _discovery_start_request_id(person_id, voice_session_id),
    }
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(
                url,
                json=body,
                headers=_brain_headers(),
            )
        # A start response describes its synthetic kickoff, not the current
        # spoken answer. Never report that kickoff as the user's durable input.
        return _discovery_response_json(
            response,
            request_id=request_id,
            interaction_stored=False,
            trust_upstream_storage=False,
        )
    except BrainStreamFailure:
        raise
    except Exception as exc:
        raise BrainStreamFailure(
            code="discovery_start_unavailable",
            message=_BRAIN_ERROR_MESSAGES["discovery_start_unavailable"],
            request_id=request_id,
            interaction_stored=False,
        ) from exc


async def _resolve_discovery(
    person_id: str,
    voice_session_id: str,
    *,
    request_id: str,
) -> dict[str, Any]:
    session = await _active_discovery(person_id, request_id=request_id)
    if session is not None:
        return session
    return await _discovery_start(
        person_id,
        voice_session_id,
        request_id=request_id,
    )


async def _discovery_message(
    discovery_session_id: str,
    user_message: str,
    *,
    request_id: str,
) -> dict[str, Any]:
    """Persist and process one exact spoken answer through Career Discovery."""
    url = _career_dna_url(
        "career-dna/discovery/"
        + quote(discovery_session_id, safe="")
        + "/message"
    )
    try:
        async with httpx.AsyncClient(timeout=120) as client:
            response = await client.post(
                url,
                json={"message": user_message, "request_id": request_id},
                headers=_brain_headers(),
            )
        return _discovery_response_json(response, request_id=request_id)
    except BrainStreamFailure:
        raise
    except Exception as exc:
        # The connection can fail after the server committed the answer. Keep
        # storage state unknown and reuse the same request_id on the next call.
        raise BrainStreamFailure(
            code="discovery_message_unavailable",
            message=_BRAIN_ERROR_MESSAGES["discovery_message_unavailable"],
            request_id=request_id,
        ) from exc


async def _discovery_complete(
    discovery_session_id: str,
    *,
    request_id: str,
) -> dict[str, Any]:
    """Run the idempotent evidence-grounded extraction and graph projection."""
    url = _career_dna_url(
        "career-dna/discovery/"
        + quote(discovery_session_id, safe="")
        + "/complete"
    )
    try:
        async with httpx.AsyncClient(timeout=120) as client:
            response = await client.post(url, headers=_brain_headers())
        result = _discovery_response_json(
            response,
            request_id=request_id,
            interaction_stored=True,
        )
    except BrainStreamFailure:
        raise
    except Exception as exc:
        raise BrainStreamFailure(
            code="discovery_completion_unavailable",
            message=_BRAIN_ERROR_MESSAGES["discovery_completion_unavailable"],
            request_id=request_id,
            interaction_stored=True,
        ) from exc
    if result.get("status") != "completed":
        raise BrainStreamFailure(
            code="discovery_extraction_failed",
            message=_BRAIN_ERROR_MESSAGES["discovery_extraction_failed"],
            request_id=request_id,
            status_code=502,
            interaction_stored=True,
        )
    return result


def _discovery_message_text(
    result: dict[str, Any],
    *,
    request_id: str,
    interaction_stored: bool,
) -> str:
    message = result.get("message")
    if isinstance(message, str) and message.strip():
        return message.strip()
    raise BrainStreamFailure(
        code="discovery_empty_response",
        message=_BRAIN_ERROR_MESSAGES["discovery_empty_response"],
        request_id=request_id,
        interaction_stored=interaction_stored,
    )


async def _handle_discovery(
    person_id: str,
    voice_session_id: str,
    message: str,
    *,
    request_id: str,
) -> str:
    """Route a voice turn through shared, durable Career Discovery state."""
    session = await _resolve_discovery(
        person_id,
        voice_session_id,
        request_id=request_id,
    )
    discovery_session_id = str(session.get("session_id") or "").strip()
    if not discovery_session_id:
        raise BrainStreamFailure(
            code="discovery_state_invalid",
            message=_BRAIN_ERROR_MESSAGES["discovery_state_invalid"],
            request_id=request_id,
        )

    exact_message = message.strip() if isinstance(message, str) else ""
    if not exact_message:
        return _discovery_message_text(
            session,
            request_id=request_id,
            interaction_stored=False,
        )

    result = await _discovery_message(
        discovery_session_id,
        exact_message,
        request_id=request_id,
    )
    answer = _discovery_message_text(
        result,
        request_id=request_id,
        interaction_stored=True,
    )
    if result.get("extraction_ready") or result.get("status") == "ready_to_complete":
        await _discovery_complete(
            discovery_session_id,
            request_id=request_id,
        )
        logger.info(
            "voice discovery completed person=%s session=%s",
            person_id,
            discovery_session_id,
        )
    return answer
