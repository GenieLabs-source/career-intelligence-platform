from __future__ import annotations

"""
Google Jobs scraper — uses SerpAPI's google_jobs engine.

Google Jobs (via SerpAPI) is the right choice because:
  - It aggregates LinkedIn, Naukri, Indeed, Wellfound, Glassdoor in one call
  - Returns structured data: title, company, location, date_posted, description
  - Supports date filtering: chips=date_posted:today / 3days / week / month
  - Results sorted newest first (most relevant for job seekers)

When SERPAPI_KEY is not set, falls back to AI-generated job listings using the
configured provider. Local development can opt into deterministic demo listings
with ENABLE_DEMO_JOBS=true so the UI can be tested end to end without external keys.
"""

import asyncio
import os
from typing import Optional

import httpx
from ai_gateway import AIResponse, ProviderResponseError, gateway

from .models import RawSearchResult, is_placeholder_job_url

SERPAPI_KEY = os.getenv("SERPAPI_KEY", "")

# Date chips in descending order of recency — we try today first, then expand
DATE_WINDOWS = [
    ("date_posted:today",  "today"),
    ("date_posted:3days",  "last 3 days"),
    ("date_posted:week",   "last week"),
    ("date_posted:month",  "last month"),
]

DEFAULT_SEARCH_CONFIGS = [
    {"query": "software engineer remote India", "source": "general"},
    {"query": "product manager Bangalore", "source": "general"},
    {"query": "data analyst remote India", "source": "general"},
]


class GeneratedJobResults(list[RawSearchResult]):
    """List-compatible AI job result carrying provider usage for cost analysis."""

    def __init__(
        self,
        jobs: list[RawSearchResult] | None = None,
        *,
        tokens_used: int = 0,
        cost_usd: float = 0.0,
        model: str = "",
    ) -> None:
        super().__init__(jobs or [])
        self.tokens_used = tokens_used
        self.cost_usd = cost_usd
        self.model = model


def _generated_job_results(
    jobs: list[RawSearchResult] | None = None,
    response: AIResponse | None = None,
) -> GeneratedJobResults:
    if response is None:
        return GeneratedJobResults(jobs)
    return GeneratedJobResults(
        jobs,
        tokens_used=response.total_tokens,
        cost_usd=float(response.metadata.get("estimated_cost_usd", 0.0)),
        model=response.model,
    )


def _demo_jobs_enabled() -> bool:
    return os.getenv("ENABLE_DEMO_JOBS", "").strip().lower() in {"1", "true", "yes", "on"}


def _first_list_value(values: object, fallback: str) -> str:
    if isinstance(values, list):
        for value in values:
            if str(value).strip():
                return str(value).strip()
    return fallback


def _demo_role_from_query(query: str) -> str:
    lowered = query.lower()
    if "product" in lowered:
        return "Product Manager"
    if "data" in lowered or "analyst" in lowered:
        return "Data Analyst"
    if "backend" in lowered:
        return "Backend Engineer"
    if "frontend" in lowered:
        return "Frontend Engineer"
    if "engineer" in lowered or "software" in lowered:
        return "Software Engineer"
    return "Career Growth Specialist"


def _demo_location_from_query(query: str) -> str:
    for location in ("Bangalore", "Pune", "Mumbai", "Delhi", "Hyderabad", "Remote", "India"):
        if location.lower() in query.lower():
            return "Remote" if location == "India" else location
    return "Remote"


def _format_demo_title(template: str, role: str) -> str:
    seniority = {"junior", "associate", "mid", "senior", "lead", "staff", "principal"}
    prefix = template.partition("{role}")[0].strip().lower()
    role_parts = role.split()
    if prefix in seniority and role_parts and role_parts[0].lower() in seniority:
        role = " ".join(role_parts[1:]) or role
    return template.format(role=role)


def _demo_generated_jobs(
    queries: list[str],
    career_dna: dict,
    count: int,
) -> list[RawSearchResult]:
    roles = career_dna.get("role_keywords", []) or career_dna.get("jobFunctions", [])
    locations = career_dna.get("preferred_locations", []) or career_dna.get("locations", [])
    skills = career_dna.get("core_skills", []) or career_dna.get("skills", [])

    base_role = (
        career_dna.get("target_title")
        or career_dna.get("current_title")
        or _first_list_value(roles, "")
    )
    base_location = _first_list_value(locations, "")
    top_skills = [str(skill) for skill in skills[:5] if str(skill).strip()]
    skill_text = ", ".join(top_skills[:4]) or "problem solving, ownership, stakeholder communication"

    companies = [
        "Career Intelligence Demo Labs",
        "Northstar Talent Systems",
        "BluePeak Cloud",
        "SignalWorks Analytics",
        "Pathfinder Product Studio",
        "OrbitScale Technologies",
    ]
    templates = [
        ("Senior {role}", "{salary}", "Full-time"),
        ("{role}, Growth", "{salary}", "Full-time Hybrid"),
        ("Lead {role}", "{salary}", "Remote"),
        ("{role} - Platform", "{salary}", "Full-time"),
        ("Associate {role}", "{salary}", "Hybrid"),
        ("Staff {role}", "{salary}", "Remote"),
    ]
    salaries = ["35-48 LPA", "28-42 LPA", "45-60 LPA", "22-36 LPA", "18-28 LPA", "50-70 LPA"]

    query_pool = queries or [base_role or "software engineer remote India"]
    results: list[RawSearchResult] = []
    for idx in range(count):
        query = query_pool[idx % len(query_pool)]
        role = base_role or _demo_role_from_query(query)
        location = base_location or _demo_location_from_query(query)
        title_template, salary_template, job_type = templates[idx % len(templates)]
        title = _format_demo_title(title_template, role)
        salary = salary_template.format(salary=salaries[idx % len(salaries)])
        company = companies[idx % len(companies)]
        posted = "today" if idx < 3 else f"{idx} days ago"
        description = (
            f"{company} is hiring for {title} to build user-facing career products. "
            f"The role uses {skill_text} and expects {max(2, min(idx + 2, 7))}+ years of relevant experience. "
            "This deterministic demo listing is generated only when ENABLE_DEMO_JOBS=true."
        )

        results.append(RawSearchResult(
            title=title,
            company=company,
            url=f"https://example.test/demo-jobs/{idx + 1}",
            description=description,
            date_posted=posted,
            location=location,
            source="demo",
            salary=salary,
            via="Local Demo",
            job_type=job_type,
        ))

    return results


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
    AI fallback: when no SERPAPI_KEY, use the configured provider to generate realistic
    job listings that match the candidate's profile. These are clearly marked as AI-generated.
    Makes the UI useful immediately while the user sets up a SERPAPI key.
    Without external keys, deterministic demo listings are returned only when
    ENABLE_DEMO_JOBS=true.
    """
    if not gateway.is_configured():
        if _demo_jobs_enabled():
            return GeneratedJobResults(_demo_generated_jobs(queries, career_dna, count))
        return GeneratedJobResults()

    roles = career_dna.get("role_keywords", []) or career_dna.get("jobFunctions", [])
    locations = career_dna.get("preferred_locations", []) or career_dna.get("locations", [])
    skills = career_dna.get("core_skills", []) or career_dna.get("skills", [])

    prompt = f"""Generate {count} realistic job listings for a candidate with this profile:
Candidate reference: {career_dna.get('person_id') or 'global'}
Roles they're targeting: {', '.join(roles) if roles else 'not specified'}
Locations: {', '.join(locations) if locations else 'India / Remote'}
Key skills: {', '.join(skills) if skills else 'not specified'}

Return a JSON array of job objects. Each object:
{{
  "title": "exact job title",
  "company": "real Indian or global company name",
  "location": "city or Remote",
  "date_posted": "X hours ago" or "X days ago" (vary between 1h ago and 3 days ago),
  "salary": "₹XX-XX LPA" or "" if unknown,
  "description": "2-3 sentences covering what the role does, key requirements, and why it's interesting",
  "apply_url": "real requisition URL, or an empty string when unverified",
  "source": "naukri" or "wellfound" or "linkedin"
}}

Requirements:
- Use real company names (not fake ones)
- Vary seniority levels appropriately
- Include a mix of Indian and remote-friendly companies
- Date posted must be sorted newest first (1 hour ago first, up to 3 days ago last)
- Descriptions must be specific to the actual role, not generic
- Never invent an application URL or return a placeholder URL

Return only the JSON array, no other text."""

    response: AIResponse | None = None
    try:
        jobs_data, response = await gateway.generate_json(
            task="job_generation",
            max_tokens=3000,
            user=prompt,
        )

        results = []
        for j in jobs_data:
            apply_url = str(j.get("apply_url") or "").strip()
            if is_placeholder_job_url(apply_url):
                apply_url = ""
            results.append(RawSearchResult(
                title=j.get("title", ""),
                company=j.get("company", ""),
                url=apply_url,
                description=j.get("description", ""),
                date_posted=j.get("date_posted", ""),
                location=j.get("location", ""),
                source=f"ai:{j.get('source','general')}",
                salary=j.get("salary", ""),
            ))
        return _generated_job_results(results, response)
    except ProviderResponseError as exc:
        return _generated_job_results(response=exc.response)
    except Exception:
        return _generated_job_results(response=response)
