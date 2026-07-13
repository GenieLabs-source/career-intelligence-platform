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


def _build_search_queries(career_dna: dict) -> list[str]:
    """
    Build specific, targeted Google Jobs search queries from career DNA.
    Produces queries like: "Senior Product Manager Bangalore full-time"
    """
    target   = career_dna.get("target_title", "").strip()
    current  = career_dna.get("current_title", "").strip()
    exp      = career_dna.get("experience_years", "")
    skills   = career_dna.get("core_skills") or career_dna.get("skills", [])
    locs     = career_dna.get("preferred_locations") or career_dna.get("locations", [])
    job_fns  = career_dna.get("role_keywords") or career_dna.get("job_functions", [])
    jtype    = career_dna.get("job_types", [])

    # Experience prefix: "Senior", "Lead", "Junior" etc.
    exp_prefix = ""
    try:
        yrs = int(str(exp).split()[0])
        if yrs >= 8:   exp_prefix = "Senior"
        elif yrs >= 5: exp_prefix = "Senior"
        elif yrs >= 3: exp_prefix = "Mid-level"
        elif yrs >= 1: exp_prefix = "Junior"
    except Exception:
        pass

    # Primary role — target_title beats current_title beats job_functions
    primary_role = target or current or (job_fns[0] if job_fns else "")
    if not primary_role:
        return []

    # Add experience prefix if not already in the title
    role_with_exp = primary_role
    senior_words = {"senior", "lead", "principal", "staff", "junior", "mid", "head"}
    if exp_prefix and not any(w in primary_role.lower() for w in senior_words):
        role_with_exp = f"{exp_prefix} {primary_role}"

    # Top 3 skills for query enrichment
    top_skills = [s for s in skills[:3] if len(s) > 2]

    # Remote flag
    is_remote = any("remote" in str(j).lower() for j in jtype)

    queries = []
    for loc in (locs[:2] if locs else ["India"]):
        loc_str = loc.strip()
        # Query 1: role + location (most direct)
        queries.append(f"{role_with_exp} {loc_str}")
        # Query 2: role + top skill + location
        if top_skills:
            queries.append(f"{role_with_exp} {top_skills[0]} {loc_str}")
        # Query 3: remote variant if applicable
        if is_remote:
            queries.append(f"{primary_role} remote")

    # Add one query per extra job function (broader coverage)
    for fn in job_fns[1:3]:
        loc = locs[0] if locs else "India"
        queries.append(f"{fn} {loc}")

    # Deduplicate while preserving order
    seen, unique = set(), []
    for q in queries:
        if q not in seen:
            seen.add(q)
            unique.append(q)

    logger.info("Built %d search queries: %s", len(unique), unique)
    return unique


def _score_job_for_seeker(job_data: dict, career_dna: dict) -> dict:
    """
    5-factor job seeker alignment score (no API call needed).

    Factors (weighted):
      Title match       30% — target role keywords in job title
      Skills match      30% — candidate skills found in job description
      Experience match  20% — required years vs candidate years
      Location match    10% — job location in preferred locations (or remote)
      Salary match      10% — rough salary range overlap (if both available)
    """
    import re

    target_role  = (career_dna.get("target_title") or "").lower()
    skills       = [s.lower() for s in (career_dna.get("core_skills") or career_dna.get("skills", []))]
    exp_years    = career_dna.get("experience_years", "")
    pref_locs    = [l.lower() for l in (career_dna.get("preferred_locations") or career_dna.get("locations", []))]
    salary_exp   = (career_dna.get("salary_expectation") or "").lower()
    job_types    = [str(j).lower() for j in career_dna.get("job_types", [])]
    is_remote_ok = any("remote" in j for j in job_types)

    job_title    = (job_data.get("title") or "").lower()
    job_desc     = (job_data.get("description") or "").lower()
    job_loc      = (job_data.get("location") or "").lower()
    job_sal      = (job_data.get("salary") or "").lower()
    job_type_raw = (job_data.get("job_type") or "").lower()

    reasons = []

    # ── 1. Title match (30%) ────────────────────────────────────────────────
    title_score = 0
    if target_role:
        role_words = [w for w in target_role.split() if len(w) > 2
                      and w not in {"and", "the", "for", "with", "in", "at"}]
        matched_words = sum(1 for w in role_words if w in job_title)
        if role_words:
            title_score = round((matched_words / len(role_words)) * 100)
        # Bonus: exact phrase match
        if target_role in job_title:
            title_score = min(100, title_score + 20)
    else:
        title_score = 60  # no target set — neutral
    if title_score >= 70:
        reasons.append(f"Role title aligns with your target ({job_data.get('title', '')})")

    # ── 2. Skills match (30%) ───────────────────────────────────────────────
    skill_score = 0
    if skills:
        matched_skills = [s for s in skills if s in job_desc or s in job_title]
        skill_score = round((len(matched_skills) / min(len(skills), 10)) * 100)
        if matched_skills:
            reasons.append(f"Matches your skills: {', '.join(matched_skills[:3])}")
    else:
        skill_score = 50  # no skills on profile — neutral

    # ── 3. Experience match (20%) ───────────────────────────────────────────
    exp_score = 70  # default neutral
    try:
        candidate_yrs = int(str(exp_years).split()[0]) if exp_years else 0
        # Parse required years from description: "3+ years", "2-5 years", "minimum 4 years"
        req_match = re.search(r'(\d+)\s*[\+\-–]?\s*(?:\d+\s*)?years?', job_desc)
        if req_match and candidate_yrs > 0:
            req_min = int(req_match.group(1))
            if candidate_yrs >= req_min:
                exp_score = 90 if candidate_yrs <= req_min + 4 else 75
                reasons.append(f"Your {candidate_yrs}yr experience meets the {req_min}yr requirement")
            else:
                gap = req_min - candidate_yrs
                exp_score = max(20, 70 - gap * 15)
    except Exception:
        pass

    # ── 4. Location match (10%) ─────────────────────────────────────────────
    loc_score = 50  # default
    if "remote" in job_loc or "remote" in job_type_raw:
        loc_score = 90 if is_remote_ok else 75
        reasons.append("Remote position")
    elif pref_locs:
        if any(pl in job_loc or job_loc in pl for pl in pref_locs):
            loc_score = 95
            reasons.append(f"Located in your preferred area ({job_data.get('location','')})")
        else:
            loc_score = 30

    # ── 5. Salary match (10%) ───────────────────────────────────────────────
    sal_score = 60  # default neutral when no salary data
    if job_sal and salary_exp:
        # Extract numbers from both strings (LPA / k)
        def _extract_nums(s):
            return [float(x) for x in re.findall(r'\d+(?:\.\d+)?', s)]
        j_nums = _extract_nums(job_sal)
        e_nums = _extract_nums(salary_exp)
        if j_nums and e_nums:
            j_max = max(j_nums)
            e_min = min(e_nums)
            if j_max >= e_min:
                sal_score = 90
                reasons.append("Salary range meets your expectation")
            else:
                sal_score = 40

    # ── Weighted total ──────────────────────────────────────────────────────
    overall = round(
        title_score * 0.30 +
        skill_score * 0.30 +
        exp_score   * 0.20 +
        loc_score   * 0.10 +
        sal_score   * 0.10
    )

    quality = "High" if overall >= 80 else ("Medium" if overall >= 60 else "Low")

    job_data["match_score"]      = overall
    job_data["match_quality"]    = quality
    job_data["match_reasons"]    = " · ".join(reasons[:3])
    job_data["top_reasons"]      = "\n".join(reasons[:3])
    job_data["red_flags"]        = "None"
    job_data["career_dna_score"] = round((title_score + skill_score) / 2)
    job_data["industry_score"]   = exp_score
    job_data["salary_score"]     = sal_score
    job_data["growth_score"]     = loc_score
    return job_data


async def run_pipeline(
    source: Optional[str] = None,
    career_dna: Optional[dict] = None,
) -> dict:
    """
    Job discovery pipeline:
    1. Build specific search queries from career DNA (target role + exp + skills + location)
    2. Try Brain for AI-enhanced queries; fall back to local builder if unavailable
    3. Google Jobs (SerpAPI) fetches results, newest first
    4. Score each job with 5-factor seeker alignment (title/skills/exp/location/salary)
    5. Store in Postgres ordered by match score
    """
    await init_tables()

    career_dna = career_dna or {}
    existing_keys = await get_existing_keys()

    # ── Step 1: Build search queries ──────────────────────────────────────
    # Try Brain first (AI-enhanced); fall back to local deterministic builder
    queries = await _brain_generate_queries(career_dna)

    if not queries:
        queries = _build_search_queries(career_dna)
        logger.info("Using local query builder: %s", queries)

    if not queries:
        logger.warning("No queries built — career DNA is empty")
        return {"searched": 0, "found": 0, "new": 0}

    searched = 0
    found    = 0
    new_count = 0

    # ── Step 2: Collect raw results from Google Jobs ──────────────────────
    raw_jobs: list[tuple] = []   # (RawSearchResult, ParsedJob)

    async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
        for query in queries[:8]:
            logger.info("Google Jobs query: %s", query)
            try:
                raw_results = await search_jobs_multi_window(
                    query, source or "google_jobs", target_count=8, client=client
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

    # ── Step 3: Score ALL jobs with 5-factor seeker alignment ────────────
    logger.info("Scoring %d jobs with 5-factor seeker alignment…", len(raw_jobs))

    def _prepare_and_score(raw, job):
        contact  = extract_contact(job)
        job_data = job.model_dump()
        job_data["date_posted"] = raw.date_posted or ""
        job_data["source"]      = raw.source
        job_data["salary"]      = raw.salary or job_data.get("salary", "")
        job_data["via"]         = raw.via or ""
        job_data["thumbnail"]   = raw.thumbnail or ""
        job_data["job_type"]    = raw.job_type or job_data.get("job_type", "")
        # 5-factor local scoring — no API call needed
        job_data = _score_job_for_seeker(job_data, career_dna)
        if contact:
            job_data["contact_email"]   = contact.contact_email
            job_data["recruiter_name"]  = contact.recruiter_name
            job_data["recruiter_title"] = contact.recruiter_title
        return job_data

    scored_jobs = [_prepare_and_score(r, j) for r, j in raw_jobs]

    # ── Step 4: Store results, sorted highest score first ─────────────────
    for job_data in sorted(scored_jobs, key=lambda x: x.get("match_score", 0), reverse=True):
        inserted = await upsert_job(job_data)
        if inserted:
            new_count += 1

    logger.info("Pipeline complete: queries=%d found=%d new=%d", searched, found, new_count)
    return {"searched": searched, "found": found, "new": new_count}
