from __future__ import annotations

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from .config import config
from .providers.registry import get_provider
from .orchestration.brain_bridge import router as brain_bridge_router
from .session.manager import mint_session_token, verify_session_token, SessionError

app = FastAPI(
    title="Job Genie — Voice Agent Service",
    description="Surface-boundary voice layer for the Genie Coach. "
                "STT/TTS/turn-taking is delegated to a swappable VoiceProvider; "
                "all reasoning stays in the Brain via the Custom LLM bridge.",
    version="0.1.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],   # tighten to the SaaS origin in production
    allow_methods=["*"],
    allow_headers=["*"],
)

# The OpenAI-compatible endpoint ElevenLabs "Custom LLM" mode calls.
app.include_router(brain_bridge_router)


@app.get("/health")
async def health():
    provider = get_provider()
    return {
        "status": "ok",
        "service": "voice_agent_service",
        "provider": provider.name,
        "provider_ready": provider.ready(),
    }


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
            allowance = r.json() if r.status_code == 200 else {"allowed": True}
    except Exception:
        allowance = {"allowed": True}  # fail-open if billing is unreachable
    if not allowance.get("allowed", True):
        return {
            "session_token": None, "session_id": None, "provider": get_provider().name,
            "connection_url": None, "connection_token": None,
            "provider_note": (
                "Voice coaching is available on Premium and Pro — upgrade to talk."
                if not allowance.get("limit")
                else f"You've used your {allowance.get('limit')} free voice minutes — upgrade to Premium for more."
                if allowance.get("plan", "free") == "free"
                else "You've used your monthly voice minutes — they reset next month, or go Pro for unlimited voice."),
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


@app.get("/voice/session/verify")
async def verify_session(token: str):
    try:
        claims = verify_session_token(token)
    except SessionError as exc:
        raise HTTPException(status_code=401, detail=str(exc))
    return {"valid": True, "user_id": claims.user_id, "session_id": claims.session_id}
