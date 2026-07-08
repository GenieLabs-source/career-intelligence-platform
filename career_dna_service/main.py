from __future__ import annotations

import asyncio
import os
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, UploadFile, File, Form
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from .graph.neo4j_client import get_driver
from .graph.queries.trajectory import trajectory_query
from .graph.queries.skill_gap import skill_gap_query
from .ingestion.resume_pipeline import ingest_resume
from .ingestion.discovery_pipeline import (
    start_discovery,
    send_message,
    complete_discovery,
    get_session_status,
)
from .ingestion.file_parser import detect_format, extract_text_from_bytes, MAX_BYTES, SUPPORTED_MIME
from .ingestion.outcome_pipeline import (
    record_outcome,
    get_application_tracker,
    get_rejection_history,
    VALID_OUTCOME_TYPES,
)
from .ingestion.proof_of_work_pipeline import (
    ingest_github,
    ingest_manual_proof,
    get_proof_of_work,
    get_platform_connections,
)
from .job_scraper.api import router as jobs_router
from .job_scraper.scheduler import start_scheduler, stop_scheduler
from .job_scraper.storage import init_tables as init_job_tables

app = FastAPI(title="Career DNA Service", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(jobs_router)

# Lazy import to avoid import-time Redis connection failure
_cache = None


def _get_cache():
    global _cache
    if _cache is None:
        from brain_api.cache import redis_cache  # noqa: F401 — used via its functions directly
        import brain_api.cache as c
        _cache = c
    return _cache


# ── Startup / Shutdown ──────────────────────────────────────────────────────

def _asyncpg_dsn() -> str:
    dsn = os.environ.get("POSTGRES_DSN")
    if dsn:
        return dsn.replace("postgresql+asyncpg://", "postgresql://", 1)
    return (
        f"postgresql://{os.environ['POSTGRES_USER']}:{os.environ['POSTGRES_PASSWORD']}"
        f"@{os.environ.get('POSTGRES_HOST', 'postgres')}:{os.environ.get('POSTGRES_PORT', '5432')}"
        f"/{os.environ['POSTGRES_DB']}"
    )


def _graph_unavailable(exc: Exception) -> HTTPException:
    return HTTPException(
        status_code=503,
        detail="Career graph is unavailable right now. Start Neo4j and try again.",
    )


@app.on_event("startup")
async def _startup():
    get_driver()  # initialises the module-level driver singleton (not a coroutine)
    try:
        await init_job_tables()
        start_scheduler()
    except Exception:
        pass  # DB may not be ready at startup; will retry on first request


@app.on_event("shutdown")
async def _shutdown():
    from .graph.neo4j_client import _driver
    if _driver:
        await _driver.close()
    stop_scheduler()


# ── Health ──────────────────────────────────────────────────────────────────

@app.get("/health")
async def health():
    return {"status": "ok", "service": "career_dna"}


# ── Person Profile ──────────────────────────────────────────────────────────

@app.get("/career-dna/{person_id}")
async def get_career_dna_profile(person_id: str) -> dict[str, Any]:
    from .graph.neo4j_client import run_query
    from . import cache

    # Try cache first
    cached = await cache.get_career_dna(person_id)
    if cached:
        return cached

    try:
        rows = await run_query(
            """
            MATCH (p:Person {id: $person_id})
            WHERE p.deleted_at IS NULL
            OPTIONAL MATCH (p)-[hr:HELD_ROLE]->(r:Role)-[:AT_EMPLOYER]->(e:Employer)
            OPTIONAL MATCH (p)-[hs:HAS_SKILL]->(s:Skill)
            WITH p,
                 collect(DISTINCT {
                   sequence:    hr.sequence,
                   title:       r.title_canonical,
                   employer:    e.name_canonical,
                   seniority:   r.seniority_band,
                   function:    r.function_canonical,
                   is_current:  r.is_current,
                   start_date:  toString(r.start_date)
                 }) AS roles,
                 collect(DISTINCT {
                   skill_id:    s.canonical_id,
                   name:        s.name,
                   proficiency: hs.proficiency,
                   is_primary:  hs.is_primary,
                   years:       hs.years_of_use
                 }) AS skills
            RETURN p.id AS person_id, roles, skills
            """,
            {"person_id": person_id},
        )
    except Exception as exc:
        raise _graph_unavailable(exc) from exc

    if not rows:
        raise HTTPException(status_code=404, detail="Person not found")

    row = rows[0]
    result = {
        "person_id": row["person_id"],
        "roles": sorted(
            [r for r in row["roles"] if r.get("title")],
            key=lambda x: x.get("sequence", 99),
        ),
        "skills": [s for s in row["skills"] if s.get("skill_id")],
    }
    await cache.set_career_dna(person_id, result)
    return result


# ── Trajectory Query ─────────────────────────────────────────────────────────

class TrajectoryRequest(BaseModel):
    current_role: str
    current_seniority: str = "mid"
    target_role: str
    max_years: int = 5
    limit: int = 20


@app.post("/career-dna/trajectory")
async def get_trajectory(req: TrajectoryRequest) -> dict[str, Any]:
    from . import cache

    cached = await cache.get_trajectory(
        req.current_role, req.target_role, req.current_seniority, req.max_years
    )
    if cached:
        return cached

    try:
        result = await trajectory_query(
            current_role=req.current_role,
            current_seniority=req.current_seniority,
            target_role=req.target_role,
            max_years=req.max_years,
            limit=req.limit,
        )
    except Exception as exc:
        raise _graph_unavailable(exc) from exc
    await cache.set_trajectory(
        req.current_role, req.target_role, req.current_seniority, req.max_years, result
    )
    return result


# ── Skill Gap Query ──────────────────────────────────────────────────────────

@app.get("/career-dna/skill-gap")
async def get_skill_gap(candidate_id: str, target_role: str) -> dict[str, Any]:
    from . import cache

    cached = await cache.get_skill_gap(candidate_id, target_role)
    if cached:
        return {"candidate_id": candidate_id, "target_role": target_role, "gaps": cached}

    try:
        gaps = await skill_gap_query(candidate_id=candidate_id, target_role=target_role)
    except Exception as exc:
        raise _graph_unavailable(exc) from exc
    await cache.set_skill_gap(candidate_id, target_role, gaps)
    return {"candidate_id": candidate_id, "target_role": target_role, "gaps": gaps}


# ── Resume Ingestion ─────────────────────────────────────────────────────────

class ResumeIngestRequest(BaseModel):
    person_id: str
    resume_text: str


@app.post("/career-dna/ingest/resume")
async def ingest_resume_endpoint(req: ResumeIngestRequest) -> dict[str, Any]:
    from . import cache

    result = await ingest_resume(person_id=req.person_id, resume_text=req.resume_text)
    if result.get("status") == "error":
        raise HTTPException(status_code=422, detail=result)

    # Bust person's cache after ingest
    await cache.invalidate_person(req.person_id)

    # Kick off embedding generation for new roles (non-blocking)
    asyncio.create_task(_generate_embeddings(req.person_id))

    return result


@app.post("/career-dna/ingest/resume/upload")
async def upload_resume_file(
    person_id: str = Form(...),
    file: UploadFile = File(...),
) -> dict[str, Any]:
    """
    Pipeline 1 (extension) — accept PDF, DOCX, or TXT resume file.
    Extracts text, then passes to the same ingest_resume pipeline as text paste.
    """
    from . import cache

    # Size guard
    data = await file.read()
    if len(data) > MAX_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"File too large. Maximum size is {MAX_BYTES // (1024*1024)} MB.",
        )

    # Format detection
    content_type = file.content_type or ""
    fmt = detect_format(file.filename or "", content_type)
    if fmt is None:
        raise HTTPException(
            status_code=415,
            detail=f"Unsupported file type '{content_type}'. Accepted: PDF, DOCX, TXT. "
                   f"Supported MIME types: {list(SUPPORTED_MIME.keys())}",
        )

    # Extract text
    try:
        resume_text = extract_text_from_bytes(data, fmt)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    if len(resume_text.strip()) < 100:
        raise HTTPException(
            status_code=422,
            detail="Extracted text is too short to be a valid resume. "
                   "Please check your file or paste the text directly.",
        )

    # Run the same resume pipeline
    result = await ingest_resume(person_id=person_id, resume_text=resume_text)
    if result.get("status") == "error":
        raise HTTPException(status_code=422, detail=result)

    await cache.invalidate_person(person_id)
    asyncio.create_task(_generate_embeddings(person_id))

    return {
        **result,
        "filename": file.filename,
        "format": fmt,
        "extracted_chars": len(resume_text),
    }


async def _generate_embeddings(person_id: str) -> None:
    """Fire-and-forget: generate embeddings for roles ingested for this person."""
    try:
        from .embeddings import embed_person, embed_role, embed_skill
        from .graph.queries.profile import get_career_narrative, get_full_profile

        summary = await get_career_narrative(person_id)
        if summary:
            await embed_person(person_id, summary)

        profile = await get_full_profile(person_id)
        for role in profile.get("roles", [])[:8]:
            role_id = role.get("id")
            role_title = role.get("canonical") or role.get("title")
            if role_id and role_title:
                await embed_role(role_id, role_title)
        for skill in profile.get("skills", [])[:20]:
            skill_id = skill.get("id")
            skill_name = skill.get("name")
            if skill_id and skill_name:
                await embed_skill(skill_id, skill_name)
    except Exception:
        pass  # Non-critical — embeddings improve vector search but aren't required


# ── Event Log Write ──────────────────────────────────────────────────────────

class EventRequest(BaseModel):
    person_id: str
    operation: str
    target_type: str
    target_id: str
    source: str
    new_value: dict | None = None
    old_value: dict | None = None
    confidence: float | None = None
    trace_id: str | None = None


@app.post("/career-dna/events")
async def write_event(req: EventRequest) -> dict[str, Any]:
    import asyncpg
    import json

    conn = await asyncpg.connect(_asyncpg_dsn())
    try:
        row_id = await conn.fetchval(
            """
            INSERT INTO event_log
              (person_id, operation, target_type, target_id,
               old_value, new_value, source, confidence, trace_id)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)
            RETURNING id::text
            """,
            req.person_id,
            req.operation,
            req.target_type,
            req.target_id,
            json.dumps(req.old_value) if req.old_value else None,
            json.dumps(req.new_value) if req.new_value else None,
            req.source,
            req.confidence,
            req.trace_id,
        )
    finally:
        await conn.close()

    return {"status": "ok", "event_id": row_id}


# ── Pipeline 4 — Outcome Ingestion ──────────────────────────────────────────

class OutcomeRequest(BaseModel):
    person_id: str
    application_id: str
    outcome_type: str
    company: str
    job_title: str
    metadata: dict | None = None


@app.post("/career-dna/outcomes")
async def ingest_outcome(req: OutcomeRequest) -> dict[str, Any]:
    try:
        return await record_outcome(
            person_id=req.person_id,
            application_id=req.application_id,
            outcome_type=req.outcome_type,
            company=req.company,
            job_title=req.job_title,
            metadata=req.metadata,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise _graph_unavailable(exc) from exc


@app.get("/career-dna/applications/{person_id}")
async def get_applications(person_id: str) -> dict[str, Any]:
    """Full application tracker with status counters and timeline."""
    try:
        return await get_application_tracker(person_id)
    except Exception as exc:
        raise _graph_unavailable(exc) from exc


@app.get("/career-dna/rejections/{person_id}")
async def get_rejections(person_id: str) -> dict[str, Any]:
    """All rejection records for rejection_analysis agent."""
    try:
        records = await get_rejection_history(person_id)
    except Exception as exc:
        raise _graph_unavailable(exc) from exc
    return {"person_id": person_id, "rejections": records, "total": len(records)}


@app.get("/career-dna/outcomes/types")
async def list_outcome_types() -> dict[str, Any]:
    """Return all valid outcome types."""
    return {"outcome_types": sorted(VALID_OUTCOME_TYPES)}


# ── Pipeline 5 — Proof of Work ───────────────────────────────────────────────

class GitHubIngestRequest(BaseModel):
    person_id: str
    username: str
    token: str | None = None  # personal access token, optional


class ManualProofRequest(BaseModel):
    person_id: str
    title: str
    description: str
    url: str | None = None
    proof_type: str  # project | publication | award | certification | case_study
    impact: str | None = None


@app.post("/career-dna/proof/github")
async def ingest_github_endpoint(req: GitHubIngestRequest) -> dict[str, Any]:
    try:
        return await ingest_github(req.person_id, req.username, req.token)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"GitHub or graph error: {str(exc)}")


@app.post("/career-dna/proof/manual")
async def ingest_manual_endpoint(req: ManualProofRequest) -> dict[str, Any]:
    try:
        return await ingest_manual_proof(
            person_id=req.person_id,
            title=req.title,
            description=req.description,
            url=req.url,
            proof_type=req.proof_type,
            impact=req.impact,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise _graph_unavailable(exc) from exc


@app.get("/career-dna/proof/{person_id}")
async def get_proof_endpoint(person_id: str) -> dict[str, Any]:
    try:
        return await get_proof_of_work(person_id)
    except Exception as exc:
        raise _graph_unavailable(exc) from exc


@app.get("/career-dna/platforms/{person_id}")
async def get_platforms_endpoint(person_id: str) -> dict[str, Any]:
    try:
        connections = await get_platform_connections(person_id)
    except Exception as exc:
        raise _graph_unavailable(exc) from exc
    return {"person_id": person_id, "connections": connections}


# ── Pipeline 2 — Discovery Chat ─────────────────────────────────────────────

class DiscoveryStartRequest(BaseModel):
    person_id: str
    career_dna_summary: str = ""


class DiscoveryMessageRequest(BaseModel):
    message: str


@app.post("/career-dna/discovery/start")
async def discovery_start(req: DiscoveryStartRequest) -> dict[str, Any]:
    try:
        return await start_discovery(req.person_id, req.career_dna_summary)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/career-dna/discovery/{session_id}/message")
async def discovery_message(session_id: str, req: DiscoveryMessageRequest) -> dict[str, Any]:
    try:
        return await send_message(session_id, req.message)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/career-dna/discovery/{session_id}/complete")
async def discovery_complete(session_id: str) -> dict[str, Any]:
    try:
        return await complete_discovery(session_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/career-dna/discovery/{session_id}/status")
async def discovery_status(session_id: str) -> dict[str, Any]:
    try:
        return await get_session_status(session_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


# ── Career DNA Full Profile ──────────────────────────────────────────────────

@app.get("/career-dna/profile/{person_id}")
async def get_full_profile_endpoint(person_id: str) -> dict[str, Any]:
    """Full Career DNA profile — all nodes: roles, skills, goals, motivators, proof, etc."""
    from .graph.queries.profile import get_full_profile
    try:
        return await get_full_profile(person_id)
    except Exception as exc:
        raise HTTPException(500, str(exc))


@app.get("/career-dna/narrative/{person_id}")
async def get_narrative(person_id: str) -> dict[str, Any]:
    """AI-ready Career DNA narrative string — for use as LLM context."""
    from .graph.queries.profile import get_career_narrative
    try:
        narrative = await get_career_narrative(person_id)
        return {"person_id": person_id, "narrative": narrative}
    except Exception as exc:
        raise HTTPException(500, str(exc))


# ── Application Tracker (enhanced) ───────────────────────────────────────────

@app.get("/career-dna/tracker/{person_id}")
async def get_tracker(person_id: str) -> dict[str, Any]:
    """
    Enhanced application tracker with:
    - Status counters (applied/screening/interview/offer/rejected/hired)
    - Per-application event timeline
    - Funnel stats
    """
    from .graph.queries.application_tracker import get_tracker_summary, get_pipeline_stats
    try:
        summary = await get_tracker_summary(person_id)
        stats = await get_pipeline_stats(person_id)
        return {**summary, "pipeline_stats": stats}
    except Exception as exc:
        raise HTTPException(500, str(exc))


@app.get("/career-dna/tracker/{person_id}/application/{application_id}")
async def get_application_detail_endpoint(person_id: str, application_id: str) -> dict[str, Any]:
    """Full detail for a single application including events, rejection records, salary offers."""
    from .graph.queries.application_tracker import get_application_detail
    detail = await get_application_detail(application_id)
    if not detail:
        raise HTTPException(404, f"Application {application_id} not found")
    return detail


# ── Referrals ────────────────────────────────────────────────────────────────

class ReferralJobRequest(BaseModel):
    referrer_person_id: str
    job_title: str
    company: str
    required_skills: list[str]
    seniority: str = "mid"
    location: str | None = None


class RecordReferralRequest(BaseModel):
    referrer_person_id: str
    referred_person_id: str
    job_title: str
    company: str


@app.post("/referrals/find-candidates")
async def find_referral_candidates(req: ReferralJobRequest) -> dict[str, Any]:
    """
    Referral matching — user posts a role, Brain returns best-fit anonymised candidates
    from the Career DNA graph, ranked by skill match.
    """
    from .graph.queries.referrals import find_candidates_for_role
    try:
        candidates = await find_candidates_for_role(
            required_skills=req.required_skills,
            seniority=req.seniority,
            location_pref=req.location,
        )
        return {
            "job_title": req.job_title,
            "company": req.company,
            "matched_candidates": candidates,
            "total": len(candidates),
        }
    except Exception as exc:
        raise HTTPException(500, str(exc))


@app.post("/referrals/record")
async def record_referral_endpoint(req: RecordReferralRequest) -> dict[str, Any]:
    """Record that a user referred a candidate to a role."""
    from .graph.queries.referrals import record_referral
    try:
        return await record_referral(
            referrer_person_id=req.referrer_person_id,
            referred_person_id=req.referred_person_id,
            job_title=req.job_title,
            company=req.company,
        )
    except Exception as exc:
        raise HTTPException(500, str(exc))


# ══════════════════════════════════════════════════════════════════════════════
# STEP 17 — COMPANY DNA
# ══════════════════════════════════════════════════════════════════════════════

class CompanyCreateRequest(BaseModel):
    name: str
    website: Optional[str] = None
    industry: Optional[str] = None
    size: Optional[str] = None
    founded_year: Optional[int] = None
    hq_location: Optional[str] = None
    description: Optional[str] = None
    linkedin_url: Optional[str] = None
    # Optional inline culture
    culture: Optional[dict] = None
    # Optional inline comp bands list
    comp_bands: Optional[list[dict]] = None


class CultureRequest(BaseModel):
    values: Optional[list[str]] = None
    work_style: Optional[str] = None
    remote_policy: Optional[str] = None
    team_vibe: Optional[str] = None
    interview_style: Optional[str] = None
    growth_focus: Optional[str] = None


class CompBandRequest(BaseModel):
    role_level: str
    min_salary: float
    max_salary: float
    currency: str = "INR"
    equity_pct: Optional[float] = None
    bonus_pct: Optional[float] = None


class DepartmentRequest(BaseModel):
    name: str
    head_count: Optional[int] = None
    open_roles: Optional[int] = None
    budget_band: Optional[str] = None


class HiringProcessRequest(BaseModel):
    avg_time_to_hire_days: Optional[int] = None
    interview_rounds: Optional[int] = None
    interviewers: Optional[list[str]] = None
    process_notes: Optional[str] = None


class ShortlistAddRequest(BaseModel):
    person_id: str
    match_score: Optional[float] = None
    tier: Optional[str] = None
    stage: str = "sourced"
    notes: Optional[str] = None


class ShortlistStageRequest(BaseModel):
    person_id: str
    stage: str
    notes: Optional[str] = None


@app.post("/company")
async def create_company(req: CompanyCreateRequest) -> dict[str, Any]:
    from .graph.queries.company import upsert_company, upsert_culture, upsert_comp_band
    try:
        result = await upsert_company(req.dict())
        cid = result["id"]
        if req.culture:
            await upsert_culture(cid, req.culture)
        if req.comp_bands:
            for band in req.comp_bands:
                await upsert_comp_band(cid, band)
        return result
    except Exception as exc:
        raise HTTPException(500, str(exc))


@app.get("/company/{company_id}")
async def get_company_endpoint(company_id: str) -> dict[str, Any]:
    from .graph.queries.company import get_company
    try:
        c = await get_company(company_id)
        if not c:
            raise HTTPException(404, "Company not found")
        return c
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(500, str(exc))


@app.get("/companies")
async def list_companies_endpoint(limit: int = 50) -> dict[str, Any]:
    from .graph.queries.company import list_companies
    try:
        return {"companies": await list_companies(limit)}
    except Exception as exc:
        raise HTTPException(500, str(exc))


@app.put("/company/{company_id}/culture")
async def update_culture(company_id: str, req: CultureRequest) -> dict[str, Any]:
    from .graph.queries.company import upsert_culture
    try:
        return await upsert_culture(company_id, req.dict(exclude_none=True))
    except Exception as exc:
        raise HTTPException(500, str(exc))


@app.post("/company/{company_id}/comp-bands")
async def add_comp_band(company_id: str, req: CompBandRequest) -> dict[str, Any]:
    from .graph.queries.company import upsert_comp_band
    try:
        return await upsert_comp_band(company_id, req.dict())
    except Exception as exc:
        raise HTTPException(500, str(exc))


@app.post("/company/{company_id}/departments")
async def add_department(company_id: str, req: DepartmentRequest) -> dict[str, Any]:
    from .graph.queries.company import upsert_department
    try:
        return await upsert_department(company_id, req.dict())
    except Exception as exc:
        raise HTTPException(500, str(exc))


@app.post("/company/{company_id}/jd/{jd_id}/hiring-process")
async def record_hiring_process_endpoint(
    company_id: str, jd_id: str, req: HiringProcessRequest
) -> dict[str, Any]:
    from .graph.queries.company import record_hiring_process
    try:
        return await record_hiring_process(company_id, jd_id, req.dict(exclude_none=True))
    except Exception as exc:
        raise HTTPException(500, str(exc))


@app.get("/company/{company_id}/velocity")
async def hiring_velocity(company_id: str) -> dict[str, Any]:
    from .graph.queries.company import get_hiring_velocity
    try:
        return await get_hiring_velocity(company_id)
    except Exception as exc:
        raise HTTPException(500, str(exc))


@app.get("/company/{company_id}/analytics")
async def company_analytics(company_id: str) -> dict[str, Any]:
    from .graph.queries.company import get_recruiter_analytics
    try:
        return await get_recruiter_analytics(company_id)
    except Exception as exc:
        raise HTTPException(500, str(exc))


# ── Shortlist endpoints ───────────────────────────────────────────────────────

@app.post("/jd/{jd_id}/shortlist")
async def add_to_shortlist(jd_id: str, req: ShortlistAddRequest) -> dict[str, Any]:
    from .graph.queries.company import create_shortlist_entry
    try:
        return await create_shortlist_entry(jd_id, req.person_id, req.dict(exclude_none=True))
    except Exception as exc:
        raise _graph_unavailable(exc) from exc


@app.get("/jd/{jd_id}/shortlist")
async def get_shortlist_endpoint(jd_id: str) -> dict[str, Any]:
    from .graph.queries.company import get_shortlist
    try:
        return {"jd_id": jd_id, "candidates": await get_shortlist(jd_id)}
    except Exception as exc:
        raise _graph_unavailable(exc) from exc


@app.put("/jd/{jd_id}/shortlist/stage")
async def update_stage(jd_id: str, req: ShortlistStageRequest) -> dict[str, Any]:
    from .graph.queries.company import update_shortlist_stage
    try:
        return await update_shortlist_stage(jd_id, req.person_id, req.stage, req.notes or "")
    except Exception as exc:
        raise _graph_unavailable(exc) from exc


# ── Soft Delete (GDPR tombstone) ─────────────────────────────────────────────

@app.delete("/career-dna/{person_id}")
async def tombstone_person(person_id: str) -> dict[str, Any]:
    """
    GDPR right-to-erasure: overwrite PII, retain structural nodes for aggregates.
    Never hard-deletes — uses tombstone pattern from System Design §7.2.
    """
    from .graph.neo4j_client import run_write
    from . import cache

    await run_write(
        """
        MATCH (p:Person {id: $person_id})
        SET p.deleted_at  = datetime(),
            p.email       = '[redacted]',
            p.name        = '[redacted]',
            p.embedding   = null
        """,
        {"person_id": person_id},
    )
    await cache.invalidate_person(person_id)
    return {"status": "tombstoned", "person_id": person_id}
