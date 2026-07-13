from __future__ import annotations

"""
Google Jobs scraper — uses SerpAPI's google_jobs engine.

Google Jobs (via SerpAPI) is the right choice because:
  - It aggregates LinkedIn, Naukri, Indeed, Wellfound, Glassdoor in one call
  - Returns structured data: title, company, location, date_posted, description
  - Supports date filtering: chips=date_posted:today / 3days / week / month
  - Results sorted newest first (most relevant for job seekers)

When SERPAPI_KEY is not set, falls back to AI-generated job listings using
Anthropic so the UI is never empty.
"""

import asyncio
import os
from typing import Optional

import httpx

from .models import RawSearchResult

SERPAPI_KEY = os.getenv("SERPAPI_KEY", "")
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")

# Date chips in descending order of recency — we try today first, then expand
DATE_WINDOWS = [
    ("date_posted:today",  "today"),
    ("date_posted:3days",  "last 3 days"),
    ("date_posted:week",   "last week"),
    ("date_posted:month",  "last month"),
]


async def search_jobs(
    query: str,
    source: str = "general",
    max_results: int = 20,
    client: Optional[httpx.AsyncClient] = None,
    date_window: str = "date_posted:today",
) -> list[RawSearchResult]:
    """
    Search Google Jobs for a query string, sorted by recency.
    Falls back to AI-generated listings when no SERPAPI_KEY.
    """
    if SERPAPI_KEY:
        return await _google_jobs_search(query, source, max_results, client, date_window)
    return []   # caller handles AI fallback at pipeline level


async def _google_jobs_search(
    query: str,
    source: str,
    max_results: int,
    client: Optional[httpx.AsyncClient],
    date_window: str,
) -> list[RawSearchResult]:
    """Call SerpAPI Google Jobs engine."""
    params = {
        "engine": "google_jobs",
        "q": query,
        "api_key": SERPAPI_KEY,
        "chips": date_window,
        "hl": "en",
        "gl": "in",          # India — change per user location
        "num": min(max_results, 10),
    }

    _client = client or httpx.AsyncClient(timeout=30)
    try:
        resp = await _client.get("https://serpapi.com/search", params=params)
        resp.raise_for_status()
        data = resp.json()

        results = []
        for item in data.get("jobs_results", []):
            # Google Jobs gives structured data directly
            extensions = item.get("detected_extensions", {})
            posted_at = extensions.get("posted_at", "")
            salary = extensions.get("salary", "")
            schedule = extensions.get("schedule_type", "")

            # Build a rich description from highlights
            highlights = item.get("job_highlights", [])
            desc_parts = []
            for h in highlights:
                title_h = h.get("title", "")
                items_h = h.get("items", [])
                if items_h:
                    desc_parts.append(f"{title_h}: " + "; ".join(items_h[:3]))
            description = item.get("description", "") or " | ".join(desc_parts)

            apply_options = item.get("apply_options", [])
            url = apply_options[0].get("link", "") if apply_options else item.get("sharing_link", "")

            results.append(RawSearchResult(
                title=item.get("title", ""),
                company=item.get("company_name", ""),
                url=url,
                description=description[:800],
                date_posted=posted_at,
                location=item.get("location", ""),
                source=source,
                salary=salary or "",
                via=item.get("via", ""),
                thumbnail=item.get("thumbnail", ""),
                job_type=schedule or "",
            ))

        return results
    except Exception:
        return []
    finally:
        if not client:
            await _client.aclose()


async def search_jobs_multi_window(
    query: str,
    source: str = "general",
    target_count: int = 10,
    client: Optional[httpx.AsyncClient] = None,
) -> list[RawSearchResult]:
    """
    Search across multiple date windows to fill up target_count jobs,
    always prioritising the most recent ones.
    """
    all_results: list[RawSearchResult] = []
    seen_urls: set[str] = set()

    for chip, _ in DATE_WINDOWS:
        if len(all_results) >= target_count:
            break
        batch = await search_jobs(query, source, target_count - len(all_results), client, chip)
        for r in batch:
            if r.url not in seen_urls:
                all_results.append(r)
                seen_urls.add(r.url)

    return all_results


async def ai_generate_jobs(
    queries: list[str],
    career_dna: dict,
    count: int = 15,
) -> list[RawSearchResult]:
    """
    AI fallback: when no SERPAPI_KEY, use Anthropic to generate realistic job listings
    that match the candidate's profile. These are clearly marked as AI-generated.
    Makes the UI useful immediately while the user sets up a SERPAPI key.
    """
    import json

    from ..llm_client import get_llm_client, LLM_PROVIDER, OPENROUTER_API_KEY

    # Skip only if the active provider has no key configured.
    if LLM_PROVIDER == "openrouter":
        if not OPENROUTER_API_KEY:
            return []
    elif not ANTHROPIC_API_KEY:
        return []

    client = get_llm_client()

    roles = career_dna.get("role_keywords", []) or career_dna.get("jobFunctions", [])
    locations = career_dna.get("preferred_locations", []) or career_dna.get("locations", [])
    skills = career_dna.get("core_skills", []) or career_dna.get("skills", [])

    prompt = f"""Generate {count} realistic job listings for a candidate with this profile:
Roles they're targeting: {', '.join(roles[:5]) if roles else 'not specified'}
Locations: {', '.join(locations[:3]) if locations else 'India / Remote'}
Key skills: {', '.join(skills[:10]) if skills else 'not specified'}

Return a JSON array of job objects. Each object:
{{
  "title": "exact job title",
  "company": "real Indian or global company name",
  "location": "city or Remote",
  "date_posted": "X hours ago" or "X days ago" (vary between 1h ago and 3 days ago),
  "salary": "₹XX-XX LPA" or "" if unknown,
  "description": "2-3 sentences covering what the role does, key requirements, and why it's interesting",
  "apply_url": "https://www.naukri.com/job-listings-placeholder",
  "source": "naukri" or "wellfound" or "linkedin"
}}

Requirements:
- Use real company names (not fake ones)
- Vary seniority levels appropriately
- Include a mix of Indian and remote-friendly companies
- Date posted must be sorted newest first (1 hour ago first, up to 3 days ago last)
- Descriptions must be specific to the actual role, not generic

Return only the JSON array, no other text."""

    try:
        msg = await client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=3000,
            messages=[{"role": "user", "content": prompt}],
        )
        text = msg.content[0].text.strip()
        # Strip markdown fences
        if text.startswith("```"):
            text = text.split("```")[1]
            if text.startswith("json"):
                text = text[4:]
        jobs_data = json.loads(text.strip())

        results = []
        for j in jobs_data:
            results.append(RawSearchResult(
                title=j.get("title", ""),
                company=j.get("company", ""),
                url=j.get("apply_url", ""),
                description=j.get("description", ""),
                date_posted=j.get("date_posted", ""),
                location=j.get("location", ""),
                source=f"ai:{j.get('source','general')}",
            ))
        return results
    except Exception:
        return []
