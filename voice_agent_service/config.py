from __future__ import annotations

import os


class Config:
    """
    Environment-driven config. Nothing secret is hardcoded.
    Missing keys degrade gracefully so the skeleton boots without credentials.
    """

    # ── Upstream services (internal Docker network) ───────────────────────────
    BRAIN_API_URL = os.environ.get("BRAIN_API_URL", "http://brain_api:8000")
    CAREER_DNA_SERVICE_URL = os.environ.get(
        "CAREER_DNA_SERVICE_URL", "http://career_dna_service:8001"
    )
    ENVIRONMENT = os.environ.get("BRAIN_ENV", "development").strip().lower()
    CORS_ALLOWED_ORIGINS = tuple(
        origin.strip()
        for origin in os.environ.get(
            "VOICE_CORS_ALLOWED_ORIGINS",
            "http://localhost:3000,http://127.0.0.1:3000",
        ).split(",")
        if origin.strip()
    )

    # ── Voice provider selection (plug-and-play) ──────────────────────────────
    # The bundled browser transport currently speaks ElevenLabs' signed-URL
    # protocol. Google remains available for server-managed STT/TTS callers.
    VOICE_PROVIDER = os.environ.get("VOICE_PROVIDER", "elevenlabs")

    # ── ElevenLabs ────────────────────────────────────────────────────────────
    ELEVENLABS_API_KEY = os.environ.get("ELEVENLABS_API_KEY", "")
    ELEVENLABS_AGENT_ID = os.environ.get("ELEVENLABS_AGENT_ID", "")
    # Warm coaching voice id (set once a voice is chosen in Phase 0 spike).
    ELEVENLABS_VOICE_ID = os.environ.get("ELEVENLABS_VOICE_ID", "")
    # Live turns: low-latency Flash. Scripted moments can override to v3.
    ELEVENLABS_MODEL_LIVE = os.environ.get("ELEVENLABS_MODEL_LIVE", "eleven_flash_v2_5")
    ELEVENLABS_MODEL_EXPRESSIVE = os.environ.get(
        "ELEVENLABS_MODEL_EXPRESSIVE", "eleven_v3"
    )
    ELEVENLABS_BASE_URL = os.environ.get(
        "ELEVENLABS_BASE_URL", "https://api.elevenlabs.io"
    )

    # ── Google Cloud ────────────────────────────────────────────────────────
    GOOGLE_APPLICATION_CREDENTIALS = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "")
    GOOGLE_PROJECT_ID = os.environ.get("GOOGLE_PROJECT_ID", "")
    GOOGLE_VOICE_NAME = os.environ.get("GOOGLE_VOICE_NAME", "en-US-Chirp3-HD-Achernar")
    GOOGLE_LANGUAGE_CODE = os.environ.get("GOOGLE_LANGUAGE_CODE", "en-US")

    # ── Session auth handoff from the SaaS ────────────────────────────────────
    SESSION_TTL_SECONDS = int(os.environ.get("SESSION_TTL_SECONDS", "1800"))
    VOICE_FINALIZATION_TTL_SECONDS = int(
        os.environ.get("VOICE_FINALIZATION_TTL_SECONDS", "604800")
    )
    VOICE_FINALIZATION_RETRY_SECONDS = int(
        os.environ.get("VOICE_FINALIZATION_RETRY_SECONDS", "15")
    )
    REDIS_URL = os.environ.get("REDIS_URL", "")
    VOICE_SESSION_SHARED_SECRET = os.environ.get("VOICE_SESSION_SHARED_SECRET", "")
    BRAIN_INTERNAL_SHARED_SECRET = os.environ.get("BRAIN_INTERNAL_SHARED_SECRET", "")

    # Shared secret the ElevenLabs Custom LLM must send (custom header) so random
    # callers to the public bridge URL can't invoke the coach. Empty = disabled (dev).
    BRIDGE_SHARED_SECRET = os.environ.get("BRIDGE_SHARED_SECRET", "")
    VOICE_DEBUG = os.environ.get("VOICE_DEBUG", "false").lower() == "true"

    # ── Brain invoke defaults ─────────────────────────────────────────────────
    MENTOR_REQUEST_TYPE = "mentor_session"
    BRAIN_SURFACE = "web_app"          # OrchestratorRequest.surface
    BRAIN_NAME = "candidate"           # OrchestratorRequest.brain
    BRAIN_MAX_LATENCY_MS = int(os.environ.get("BRAIN_MAX_LATENCY_MS", "8000"))
    BRAIN_MAX_COST_USD = float(os.environ.get("BRAIN_MAX_COST_USD", "0.50"))

    # ── Voice fast path ───────────────────────────────────────────────────────
    # When true, live turns use the brain's streaming mentor-only endpoint
    # (fast + low latency). When false, fall back to the full /brain/invoke
    # pipeline (auditor + synthesis) — higher quality, much higher latency.
    VOICE_FAST_PATH = os.environ.get("VOICE_FAST_PATH", "true").lower() == "true"
    # Spoken at once on streamed turns so the provider hears a first token well
    # inside its cascade timeout (ElevenLabs: 8 s by default) while Brain
    # assembles the grounded reply. Empty disables it.
    VOICE_BUFFER_PHRASE = os.environ.get(
        "VOICE_BUFFER_PHRASE", "Let me think about that... "
    )
    # Voice reasoning is exposed by Brain at its chat-completions route.  Keep
    # the provider-facing bridge in this service; this is the private upstream
    # route used after the opaque voice session has been resolved.
    BRAIN_CHAT_COMPLETIONS_PATH = "/v1/chat/completions"

    # Fallback candidate the voice call maps to when the caller (ElevenLabs) doesn't
    # pass a person id. For multi-user prod, pass a real person_id per session
    # (X-Person-Id header / OpenAI `user` field) instead of relying on this.
    VOICE_DEFAULT_PERSON_ID = os.environ.get("VOICE_DEFAULT_PERSON_ID", "")

    @classmethod
    def provider_ready(cls) -> bool:
        if cls.VOICE_PROVIDER == "elevenlabs":
            return bool(cls.ELEVENLABS_API_KEY and cls.ELEVENLABS_AGENT_ID)
        if cls.VOICE_PROVIDER == "google":
            return bool(cls.GOOGLE_APPLICATION_CREDENTIALS or cls.GOOGLE_PROJECT_ID)
        return False


config = Config()
