from __future__ import annotations

import os
from functools import lru_cache

from .base import MessagingProvider
from .whatsapp_meta import MetaWhatsAppProvider
from .whatsapp_twilio import TwilioWhatsAppProvider

# The only place a WhatsApp provider name appears — swap-in adapters here.
_PROVIDERS: dict[str, type[MessagingProvider]] = {
    "meta_whatsapp": MetaWhatsAppProvider,
    "twilio_whatsapp": TwilioWhatsAppProvider,
}


@lru_cache(maxsize=1)
def get_messaging_provider() -> MessagingProvider:
    name = os.environ.get("WHATSAPP_PROVIDER", "meta_whatsapp")
    return _PROVIDERS.get(name, MetaWhatsAppProvider)()
