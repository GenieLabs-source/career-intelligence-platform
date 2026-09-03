from __future__ import annotations

import time
from typing import Any

import httpx

from ..config import config
from .base import KnowledgeDoc, VoiceProvider, VoiceSession


class ElevenLabsProvider(VoiceProvider):
    """
    Adapter for ElevenLabs Agents Platform (Custom LLM mode).

    Responsibilities here (the surface boundary):
      - mint a signed connection URL so the browser widget joins our agent,
      - synthesize scripted/async speech (audio-tag-capable v3 when expressive),
      - sync the domain knowledge base.

    The live STT + turn-taking + streaming TTS loop runs inside ElevenLabs;
    reasoning is delegated back to our Brain via the Custom LLM webhook.
    """

    name = "elevenlabs"

    def __init__(self) -> None:
        self._base = config.ELEVENLABS_BASE_URL.rstrip("/")

    def ready(self) -> bool:
        return bool(config.ELEVENLABS_API_KEY and config.ELEVENLABS_AGENT_ID)

    def _headers(self) -> dict[str, str]:
        return {"xi-api-key": config.ELEVENLABS_API_KEY}

    async def create_session(
        self, *, session_id: str, user_id: str, metadata: dict[str, Any] | None = None
    ) -> VoiceSession:
        """
        Request a signed URL for the configured agent. The browser SDK connects to
        this URL to start a private voice session. person_id travels in metadata so
        the Custom LLM webhook can scope the call to the right Career DNA.
        """
        if not self.ready() or not config.ELEVENLABS_AGENT_ID:
            # Skeleton-safe: return a stub session so the pipeline is exercisable
            # before credentials are wired.
            return VoiceSession(
                session_id=session_id,
                provider=self.name,
                connection_url=None,
                metadata={"stub": True, "reason": "ELEVENLABS_API_KEY/AGENT_ID not set"},
                expires_at=time.time() + config.SESSION_TTL_SECONDS,
            )

        url = f"{self._base}/v1/convai/conversation/get-signed-url"
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                resp = await client.get(
                    url,
                    headers=self._headers(),
                    params={"agent_id": config.ELEVENLABS_AGENT_ID},
                )
                resp.raise_for_status()
                signed = resp.json().get("signed_url")
        except httpx.HTTPStatusError as exc:
            # Common case: the API key lacks the `convai_write` permission needed to
            # mint a signed URL. Degrade gracefully with an actionable note instead
            # of 500-ing the whole session endpoint.
            note = f"ElevenLabs {exc.response.status_code}"
            try:
                detail = exc.response.json().get("detail", {})
                if isinstance(detail, dict) and detail.get("message"):
                    note = detail["message"]
            except Exception:
                pass
            return VoiceSession(
                session_id=session_id,
                provider=self.name,
                connection_url=None,
                metadata={"error": True, "reason": note, "user_id": user_id},
                expires_at=time.time() + config.SESSION_TTL_SECONDS,
            )
        except Exception as exc:  # noqa: BLE001 — network/unexpected
            return VoiceSession(
                session_id=session_id,
                provider=self.name,
                connection_url=None,
                metadata={"error": True, "reason": str(exc), "user_id": user_id},
                expires_at=time.time() + config.SESSION_TTL_SECONDS,
            )

        return VoiceSession(
            session_id=session_id,
            provider=self.name,
            connection_url=signed,
            metadata={"user_id": user_id, **(metadata or {})},
            expires_at=time.time() + config.SESSION_TTL_SECONDS,
        )

    async def tts(
        self, *, text: str, expressive: bool = False, voice_id: str | None = None
    ) -> bytes:
        voice = voice_id or config.ELEVENLABS_VOICE_ID
        if not self.ready() or not voice:
            raise RuntimeError(
                "ElevenLabs TTS unavailable: set ELEVENLABS_API_KEY and ELEVENLABS_VOICE_ID."
            )
        model = (
            config.ELEVENLABS_MODEL_EXPRESSIVE if expressive else config.ELEVENLABS_MODEL_LIVE
        )
        url = f"{self._base}/v1/text-to-speech/{voice}"
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                url,
                headers={**self._headers(), "accept": "audio/mpeg"},
                json={"text": text, "model_id": model},
            )
            resp.raise_for_status()
            return resp.content

    async def sync_knowledge_base(self, docs: list[KnowledgeDoc]) -> dict[str, Any]:
        if not self.ready():
            return {"synced": 0, "skipped": len(docs), "reason": "no ELEVENLABS_API_KEY"}
        synced, errors = 0, []
        async with httpx.AsyncClient(timeout=30) as client:
            for doc in docs:
                try:
                    if doc.url:
                        payload = {"url": doc.url, "name": doc.title}
                        endpoint = f"{self._base}/v1/convai/knowledge-base/url"
                    else:
                        payload = {"text": doc.content or "", "name": doc.title}
                        endpoint = f"{self._base}/v1/convai/knowledge-base/text"
                    r = await client.post(endpoint, headers=self._headers(), json=payload)
                    r.raise_for_status()
                    synced += 1
                except Exception as exc:  # noqa: BLE001 — best-effort sync
                    errors.append({"doc_id": doc.doc_id, "error": str(exc)})
        return {"synced": synced, "errors": errors}
