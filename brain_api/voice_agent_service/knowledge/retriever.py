from __future__ import annotations

import httpx

from ..config import config


async def get_career_dna_summary(person_id: str) -> str:
    """
    Fetch the AI-ready Career DNA narrative for grounding.
    Tries career_dna_service first (full graph), then falls back to the Brain API's
    locally-stored profile summary. Returns a sentinel if both are unavailable.
    """
    fallback = "No Career DNA available yet."
    if not person_id:
        return fallback

    # 1. Try the full Career DNA graph service
    try:
        url = f"{config.CAREER_DNA_SERVICE_URL}/career-dna/narrative/{person_id}"
        async with httpx.AsyncClient(timeout=5) as client:
            resp = await client.get(url)
            if resp.status_code == 200:
                narrative = (resp.json() or {}).get("narrative")
                if narrative:
                    return narrative
    except Exception:
        pass

    # 2. Fall back to the Brain API's stored profile (set via Settings or onboarding)
    try:
        url = f"{config.BRAIN_API_URL}/brain/profile/{person_id}"
        async with httpx.AsyncClient(timeout=5) as client:
            resp = await client.get(url)
            if resp.status_code == 200:
                summary = (resp.json() or {}).get("summary")
                if summary:
                    return summary
    except Exception:
        pass

    return fallback
