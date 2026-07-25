from __future__ import annotations

"""FastAPI router for job discovery endpoints."""

from typing import Optional
from fastapi import APIRouter, HTTPException, BackgroundTasks, Query, Request
from pydantic import BaseModel

from authn import SessionConfig, require_person_access
from settings import settings as app_settings

from .storage import get_jobs, get_job_stats, add_search_config, get_search_configs, init_tables
from .run_scrape import run_pipeline

router = APIRouter(prefix="/jobs", tags=["Job Discovery"])
_auth_session_config = SessionConfig.from_settings(app_settings)


class AddSearchConfigRequest(BaseModel):
    query: str
    source: str = "general"


class TriggerScrapeRequest(BaseModel):
    source: Optional[str] = None
    career_dna: Optional[dict] = None


@router.get("/discovered")
async def list_discovered_jobs(
    person_id: str = Query(..., min_length=1),
    min_score: int = 0,
    source: Optional[str] = None,
    quality: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
    http_request: Request = None,
):
    """List one person's discovered jobs with optional filters."""
    if not person_id.strip():
        raise HTTPException(status_code=422, detail="person_id must not be blank")
    person_id = require_person_access(
        http_request,
        person_id.strip(),
        _auth_session_config,
    )
    try:
        await init_tables()
        jobs = await get_jobs(
            person_id=person_id,
            min_score=min_score,
            source=source,
            quality=quality,
            limit=limit,
            offset=offset,
        )
        return {"jobs": jobs, "count": len(jobs)}
    except Exception as exc:
        raise HTTPException(500, str(exc))


@router.get("/stats")
async def job_discovery_stats():
    """Get aggregate stats for the job discovery system."""
    try:
        await init_tables()
        return await get_job_stats()
    except Exception as exc:
        raise HTTPException(500, str(exc))


@router.get("/search-configs")
async def list_search_configs(source: Optional[str] = None):
    """List all search query configurations."""
    try:
        await init_tables()
        configs = await get_search_configs(source)
        return {"configs": configs}
    except Exception as exc:
        raise HTTPException(500, str(exc))


@router.post("/search-configs")
async def create_search_config(req: AddSearchConfigRequest):
    """Add a new search query to the scraping schedule."""
    try:
        await init_tables()
        config = await add_search_config(req.query, req.source)
        return config
    except Exception as exc:
        raise HTTPException(500, str(exc))


@router.post("/scrape")
async def trigger_scrape(req: TriggerScrapeRequest, background_tasks: BackgroundTasks):
    """
    Manually trigger a scraping run.
    Runs in the background — returns immediately.
    """
    async def _run():
        await run_pipeline(source=req.source, career_dna=req.career_dna)

    background_tasks.add_task(_run)
    return {"status": "started", "message": "Scraping pipeline triggered in background"}


class PersonScrapeRequest(BaseModel):
    person_id: str
    job_functions: Optional[list[str]] = None
    locations: Optional[list[str]] = None
    job_types: Optional[list[str]] = None
    current_title: Optional[str] = None
    target_title: Optional[str] = None
    skills: Optional[list[str]] = None
    experience_years: Optional[str] = None
    resume_summary: Optional[str] = None
    salary_expectation: Optional[str] = None


@router.post("/scrape-for-person")
async def scrape_for_person(
    req: PersonScrapeRequest,
    background_tasks: BackgroundTasks,
    http_request: Request = None,
):
    """
    Trigger job discovery for a specific person.
    1. Persists onboarding choices to semantic memory
    2. Merges with resume data already in semantic memory
    3. Builds targeted search queries; Google Jobs fetches results; 5-factor scoring
    """
    person_id = require_person_access(
        http_request,
        req.person_id.strip(),
        _auth_session_config,
    )

    # Baseline career_dna from the request (onboarding data)
    career_dna = {
        "person_id":           person_id,
        "role_keywords":       req.job_functions or [],
        "job_functions":       req.job_functions or [],
        "preferred_locations": req.locations or [],
        "locations":           req.locations or [],
        "job_types":           req.job_types or [],
        "current_title":       req.current_title or "",
        "target_title":        req.target_title or (req.job_functions[0] if req.job_functions else ""),
        "core_skills":         req.skills or [],
        "skills":              req.skills or [],
        "experience_years":    req.experience_years or "",
        "resume_summary":      req.resume_summary or "",
        "salary_expectation":  req.salary_expectation or "",
    }

    async def _run():
        # 1. Persist onboarding choices to semantic memory
        try:
            from memory import semantic, episodic
            facts = []
            if req.target_title:
                facts.append({"fact_type": "career_intent", "fact_key": "target_role",     "fact_value": req.target_title,  "confidence": 1.0})
            if req.current_title:
                facts.append({"fact_type": "career_intent", "fact_key": "current_title",   "fact_value": req.current_title, "confidence": 0.9})
            if req.experience_years:
                facts.append({"fact_type": "career_intent", "fact_key": "experience_years","fact_value": req.experience_years, "confidence": 0.9})
            if req.locations:
                facts.append({"fact_type": "preference", "fact_key": "preferred_locations","fact_value": req.locations,     "confidence": 1.0})
            if req.job_types:
                facts.append({"fact_type": "preference", "fact_key": "job_types",          "fact_value": req.job_types,     "confidence": 1.0})
            if req.job_functions:
                facts.append({"fact_type": "preference", "fact_key": "job_functions",      "fact_value": req.job_functions, "confidence": 1.0})
            if req.salary_expectation:
                facts.append({"fact_type": "salary", "fact_key": "expectation",            "fact_value": req.salary_expectation, "confidence": 1.0})
            if facts:
                await semantic.upsert_many(person_id, facts, source="onboarding")

            # Log onboarding completion
            await episodic.write_event(
                person_id=person_id,
                turn_type="onboarding_completed",
                content={
                    "target_role": req.target_title,
                    "locations": req.locations,
                    "job_types": req.job_types,
                    "salary_expectation": req.salary_expectation,
                },
            )

            # 2. Merge with richer resume data already in semantic memory
            mem_dna = await semantic.get_career_dna(person_id)
            for key, val in mem_dna.items():
                if val and not career_dna.get(key):
                    career_dna[key] = val
            # Skills: merge resume skills + onboarding skills
            mem_skills = mem_dna.get("skills", [])
            req_skills  = req.skills or []
            merged_skills = list(dict.fromkeys(req_skills + mem_skills))  # dedupe, req first
            if merged_skills:
                career_dna["skills"]      = merged_skills
                career_dna["core_skills"] = merged_skills

        except Exception as mem_exc:
            import logging
            logging.getLogger("scrape_api").warning("Memory read/write failed (non-fatal): %s", mem_exc)

        # 3. Run the job discovery pipeline with enriched career_dna
        await run_pipeline(career_dna=career_dna)

    background_tasks.add_task(_run)
    return {"status": "started", "person_id": person_id}


# ── Job Interaction Tracking ──────────────────────────────────────────────────

class JobInteractionRequest(BaseModel):
    person_id: str
    job_id: int
    job_title: str
    company: str
    action: str   # saved | applied | dismissed | viewed


@router.post("/interaction")
async def record_job_interaction(
    req: JobInteractionRequest,
    http_request: Request = None,
):
    """
    Record a job seeker action (save, apply, dismiss, view) to episodic memory.
    Called from the UI when user interacts with a job card.
    """
    valid_actions = {"saved", "applied", "dismissed", "viewed"}
    if req.action not in valid_actions:
        raise HTTPException(status_code=400, detail=f"action must be one of {valid_actions}")
    person_id = require_person_access(
        http_request,
        req.person_id.strip(),
        _auth_session_config,
    )

    try:
        from memory import episodic
        await episodic.write_event(
            person_id=person_id,
            turn_type=f"job_{req.action}",
            content={
                "job_id":    req.job_id,
                "job_title": req.job_title,
                "company":   req.company,
                "action":    req.action,
            },
        )
    except Exception as e:
        # Non-fatal — interaction logging should never block the user
        import logging
        logging.getLogger("scrape_api").warning("Interaction log failed: %s", e)

    return {"status": "ok", "action": req.action, "job_id": req.job_id}


@router.get("/interactions/{person_id}")
async def get_job_interactions(
    person_id: str,
    http_request: Request = None,
):
    """Return saved/applied/dismissed job IDs for a person."""
    person_id = require_person_access(
        http_request,
        person_id.strip(),
        _auth_session_config,
    )
    try:
        from memory import episodic
        return await episodic.get_job_interactions(person_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
