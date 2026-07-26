from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass
class SendResult:
    ok: bool
    provider: str
    detail: str | None = None


class MessagingProvider(ABC):
    """
    Provider-agnostic outbound messaging (WhatsApp, etc.). Same plug-and-play shape
    as the voice providers: swap the adapter, no product-code changes.
    """
    name: str = "base"

    @abstractmethod
    def ready(self) -> bool:
        """True when credentials are configured."""

    @abstractmethod
    async def send(self, *, to: str, body: str) -> SendResult:
        """Deliver a message to the user."""
