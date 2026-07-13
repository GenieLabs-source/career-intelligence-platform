from __future__ import annotations

from functools import lru_cache

from ..config import config
from .base import VoiceProvider
from .elevenlabs import ElevenLabsProvider

# Add new adapters here — the ONLY place a provider name appears.
_PROVIDERS: dict[str, type[VoiceProvider]] = {
    "elevenlabs": ElevenLabsProvider,
    # "cartesia": CartesiaProvider,   # swap-in stub for later
}


@lru_cache(maxsize=1)
def get_provider() -> VoiceProvider:
    name = config.VOICE_PROVIDER
    if name not in _PROVIDERS:
        raise ValueError(
            f"Unknown VOICE_PROVIDER '{name}'. Available: {list(_PROVIDERS)}"
        )
    return _PROVIDERS[name]()
