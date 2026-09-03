from __future__ import annotations

import time
from typing import Any

from ..config import config
from .base import KnowledgeDoc, VoiceProvider, VoiceSession


class GoogleCloudProvider(VoiceProvider):
    """
    Google Cloud TTS (Chirp 3 HD) + STT (v2) adapter.

    Pricing (~8 min Career Analysis session):
      TTS: ~$0.15/session  (Chirp 3 HD @ $30/1M chars)
      STT: ~$0.13/session  (Standard v2 @ $0.016/min)
      Total: ~$0.28/session vs ElevenLabs ~$1.44/session
    """

    name = "google"

    def __init__(self) -> None:
        self._tts_client = None
        self._stt_client = None

    def _ensure_tts(self):
        if self._tts_client is None:
            from google.cloud import texttospeech
            self._tts_client = texttospeech.TextToSpeechClient()
        return self._tts_client

    def _ensure_stt(self):
        if self._stt_client is None:
            from google.cloud import speech
            self._stt_client = speech.SpeechClient()
        return self._stt_client

    def ready(self) -> bool:
        return bool(config.GOOGLE_APPLICATION_CREDENTIALS or config.GOOGLE_PROJECT_ID)

    async def create_session(
        self, *, session_id: str, user_id: str, metadata: dict[str, Any] | None = None
    ) -> VoiceSession:
        if not self.ready():
            return VoiceSession(
                session_id=session_id,
                provider=self.name,
                connection_url=None,
                metadata={"stub": True, "reason": "GOOGLE_APPLICATION_CREDENTIALS not set"},
                expires_at=time.time() + config.SESSION_TTL_SECONDS,
            )

        return VoiceSession(
            session_id=session_id,
            provider=self.name,
            connection_url=None,
            connection_token=session_id,
            metadata={"user_id": user_id, "mode": "server_managed", **(metadata or {})},
            expires_at=time.time() + config.SESSION_TTL_SECONDS,
        )

    async def tts(
        self, *, text: str, expressive: bool = False, voice_id: str | None = None
    ) -> bytes:
        from google.cloud import texttospeech

        client = self._ensure_tts()
        voice_name = voice_id or config.GOOGLE_VOICE_NAME

        synthesis_input = texttospeech.SynthesisInput(text=text)
        voice_params = texttospeech.VoiceSelectionParams(
            language_code=config.GOOGLE_LANGUAGE_CODE,
            name=voice_name,
        )
        audio_config = texttospeech.AudioConfig(
            audio_encoding=texttospeech.AudioEncoding.MP3,
            speaking_rate=1.0,
            pitch=0.0,
        )

        response = client.synthesize_speech(
            input=synthesis_input, voice=voice_params, audio_config=audio_config
        )
        return response.audio_content

    async def stt(self, *, audio: bytes, sample_rate: int = 16000) -> str:
        from google.cloud import speech

        client = self._ensure_stt()

        recognition_audio = speech.RecognitionAudio(content=audio)
        recognition_config = speech.RecognitionConfig(
            encoding=speech.RecognitionConfig.AudioEncoding.WEBM_OPUS,
            sample_rate_hertz=sample_rate,
            language_code=config.GOOGLE_LANGUAGE_CODE,
            model="latest_long",
            enable_automatic_punctuation=True,
        )

        response = client.recognize(config=recognition_config, audio=recognition_audio)
        return " ".join(
            result.alternatives[0].transcript
            for result in response.results
            if result.alternatives
        )

    async def sync_knowledge_base(self, docs: list[KnowledgeDoc]) -> dict[str, Any]:
        return {"synced": 0, "skipped": len(docs), "reason": "Google Cloud TTS has no managed KB"}

    async def close(self) -> None:
        self._tts_client = None
        self._stt_client = None
