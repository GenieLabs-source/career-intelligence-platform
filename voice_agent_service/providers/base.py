from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any


@dataclass
class VoiceSession:
    """A live voice session handle the widget uses to connect to the provider."""
    session_id: str
    provider: str
    # For ElevenLabs Agents: a signed URL / conversation token the browser SDK uses.
    connection_url: str | None = None
    connection_token: str | None = None
    expires_at: float | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class KnowledgeDoc:
    """A single knowledge-base document to sync into the provider's managed KB."""
    doc_id: str
    title: str
    content: str | None = None
    url: str | None = None


class VoiceProvider(ABC):
    """
    Provider-agnostic contract. No provider name ever leaks into product code —
    everything talks through this interface, so ElevenLabs → Cartesia → self-hosted
    is a one-adapter swap.
    """

    name: str = "base"

    @abstractmethod
    def ready(self) -> bool:
        """True when the provider has the credentials/config it needs."""

    @abstractmethod
    async def create_session(
        self, *, session_id: str, user_id: str, metadata: dict[str, Any] | None = None
    ) -> VoiceSession:
        """Mint a connection handle the browser widget uses to start talking."""

    @abstractmethod
    async def tts(
        self, *, text: str, expressive: bool = False, voice_id: str | None = None
    ) -> bytes:
        """
        Synthesize speech for scripted/async moments (greeting, encouragement,
        summary readouts). Live conversational TTS is handled inside the provider's
        realtime agent, not here. `expressive=True` uses the audio-tag-capable model.
        """

    @abstractmethod
    async def sync_knowledge_base(self, docs: list[KnowledgeDoc]) -> dict[str, Any]:
        """Push domain-corpus docs into the provider's managed knowledge base."""

    async def close(self) -> None:
        """Optional cleanup hook."""
        return None
