from __future__ import annotations

import json
import logging
import time
import uuid
from typing import Any, Optional

logger = logging.getLogger("voice_agent.brain_bridge")

import httpx
from fastapi import APIRouter, Header, Request
from fastapi.responses import StreamingResponse, JSONResponse

from ..config import config
from ..knowledge.retriever import get_career_dna_summary
from ..audio_tags.tagger import annotate
from ..session.store import resolve as resolve_session

router = APIRouter()

# Maps voice session_id → career_dna_service discovery session_id.
# Kept in-memory; voice sessions are short-lived (30 min TTL).
_discovery_sessions: dict[str, dict] = {}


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


def _extract_mode(body: dict[str, Any]) -> str | None:
    """Extract voice mode from ElevenLabs dynamic_variables or custom_llm_extra_body."""
    for key in ("custom_llm_extra_body", "extra_body", "dynamic_variables"):
        d = body.get(key)
        if isinstance(d, dict) and d.get("mode"):
            return d["mode"]
    return None


# ── Discovery pipeline routing ────────────────────────────────────────────────

async def _discovery_start(person_id: str, voice_session_id: str) -> dict:
    """Start a new discovery session via career_dna_service."""
    career_dna = await get_career_dna_summary(person_id)
    has_resume = career_dna and career_dna != "No Career DNA available yet."

    body: dict[str, Any] = {"person_id": person_id}
    if has_resume:
        body["career_dna_summary"] = career_dna

    url = f"{config.CAREER_DNA_SERVICE_URL}/career-dna/discovery/start"
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(url, json=body)
        resp.raise_for_status()
        result = resp.json()

    _discovery_sessions[voice_session_id] = {
        "discovery_session_id": result["session_id"],
        "person_id": person_id,
        "turn": result.get("turn", 1),
        "max_turns": result.get("max_turns", 15),
    }
    return result


async def _discovery_message(voice_session_id: str, user_message: str) -> dict:
    """Send a user message to an active discovery session."""
    state = _discovery_sessions.get(voice_session_id)
    if not state:
        raise ValueError("No active discovery session")

    discovery_sid = state["discovery_session_id"]
    url = f"{config.CAREER_DNA_SERVICE_URL}/career-dna/discovery/{discovery_sid}/message"
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(url, json={"message": user_message})
        resp.raise_for_status()
        result = resp.json()

    state["turn"] = result.get("turn", state["turn"] + 1)
    state["max_turns"] = result.get("max_turns", state["max_turns"])

    if result.get("extraction_ready") or result.get("status") == "ready_to_complete":
        try:
            await _discovery_complete(voice_session_id)
        except Exception as exc:
            logger.warning("auto-complete discovery failed: %s", exc)

    return result


async def _discovery_complete(voice_session_id: str) -> dict:
    """Complete a discovery session — triggers extraction and Neo4j write."""
    state = _discovery_sessions.get(voice_session_id)
    if not state:
        raise ValueError("No active discovery session")

    discovery_sid = state["discovery_session_id"]
    url = f"{config.CAREER_DNA_SERVICE_URL}/career-dna/discovery/{discovery_sid}/complete"
    async with httpx.AsyncClient(timeout=60) as client:
        resp = await client.post(url)
        resp.raise_for_status()
        result = resp.json()

    logger.info("discovery completed for person=%s session=%s",
                state["person_id"], discovery_sid)
    return result


async def _handle_discovery(
    person_id: str, voice_session_id: str, message: str
) -> str:
    """Route a voice turn through the discovery pipeline, return the AI's response text."""
    state = _discovery_sessions.get(voice_session_id)

    if not state:
        result = await _discovery_start(person_id, voice_session_id)
        return result.get("message", "Let's start your career discovery.")

    result = await _discovery_message(voice_session_id, message)
    return result.get("message", "Could you say that again?")


# ── Coaching path (existing) ─────────────────────────────────────────────────

async def _stream_brain_fast(*, person_id: str, session_id: str, message: str,
                             history: list[dict[str, str]]):
    """
    Low-latency path: stream the mentor's spoken reply from the brain's
    /brain/converse/stream endpoint, yielding text deltas as they arrive.
    """
    career_dna_summary = await get_career_dna_summary(person_id)
    body = {
        "user_id": person_id or "anonymous",
        "message": message,
        "conversation_history": history,
        "career_dna_summary": career_dna_summary,
        "session_id": session_id,
    }
    url = f"{config.BRAIN_API_URL}{config.BRAIN_CONVERSE_STREAM_PATH}"
    async with httpx.AsyncClient(timeout=120) as client:
        async with client.stream("POST", url, json=body) as resp:
            resp.raise_for_status()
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
                delta = obj.get("delta")
                if delta:
                    yield delta


async def _call_brain(*, person_id: str, session_id: str, message: str,
                      history: list[dict[str, str]]) -> str:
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
        },
    }
    async with httpx.AsyncClient(timeout=config.BRAIN_MAX_LATENCY_MS / 1000 + 5) as client:
        resp = await client.post(
            f"{config.BRAIN_API_URL}/brain/invoke", json=request_body
        )
        resp.raise_for_status()
        text = _extract_response_text(resp.json())
    # Expressive delivery hint for the TTS layer (no-op on the low-latency path).
    return annotate(text)


# ── OpenAI-compatible chat completions (what ElevenLabs Custom LLM calls) ──────

def _openai_chunk(cid: str, created: int, model: str, delta: dict,
                  finish: str | None = None) -> str:
    payload = {
        "id": cid, "object": "chat.completion.chunk", "created": created, "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    return f"data: {json.dumps(payload)}\n\n"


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
    if config.BRIDGE_SHARED_SECRET and x_coach_secret != config.BRIDGE_SHARED_SECRET:
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    body = await request.json()
    messages = body.get("messages", [])
    stream = bool(body.get("stream", False))
    model = body.get("model", "genie-coach")

    # ── Identity: resolve an OPAQUE session token → person_id, server-side. We never
    # trust a client-supplied person_id unless the caller already passed the shared
    # secret (i.e. is trusted infrastructure).
    token = x_session_token or body.get("session_token") or body.get("user")
    if not token:
        # ElevenLabs forwards per-conversation data here (enable "Custom LLM extra
        # body" on the agent). We read several shapes defensively.
        for key in ("custom_llm_extra_body", "extra_body", "dynamic_variables"):
            d = body.get(key)
            if isinstance(d, dict) and d.get("session_token"):
                token = d["session_token"]
                break
    if config.VOICE_DEBUG and not token:
        logger.info("bridge: no session_token found; incoming body keys=%s", list(body.keys()))
    person_id = await resolve_session(token) if token else None
    if not person_id and x_person_id and config.BRIDGE_SHARED_SECRET:
        person_id = x_person_id  # trusted backend may name the person directly
    if not person_id:
        person_id = config.VOICE_DEFAULT_PERSON_ID or "anonymous"  # dev fallback only
    session_id = x_session_id or str(uuid.uuid4())

    message, history = _split_messages(messages)
    completion_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    created = int(time.time())
    FALLBACK = "I'm having trouble reaching my knowledge right now. Let's try that again in a moment."

    # ── Discovery mode: route through career_dna_service discovery pipeline ──
    mode = _extract_mode(body)
    if mode == "discovery":
        try:
            answer = await _handle_discovery(person_id, session_id, message)
        except Exception as exc:
            logger.warning("discovery failed person=%s: %s", person_id, exc)
            answer = FALLBACK

        if not stream:
            return JSONResponse({
                "id": completion_id, "object": "chat.completion",
                "created": created, "model": model,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": answer}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            })

        async def _discovery_sse():
            yield _openai_chunk(completion_id, created, model, {"role": "assistant"})
            yield _openai_chunk(completion_id, created, model, {"content": answer})
            yield _openai_chunk(completion_id, created, model, {}, finish="stop")
            yield "data: [DONE]\n\n"

        return StreamingResponse(_discovery_sse(), media_type="text/event-stream")

    # ── Coaching mode (default): fast path + streaming ──
    if config.VOICE_FAST_PATH and stream:
        async def _sse_stream():
            yield _openai_chunk(completion_id, created, model, {"role": "assistant"})
            got_any = False
            try:
                async for delta in _stream_brain_fast(
                    person_id=person_id, session_id=session_id,
                    message=message, history=history,
                ):
                    got_any = True
                    yield _openai_chunk(completion_id, created, model, {"content": delta})
            except Exception as exc:  # noqa: BLE001 — never hang the voice loop
                logger.warning("fast brain stream failed person=%s: %s", person_id, exc)
                if not got_any:
                    yield _openai_chunk(completion_id, created, model, {"content": FALLBACK})
            yield _openai_chunk(completion_id, created, model, {}, finish="stop")
            yield "data: [DONE]\n\n"

        return StreamingResponse(_sse_stream(), media_type="text/event-stream")

    # ── Otherwise compute a complete answer ──
    try:
        if config.VOICE_FAST_PATH:
            parts = [d async for d in _stream_brain_fast(
                person_id=person_id, session_id=session_id,
                message=message, history=history)]
            answer = annotate("".join(parts).strip()) or FALLBACK
        else:
            answer = await _call_brain(
                person_id=person_id, session_id=session_id,
                message=message, history=history,
            )
    except Exception as exc:  # noqa: BLE001 — never hang the voice loop
        logger.warning("brain round-trip failed for person=%s session=%s: %s",
                       person_id, session_id, exc)
        answer = FALLBACK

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
