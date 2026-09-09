from __future__ import annotations

import os
from typing import Any
from urllib.parse import quote

import httpx


_PRIVACY_REACTIVATION_PROTOCOL = "identity-epoch-v1"


def _base_url() -> str:
    return os.environ.get(
        "CAREER_DNA_SERVICE_URL",
        "http://career_dna_service:8001",
    ).rstrip("/")


def internal_headers() -> dict[str, str]:
    """Return the service credential for Brain-to-Career DNA requests."""
    secret = os.environ.get("BRAIN_INTERNAL_SHARED_SECRET", "")
    return {"X-Brain-Internal-Secret": secret} if secret else {}


async def get_narrative(person_id: str, *, lossless: bool = False) -> str:
    """Read the canonical, graph-backed Career DNA narrative.

    Prose by default here, because the only caller is the coach's recall
    context and it has to read this. The voice service calls the endpoint
    directly and keeps the lossless default.
    """
    if not person_id:
        return ""
    url = (
        f"{_base_url()}/career-dna/narrative/{quote(person_id, safe='')}"
        f"?lossless={'true' if lossless else 'false'}"
    )
    async with httpx.AsyncClient(timeout=10.0) as client:
        response = await client.get(url, headers=internal_headers())
    if response.status_code == 404:
        return ""
    response.raise_for_status()
    payload = response.json()
    return str(payload.get("narrative") or "").strip()


async def set_consent(
    person_id: str,
    purpose: str,
    *,
    granted: bool,
    scope: list[str] | None = None,
) -> dict[str, Any]:
    """Delegate canonical Career DNA consent writes to the owning service."""
    encoded_person = quote(person_id, safe="")
    encoded_purpose = quote(purpose, safe="")
    async with httpx.AsyncClient(timeout=15.0) as client:
        if granted:
            response = await client.post(
                f"{_base_url()}/career-dna/consent",
                headers=internal_headers(),
                json={
                    "person_id": person_id,
                    "purpose": purpose,
                    "scope": scope or [purpose],
                },
            )
        else:
            response = await client.delete(
                f"{_base_url()}/career-dna/consent/"
                f"{encoded_person}/{encoded_purpose}",
                headers=internal_headers(),
            )
    response.raise_for_status()
    payload = response.json()
    return payload if isinstance(payload, dict) else {"status": "updated"}


async def get_consents(person_id: str) -> dict[str, Any]:
    """Read consent through the canonical Career DNA service."""
    url = f"{_base_url()}/career-dna/consent/{quote(person_id, safe='')}"
    async with httpx.AsyncClient(timeout=15.0) as client:
        response = await client.get(url, headers=internal_headers())
    response.raise_for_status()
    payload = response.json()
    return payload if isinstance(payload, dict) else {
        "person_id": person_id,
        "consents": [],
    }


async def begin_erasure(person_id: str) -> None:
    """Establish a durable write barrier before deleting external objects."""
    url = (
        f"{_base_url()}/career-dna/"
        f"{quote(person_id, safe='')}/erasure-barrier"
    )
    async with httpx.AsyncClient(timeout=15.0) as client:
        response = await client.post(url, headers=internal_headers())
    response.raise_for_status()


async def reactivate_person(person_id: str) -> None:
    """Lift a deletion barrier so this identity can build a profile again.

    Nothing is restored - the graph was DETACH DELETEd - this only removes the
    tombstone that would otherwise make the account permanently unusable.
    """
    url = f"{_base_url()}/career-dna/{quote(person_id, safe='')}/reactivate"
    headers = {
        **internal_headers(),
        "X-Privacy-Reactivation-Protocol": _PRIVACY_REACTIVATION_PROTOCOL,
    }
    async with httpx.AsyncClient(timeout=15.0) as client:
        response = await client.post(url, headers=headers)
    response.raise_for_status()


async def forget_entitlements(person_id: str) -> None:
    """Tell the profile service that this person's plan has changed.

    That service gates the profile payload on a plan it caches briefly. It has
    no way to learn about a payment on its own, so a plan change here has to be
    pushed there, or the customer keeps seeing the locks they just paid off.
    """
    if not person_id:
        return
    url = (
        f"{_base_url()}/internal/entitlements/"
        f"{quote(person_id, safe='')}/invalidate"
    )
    async with httpx.AsyncClient(timeout=5.0) as client:
        response = await client.post(url, headers=internal_headers())
    response.raise_for_status()


async def erase_person(person_id: str) -> dict[str, Any]:
    """Delegate erasure to the service that owns graph and cross-store barriers."""
    url = f"{_base_url()}/career-dna/{quote(person_id, safe='')}"
    async with httpx.AsyncClient(timeout=60.0) as client:
        response = await client.delete(url, headers=internal_headers())
    response.raise_for_status()
    payload = response.json()
    return payload if isinstance(payload, dict) else {"status": "deleted"}
