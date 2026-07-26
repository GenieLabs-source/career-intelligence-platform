from __future__ import annotations

from urllib.parse import quote

import httpx

from ..config import config


def _career_dna_headers() -> dict[str, str]:
    if not config.BRAIN_INTERNAL_SHARED_SECRET:
        return {}
    return {
        "X-Brain-Internal-Secret": config.BRAIN_INTERNAL_SHARED_SECRET,
    }


async def get_career_dna_summary(person_id: str) -> str:
    """
    Fetch the AI-ready Career DNA narrative for grounding.
    Career DNA is owned by the graph service; no parallel profile store is used.
    Returns a sentinel when the canonical narrative is unavailable.
    """
    fallback = "No Career DNA available yet."
    if not person_id:
        return fallback

    url = (
        f"{config.CAREER_DNA_SERVICE_URL.rstrip('/')}/career-dna/narrative/"
        f"{quote(person_id, safe='')}"
    )
    async with httpx.AsyncClient(timeout=5) as client:
        resp = await client.get(url, headers=_career_dna_headers())
    if resp.status_code == 404:
        return fallback
    resp.raise_for_status()
    narrative = (resp.json() or {}).get("narrative")
    if narrative:
        return str(narrative)

    return fallback
