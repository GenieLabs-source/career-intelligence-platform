from __future__ import annotations

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

import time as _time

from .config import config
from .providers.registry import get_provider
from .orchestration.brain_bridge import router as brain_bridge_router
from .session.manager import mint_session_token, verify_session_token, SessionError

_active_voice_sessions: dict[str, dict] = {}

app = FastAPI(
    title="Job Genie — Voice Agent Service",
    description="Surface-boundary voice layer for the Genie Coach. "
                "STT/TTS/turn-taking is delegated to a swappable VoiceProvider; "
                "all reasoning stays in the Brain via the Custom LLM bridge.",
    version="0.1.0",
)

import os as _os

_cors_raw = _os.environ.get("CORS_ALLOWED_ORIGINS", "http://localhost:3000")
_cors_origins = [o.strip() for o in _cors_raw.split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Person-Id", "X-Session-Id",
                   "X-Session-Token", "X-Coach-Secret"],
)

# The OpenAI-compatible endpoint ElevenLabs "Custom LLM" mode calls.
app.include_router(brain_bridge_router)


@app.get("/health")
async def health():
    return {"status": "ok", "service": "voice_agent_service"}


# ── Session handoff from the SaaS ─────────────────────────────────────────────

class StartSessionRequest(BaseModel):
    # In production this endpoint sits behind the SaaS's own auth; user_id is the
    # authenticated person_id the SaaS vouches for.
    user_id: str


@app.post("/voice/session/start")
async def start_session(req: StartSessionRequest):
    """
    Called by the SaaS backend once the user is authenticated. Returns a signed
    session token plus a provider connection handle for the browser widget.
    """
    # Plan gate: only Premium/Pro (with minutes remaining) may start a voice call.
    import httpx as _httpx
    import uuid as _uuid
    from .session.store import mint as mint_opaque

    try:
        async with _httpx.AsyncClient(timeout=6) as client:
            r = await client.get(f"{config.BRAIN_API_URL}/billing/voice-allowance/{req.user_id}")
            if r.status_code == 200:
                allowance = r.json()
            else:
                allowance = {"allowed": False, "reason": "billing_unavailable"}
    except Exception:
        allowance = {"allowed": False, "reason": "billing_unavailable"}
    if not allowance.get("allowed", False):
        if allowance.get("reason") == "billing_unavailable":
            note = "Voice is temporarily unavailable — please try again in a moment."
        elif not allowance.get("limit"):
            note = "Voice coaching is available on Premium and Pro — upgrade to talk."
        elif allowance.get("plan", "free") == "free":
            note = f"You've used your {allowance.get('limit')} free voice minutes — upgrade to Premium for more."
        else:
            note = "You've used your monthly voice minutes — they reset next month, or go Pro for unlimited voice."
        return {
            "session_token": None, "session_id": None, "provider": get_provider().name,
            "connection_url": None, "connection_token": None,
            "provider_note": note,
            "voice_allowed": False, "remaining_minutes": allowance.get("remaining", 0),
        }

    from .knowledge.retriever import get_career_dna_summary

    token = await mint_opaque(req.user_id)
    session_id = str(_uuid.uuid4())
    provider = get_provider()
    session = await provider.create_session(
        session_id=session_id,
        user_id=req.user_id,
        metadata={"session_token": token},
    )
    career_dna = await get_career_dna_summary(req.user_id)

    # Fetch recent conversation so the voice agent has context on reconnect
    conversation_context = ""
    try:
        async with _httpx.AsyncClient(timeout=6) as client:
            r = await client.get(f"{config.BRAIN_API_URL}/brain/history/{req.user_id}")
            if r.status_code == 200:
                turns = r.json().get("turns", [])
                recent = turns[-10:] if len(turns) > 10 else turns
                if recent:
                    lines = []
                    for t in recent:
                        role = "User" if t.get("role") == "user" else "Coach"
                        lines.append(f"{role}: {t.get('text', '')}")
                    conversation_context = "\n".join(lines)
    except Exception:
        pass

    _active_voice_sessions[session_id] = {
        "user_id": req.user_id,
        "started_at": _time.time(),
    }

    return {
        "session_token": token,
        "session_id": session_id,
        "provider": session.provider,
        "connection_url": session.connection_url,
        "connection_token": session.connection_token,
        "provider_note": session.metadata.get("reason"),
        "voice_allowed": True,
        "remaining_minutes": allowance.get("remaining"),
        "career_dna_summary": career_dna,
        "conversation_context": conversation_context,
    }


class EndSessionRequest(BaseModel):
    session_id: str


@app.post("/voice/session/end")
async def end_session(req: EndSessionRequest):
    state = _active_voice_sessions.pop(req.session_id, None)
    if not state:
        return {"ok": False, "reason": "unknown_session"}
    elapsed = _time.time() - state["started_at"]
    minutes = elapsed / 60.0
    import httpx as _httpx
    try:
        async with _httpx.AsyncClient(timeout=6) as client:
            await client.post(
                f"{config.BRAIN_API_URL}/billing/voice-usage",
                json={"user_id": state["user_id"], "minutes": minutes},
            )
    except Exception:
        pass
    return {"ok": True, "minutes": round(minutes, 2), "user_id": state["user_id"]}


@app.get("/voice/session/verify")
async def verify_session(token: str):
    try:
        claims = verify_session_token(token)
    except SessionError as exc:
        raise HTTPException(status_code=401, detail=str(exc))
    return {"valid": True, "user_id": claims.user_id, "session_id": claims.session_id}
