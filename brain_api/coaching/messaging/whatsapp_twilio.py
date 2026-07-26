from __future__ import annotations

import os

import httpx

from .base import MessagingProvider, SendResult


class TwilioWhatsAppProvider(MessagingProvider):
    """
    WhatsApp via Twilio's API. Stubbed-safe: if credentials aren't set, `ready()` is
    False and `send()` reports that clearly instead of erroring. To go live, set:
      TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_WHATSAPP_FROM (e.g. whatsapp:+14155238886)

    (Meta WhatsApp Cloud API is an alternative adapter — same interface, different file.)
    """
    name = "twilio_whatsapp"

    def __init__(self) -> None:
        self.sid = os.environ.get("TWILIO_ACCOUNT_SID", "")
        self.token = os.environ.get("TWILIO_AUTH_TOKEN", "")
        self.sender = os.environ.get("TWILIO_WHATSAPP_FROM", "")

    def ready(self) -> bool:
        return bool(self.sid and self.token and self.sender)

    async def send(self, *, to: str, body: str) -> SendResult:
        if not self.ready():
            return SendResult(ok=False, provider=self.name,
                              detail="Twilio WhatsApp not configured (set TWILIO_* env).")
        to_addr = to if to.startswith("whatsapp:") else f"whatsapp:{to}"
        url = f"https://api.twilio.com/2010-04-01/Accounts/{self.sid}/Messages.json"
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                r = await client.post(
                    url, auth=(self.sid, self.token),
                    data={"From": self.sender, "To": to_addr, "Body": body},
                )
                r.raise_for_status()
            return SendResult(ok=True, provider=self.name)
        except Exception as exc:  # noqa: BLE001
            return SendResult(ok=False, provider=self.name, detail=str(exc))
