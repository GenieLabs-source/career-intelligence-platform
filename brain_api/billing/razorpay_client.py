from __future__ import annotations

import hashlib
import hmac
import os
from urllib.parse import quote

import httpx

# Razorpay credentials — provided by the user later. Stub-safe until then.
RAZORPAY_KEY_ID = os.environ.get("RAZORPAY_KEY_ID", "")
RAZORPAY_KEY_SECRET = os.environ.get("RAZORPAY_KEY_SECRET", "")
RAZORPAY_WEBHOOK_SECRET = os.environ.get("RAZORPAY_WEBHOOK_SECRET", "")
_BASE = "https://api.razorpay.com/v1"


def configured() -> bool:
    return bool(RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET)


async def create_order(*, amount_paise: int, currency: str, receipt: str, notes: dict) -> dict:
    """Create a Razorpay order server-side (amount in the smallest unit, e.g. paise)."""
    if not configured():
        raise RuntimeError("Razorpay not configured — set RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET.")
    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.post(
            f"{_BASE}/orders",
            auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET),
            json={"amount": amount_paise, "currency": currency, "receipt": receipt, "notes": notes},
        )
        resp.raise_for_status()
        return resp.json()


async def fetch_order(order_id: str) -> dict:
    if not configured() or not order_id:
        raise RuntimeError("Razorpay is not configured or the order id is missing.")
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.get(
            f"{_BASE}/orders/{quote(order_id, safe='')}",
            auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET),
        )
        response.raise_for_status()
        return response.json()


async def fetch_payment(payment_id: str) -> dict:
    if not configured() or not payment_id:
        raise RuntimeError("Razorpay is not configured or the payment id is missing.")
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.get(
            f"{_BASE}/payments/{quote(payment_id, safe='')}",
            auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET),
        )
        response.raise_for_status()
        return response.json()


def verify_payment_signature(*, order_id: str, payment_id: str, signature: str) -> bool:
    """
    Verify the checkout handshake signature. Razorpay signs `order_id|payment_id`
    with your key secret (HMAC-SHA256). This is how we know a payment is genuine and
    not spoofed by the client.
    """
    if not RAZORPAY_KEY_SECRET or not order_id or not payment_id or not signature:
        return False
    expected = hmac.new(
        RAZORPAY_KEY_SECRET.encode(), f"{order_id}|{payment_id}".encode(), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, signature)


def verify_webhook_signature(*, body: bytes, signature: str) -> bool:
    """Verify a Razorpay webhook payload against the webhook secret."""
    if not RAZORPAY_WEBHOOK_SECRET or not signature:
        return False
    expected = hmac.new(RAZORPAY_WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)
