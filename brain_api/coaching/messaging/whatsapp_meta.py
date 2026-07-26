from __future__ import annotations

import os

import httpx

from .base import MessagingProvider, SendResult


class MetaWhatsAppProvider(MessagingProvider):
    """
    WhatsApp via Meta's WhatsApp Cloud API (Graph API). Stub-safe: if credentials
    aren't set, `ready()` is False and `send()` says so instead of erroring.

    To go live set:
      WHATSAPP_PHONE_NUMBER_ID   (from Meta > WhatsApp > API Setup)
      WHATSAPP_ACCESS_TOKEN      (permanent system-user token)
      WHATSAPP_VERIFY_TOKEN      (any secret you choose, for webhook verification)
    """
    name = "meta_whatsapp"

    def __init__(self) -> None:
        self.phone_number_id = os.environ.get("WHATSAPP_PHONE_NUMBER_ID", "")
        self.access_token = os.environ.get("WHATSAPP_ACCESS_TOKEN", "")
        self.api_version = os.environ.get("WHATSAPP_API_VERSION", "v21.0")

    def ready(self) -> bool:
        return bool(self.phone_number_id and self.access_token)

    async def send(self, *, to: str, body: str) -> SendResult:
        if not self.ready():
            return SendResult(ok=False, provider=self.name,
                              detail="Meta WhatsApp not configured (set WHATSAPP_PHONE_NUMBER_ID / WHATSAPP_ACCESS_TOKEN).")
        # Meta expects the number without a leading + or the "whatsapp:" prefix.
        to_addr = to.lstrip("+").replace("whatsapp:", "")
        url = f"https://graph.facebook.com/{self.api_version}/{self.phone_number_id}/messages"
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                r = await client.post(
                    url,
                    headers={"Authorization": f"Bearer {self.access_token}"},
                    json={
                        "messaging_product": "whatsapp",
                        "recipient_type": "individual",
                        "to": to_addr,
                        "type": "text",
                        "text": {"preview_url": False, "body": body},
                    },
                )
                r.raise_for_status()
            return SendResult(ok=True, provider=self.name)
        except Exception as exc:  # noqa: BLE001
            return SendResult(ok=False, provider=self.name, detail=str(exc))
