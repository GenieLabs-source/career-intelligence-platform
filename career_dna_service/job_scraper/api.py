from __future__ import annotations

"""FastAPI router for job discovery endpoints."""

from typing import Optional
from fastapi import APIRouter, HTTPException, BackgroundTasks
from pydantic import BaseModel

from .storage import get_jobs, get_job_stats, add_search_config, get_search_configs, init_tables
from .run_scrape import run_pipeline

router = APIRouter(prefix="/jobs", tags=["Job Discovery"])


class AddSearchConfigRequest(BaseModel):
    query: str
    source: str = "general"


class TriggerScrapeRequest(BaseModel):
    source: Optional[str] = None
    career_dna: Optional[dict] = None


@router.get("/discovered")
async def list_discovered_jobs(
    min_score: int = 0,
    source: Optional[str] = None,
    quality: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
):
    """List discovered jobs with optional filters."""
    try:
        await init_tables()
        jobs = await get_jobs(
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
async def scrape_for_person(req: PersonScrapeRequest, background_tasks: BackgroundTasks):
    """
    Trigger job discovery for a specific person.
    Builds targeted search queries; Google Jobs fetches results; 5-factor local scoring.
    Called immediately after resume upload from the UI.
    """
    career_dna = {
        "person_id":           req.person_id,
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
        await run_pipeline(career_dna=career_dna)

    background_tasks.add_task(_run)
    return {"status": "started", "person_id": req.person_id}
