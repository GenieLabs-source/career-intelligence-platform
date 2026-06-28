from __future__ import annotations

"""
AI-powered job discovery pipeline.

Flow:
  1. Brain generates targeted Google Jobs search queries from career DNA
  2. SerpAPI Google Jobs executes queries, results sorted newest first
  3. Brain job_match_11d scores each job against career DNA
  4. Results stored in Postgres

Each step is driven by the intelligence system — no hardcoded logic.
"""

import asyncio
import json
import logging
import os
from typing import Optional

import httpx

from .scraper import search_jobs_multi_window, ai_generate_jobs
from .parser import parse_result
from .contact_extractor import extract_contact
from .storage import get_existing_keys, upsert_job, init_tables

ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
BAPI_URL = os.getenv("BRAIN_API_URL", "http://brain_api:8000")

logger = logging.getLogger("job_scraper")


async def _brain_generate_queries(career_dna: dict) -> list[str]:
    """
    Call the Brain API job_discover endpoint to generate AI search queries.
    Returns a list of query strings.
    """
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.post(
                f"{BAPI_URL}/brain/invoke",
                json={
                    "user_id": career_dna.get("person_id", "system"),
                    "surface": "web_app",
                    "brain": "candidate",
                    "request_type": "job_discover",
                    "payload": {
                        "current_title":    career_dna.get("current_title", ""),
                        "target_title":     career_dna.get("target_title", ""),
                        "experience_years": career_dna.get("experience_years", ""),
                        "skills":           career_dna.get("core_skills") or career_dna.get("skills", []),
                        "industries":       career_dna.get("industries", []),
                        "locations":        career_dna.get("preferred_locations") or career_dna.get("locations", []),
                        "job_functions":    career_dna.get("role_keywords") or career_dna.get("jobFunctions", []),
                        "resume_summary":   career_dna.get("resume_summary", ""),
                    },
                },
            )
            resp.raise_for_status()
            data = resp.json()
            result = data.get("result", {})
            queries_raw = result.get("queries", [])
            queries = [q["query"] if isinstance(q, dict) else q for q in queries_raw]
            logger.info("Brain generated %d queries. Inferred title: %s",
                        len(queries), result.get("inferred_title", "?"))
            return queries
    except Exception as exc:
        logger.warning("Brain query generation failed: %s", exc)
        return []


_SCORE_SEMAPHORE: asyncio.Semaphore | None = None

def _get_semaphore() -> asyncio.Semaphore:
    global _SCORE_SEMAPHORE
    if _SCORE_SEMAPHORE is None:
        _SCORE_SEMAPHORE = asyncio.Semaphore(4)  # 4 parallel Brain calls at a time
    return _SCORE_SEMAPHORE


async def _brain_score_job(job_data: dict, career_dna: dict) -> dict:
    """
    Call Brain job_match to get AI match score for one job.
    Capped at 4 concurrent calls to avoid overwhelming the Brain API.
    """
    async with _get_semaphore():
        try:
            skills = career_dna.get("core_skills") or career_dna.get("skills", [])
            career_summary = (
                f"Current title: {career_dna.get('current_title', 'N/A')}. "
                f"Experience: {career_dna.get('experience_years', '?')} years. "
                f"Skills: {', '.join(skills[:8]) if skills else 'N/A'}."
            )

            async with httpx.AsyncClient(timeout=60) as client:
                resp = await client.post(
                    f"{BAPI_URL}/brain/invoke",
                    json={
                        "user_id": career_dna.get("person_id", "system"),
                        "surface": "web_app",
                        "brain": "candidate",
                        "request_type": "job_match",
                        "payload": {
                            "job_title":          job_data.get("title", ""),
                            "company":            job_data.get("company", ""),
                            "job_description":    job_data.get("description", ""),
                            "career_dna_summary": career_summary,
                        },
                    },
                )
                resp.raise_for_status()
                match = resp.json().get("result", {})

                score   = match.get("overall_score", 0)
                tier    = match.get("tier", "Weak")
                quality = "High" if tier in ("Excellent", "Strong") else ("Medium" if tier == "Good" else "Low")
                reasons = " · ".join(match.get("top_3_reasons_to_apply", [])[:2])
                risks   = ", ".join(match.get("top_3_risks", [])[:1])
                top_reasons = "\n".join(match.get("top_3_reasons_to_apply", [])[:3])

                # Extract dimension subscores for the UI alignment panel
                dims = match.get("dimensions", {})
                def _avg(*keys):
                    scores = [dims[k]["score"] for k in keys if k in dims and isinstance(dims[k], dict)]
                    return round(sum(scores) / len(scores)) if scores else 0

                career_dna_score = _avg("skill_alignment", "experience_relevance", "career_narrative_fit")
                industry_score   = _avg("behavioral_fit", "motivational_alignment", "cultural_fit")
                salary_score     = _avg("financial_alignment")
                growth_score     = _avg("growth_trajectory")

                job_data["match_score"]      = score
                job_data["match_quality"]    = quality
                job_data["match_reasons"]    = reasons
                job_data["red_flags"]        = risks or "None"
                job_data["top_reasons"]      = top_reasons
                job_data["career_dna_score"] = career_dna_score
                job_data["industry_score"]   = industry_score
                job_data["salary_score"]     = salary_score
                job_data["growth_score"]     = growth_score
                return job_data

        except Exception as exc:
            logger.debug("AI scoring failed for '%s': %s", job_data.get("title"), exc)
            job_data.setdefault("match_score", 50)
            job_data.setdefault("match_quality", "Medium")
            return job_data


async def run_pipeline(
    source: Optional[str] = None,
    career_dna: Optional[dict] = None,
) -> dict:
    """
    Full AI-powered job discovery pipeline.
    1. Brain generates queries from career DNA
    2. Google Jobs (SerpAPI) fetches results, newest first
    3. Brain scores each job
    4. Store in Postgres
    """
    await init_tables()

    career_dna = career_dna or {}
    existing_keys = await get_existing_keys()

    # ── Step 1: Brain generates search queries ─────────────────────────────
    queries = await _brain_generate_queries(career_dna)

    if not queries:
        # No Brain response — build minimal queries from whatever we have
        roles = career_dna.get("role_keywords") or career_dna.get("jobFunctions") or []
        locs  = career_dna.get("preferred_locations") or career_dna.get("locations") or ["India"]
        loc   = locs[0] if locs else "India"
        queries = [f"{r} {loc}" for r in roles[:4]] if roles else []
        logger.info("Using fallback queries: %s", queries)

    searched = 0
    found    = 0
    new_count = 0

    # ── Step 2: Collect raw results from Google Jobs (or AI fallback) ─────
    raw_jobs: list[tuple] = []   # (RawSearchResult, ParsedJob)

    if queries:
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
            for query in queries[:6]:
                logger.info("Google Jobs query: %s", query)
                try:
                    raw_results = await search_jobs_multi_window(
                        query, source or "google_jobs", target_count=5, client=client
                    )
                    searched += 1
                    found    += len(raw_results)
                    for raw in raw_results:
                        job = parse_result(raw)
                        if job and job.job_key not in existing_keys:
                            raw_jobs.append((raw, job))
                            existing_keys.add(job.job_key)
                    await asyncio.sleep(0.5)
                except Exception as exc:
                    logger.warning("Query failed [%s]: %s", query, exc)

    # AI fallback when no SERPAPI_KEY or zero results
    if not raw_jobs:
        logger.info("No SERPAPI results — using AI job generation fallback")
        ai_results = await ai_generate_jobs(queries, career_dna, count=15)
        found += len(ai_results)
        for raw in ai_results:
            job = parse_result(raw)
            if job and job.job_key not in existing_keys:
                raw_jobs.append((raw, job))
                existing_keys.add(job.job_key)

    if not raw_jobs:
        logger.info("Pipeline complete: no jobs found")
        return {"searched": searched, "found": found, "new": 0}

    # ── Step 3: Score ALL jobs in parallel via Brain AI ───────────────────
    logger.info("Scoring %d jobs with Brain AI (parallel)…", len(raw_jobs))

    async def _prepare_and_score(raw, job):
        contact  = extract_contact(job)
        job_data = job.model_dump()
        job_data["date_posted"] = raw.date_posted or ""
        job_data["source"]      = raw.source
        job_data["salary"]      = raw.salary or job_data.get("salary", "")
        job_data["via"]         = raw.via or ""
        job_data["thumbnail"]   = raw.thumbnail or ""
        job_data["job_type"]    = raw.job_type or job_data.get("job_type", "")
        job_data = await _brain_score_job(job_data, career_dna)
        if contact:
            job_data["contact_email"]   = contact.contact_email
            job_data["recruiter_name"]  = contact.recruiter_name
            job_data["recruiter_title"] = contact.recruiter_title
        return job_data

    scored_jobs = await asyncio.gather(*[_prepare_and_score(r, j) for r, j in raw_jobs])

    # ── Step 4: Store results, sorted so highest scores persist first ──────
    for job_data in sorted(scored_jobs, key=lambda x: x.get("match_score", 0), reverse=True):
        inserted = await upsert_job(job_data)
        if inserted:
            new_count += 1

    logger.info("Pipeline complete: queries=%d found=%d new=%d", searched, found, new_count)
    return {"searched": searched, "found": found, "new": new_count}
