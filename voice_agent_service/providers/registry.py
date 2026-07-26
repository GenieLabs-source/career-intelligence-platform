from __future__ import annotations

from functools import lru_cache

from ..config import config
from .base import VoiceProvider
from .elevenlabs import ElevenLabsProvider
from .google_cloud import GoogleCloudProvider

_PROVIDERS: dict[str, type[VoiceProvider]] = {
    "elevenlabs": ElevenLabsProvider,
    "google": GoogleCloudProvider,
}


@lru_cache(maxsize=1)
def get_provider() -> VoiceProvider:
    name = config.VOICE_PROVIDER
    if name not in _PROVIDERS:
        raise ValueError(
            f"Unknown VOICE_PROVIDER '{name}'. Available: {list(_PROVIDERS)}"
        )
    return _PROVIDERS[name]()
