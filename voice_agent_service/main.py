from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
import hmac
import logging
import time

import httpx
from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .config import config
from .providers.registry import get_provider
from .orchestration.brain_bridge import router as brain_bridge_router
from .session.store import (
    PendingFinalization,
    PersonErasedError,
    SessionStoreUnavailableError,
)
from .session.store import backend_ready as finalization_backend_ready
from .session.store import complete_finalization, handoff_finalization
from .session.store import mint as mint_session
from .session.store import pending_finalizations
from .session.store import resolve_record, revoke


logger = logging.getLogger("voice_agent_service")
_finalization_task: asyncio.Task | None = None


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    global _finalization_task
    if _finalization_task is None or _finalization_task.done():
        _finalization_task = asyncio.create_task(_finalization_loop())
    try:
        yield
    finally:
        if _finalization_task is not None:
            _finalization_task.cancel()
            with suppress(asyncio.CancelledError):
                await _finalization_task
            _finalization_task = None


app = FastAPI(
    title="Job Genie — Voice Agent Service",
    description="Surface-boundary voice layer for the Genie Coach. "
                "STT/TTS/turn-taking is delegated to a swappable VoiceProvider; "
                "all reasoning stays in the Brain via the Custom LLM bridge.",
    version="0.1.0",
    lifespan=_lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=list(config.CORS_ALLOWED_ORIGINS),
    allow_methods=["*"],
    allow_headers=["*"],
)

# The OpenAI-compatible endpoint ElevenLabs "Custom LLM" mode calls.
app.include_router(brain_bridge_router)


def _brain_headers() -> dict[str, str]:
    if not config.BRAIN_INTERNAL_SHARED_SECRET:
        return {}
    return {
        "X-Brain-Internal-Secret": config.BRAIN_INTERNAL_SHARED_SECRET,
    }


async def _brain_dependency_ready() -> bool:
    try:
        async with httpx.AsyncClient(timeout=2) as client:
            response = await client.get(f"{config.BRAIN_API_URL}/ready")
            return response.status_code == 200
    except Exception:
        return False


async def _deliver_usage(finalization: PendingFinalization) -> bool:
    async with httpx.AsyncClient(timeout=6) as client:
        response = await client.post(
            f"{config.BRAIN_API_URL}/billing/voice-usage",
            json={
                "user_id": finalization.person_id,
                "session_id": finalization.session_id,
                "minutes": finalization.minutes,
            },
            headers=_brain_headers(),
        )
        response.raise_for_status()
        return bool(response.json().get("recorded"))


async def _retry_pending_usage_once(*, limit: int = 50) -> int:
    completed = 0
    for finalization in await pending_finalizations(limit=limit):
        try:
            await _deliver_usage(finalization)
            await complete_finalization(finalization.session_id)
            completed += 1
        except Exception as exc:
            logger.warning(
                "Voice usage finalization retry failed session=%s error=%s",
                finalization.session_id,
                type(exc).__name__,
            )
    return completed


async def _finalization_loop() -> None:
    interval = max(5, config.VOICE_FINALIZATION_RETRY_SECONDS)
    while True:
        try:
            await _retry_pending_usage_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "Voice finalization worker failed error=%s",
                type(exc).__name__,
            )
        await asyncio.sleep(interval)


@app.get("/health")
async def health():
    provider = get_provider()
    return {
        "status": "ok",
        "service": "voice_agent_service",
        "provider": provider.name,
        "provider_ready": provider.ready(),
    }


@app.get("/ready")
async def readiness():
    provider_ready = get_provider().ready()
    finalization_ready = await finalization_backend_ready()
    brain_ready = await _brain_dependency_ready()
    production_ready = bool(
        provider_ready
        and config.VOICE_SESSION_SHARED_SECRET
        and config.BRIDGE_SHARED_SECRET
        and config.BRAIN_INTERNAL_SHARED_SECRET
    )
    config_ready = (
        production_ready
        if config.ENVIRONMENT in {"staging", "production"}
        else True
    )
    ready = bool(config_ready and finalization_ready and brain_ready)
    payload = {
        "status": "ready" if ready else "not_ready",
        "service": "voice_agent_service",
        "provider_ready": provider_ready,
        "finalization_store_ready": finalization_ready,
        "brain_ready": brain_ready,
    }
    if not ready:
        return JSONResponse(content=payload, status_code=503)
    return payload


# ── Session handoff from the SaaS ─────────────────────────────────────────────

class StartSessionRequest(BaseModel):
    # In production this endpoint sits behind the SaaS's own auth; user_id is the
    # authenticated person_id the SaaS vouches for.
    user_id: str = Field(min_length=1, max_length=200)


@app.post("/voice/session/start")
async def start_session(
    req: StartSessionRequest,
    x_voice_session_secret: str = Header(default=""),
):
    """
    Called by the SaaS backend once the user is authenticated. Returns an opaque,
    short-lived session token plus a provider connection handle for the browser.
    """
    import uuid as _uuid

    if (
        config.ENVIRONMENT in {"staging", "production"}
        and not config.VOICE_SESSION_SHARED_SECRET
    ):
        raise HTTPException(
            status_code=503,
            detail="VOICE_SESSION_SHARED_SECRET must be configured",
        )
    if config.VOICE_SESSION_SHARED_SECRET and not hmac.compare_digest(
        x_voice_session_secret,
        config.VOICE_SESSION_SHARED_SECRET,
    ):
        raise HTTPException(status_code=401, detail="invalid voice session credential")

    try:
        async with httpx.AsyncClient(timeout=6) as client:
            r = await client.get(
                f"{config.BRAIN_API_URL}/billing/voice-allowance/{req.user_id}",
                headers=_brain_headers(),
            )
            r.raise_for_status()
            allowance = r.json()
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail="voice allowance service unavailable",
        ) from exc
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

    session_id = str(_uuid.uuid4())
    try:
        token = await mint_session(req.user_id, session_id=session_id)
    except PersonErasedError as exc:
        raise HTTPException(status_code=410, detail="account has been erased") from exc
    except SessionStoreUnavailableError as exc:
        raise HTTPException(
            status_code=503,
            detail="voice session storage is unavailable",
        ) from exc
    provider = get_provider()
    try:
        session = await provider.create_session(
            session_id=session_id,
            user_id=req.user_id,
            metadata={"session_token": token},
        )
    except Exception as exc:
        await revoke(token)
        raise HTTPException(
            status_code=503,
            detail="voice provider session could not be created",
        ) from exc
    if not session.connection_url:
        await revoke(token)
        return {
            "session_token": None,
            "session_id": None,
            "provider": session.provider,
            "connection_url": None,
            "connection_token": None,
            "provider_note": session.metadata.get("reason"),
            "voice_allowed": True,
            "remaining_minutes": allowance.get("remaining"),
        }
    career_dna = await get_career_dna_summary(req.user_id)

    # Fetch recent conversation so the voice agent has context on reconnect
    conversation_context = ""
    try:
        async with httpx.AsyncClient(timeout=6) as client:
            r = await client.get(
                f"{config.BRAIN_API_URL}/brain/history/{req.user_id}",
                headers=_brain_headers(),
            )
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


def _bearer_session_token(authorization: str) -> str:
    scheme, separator, credential = authorization.partition(" ")
    if (
        not separator
        or scheme.lower() != "bearer"
        or not credential.strip()
        or " " in credential.strip()
    ):
        raise HTTPException(
            status_code=401,
            detail="voice session bearer token required",
        )
    return credential.strip()


@app.get("/voice/session/verify")
async def verify_session(authorization: str = Header(default="")):
    token = _bearer_session_token(authorization)
    record = await resolve_record(token)
    if record is None:
        raise HTTPException(status_code=401, detail="invalid or expired session")
    return {
        "valid": True,
        "user_id": record.person_id,
        "session_id": record.session_id,
    }


class EndSessionRequest(BaseModel):
    user_id: str = Field(min_length=1, max_length=200)
    session_token: str = Field(min_length=1)


@app.post("/voice/session/end")
async def end_session(
    req: EndSessionRequest,
    x_voice_session_secret: str = Header(default=""),
):
    if (
        config.ENVIRONMENT in {"staging", "production"}
        and not config.VOICE_SESSION_SHARED_SECRET
    ):
        raise HTTPException(
            status_code=503,
            detail="VOICE_SESSION_SHARED_SECRET must be configured",
        )
    if config.VOICE_SESSION_SHARED_SECRET and not hmac.compare_digest(
        x_voice_session_secret,
        config.VOICE_SESSION_SHARED_SECRET,
    ):
        raise HTTPException(status_code=401, detail="invalid voice session credential")
    record = await resolve_record(req.session_token)
    if record is None:
        raise HTTPException(status_code=401, detail="invalid or expired session")
    if record.person_id != req.user_id:
        raise HTTPException(status_code=403, detail="voice session belongs to another user")

    elapsed_minutes = max(1.0 / 60.0, (time.time() - record.issued_at) / 60.0)
    try:
        finalization = await handoff_finalization(
            req.session_token,
            record,
            minutes=elapsed_minutes,
        )
    except PersonErasedError as exc:
        raise HTTPException(status_code=410, detail="account has been erased") from exc
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail="voice session could not be finalized",
        ) from exc

    usage_recorded = False
    usage_pending = True
    try:
        usage_recorded = await _deliver_usage(finalization)
        await complete_finalization(finalization.session_id)
        usage_pending = False
    except Exception as exc:
        logger.warning(
            "Voice usage queued for retry session=%s error=%s",
            finalization.session_id,
            type(exc).__name__,
        )
    return {
        "ended": True,
        "session_id": record.session_id,
        "minutes": finalization.minutes,
        "usage_recorded": usage_recorded,
        "usage_pending": usage_pending,
    }
