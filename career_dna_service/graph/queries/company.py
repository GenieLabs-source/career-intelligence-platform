from __future__ import annotations

"""
Company DNA graph queries — Step 17.
Nodes: Company, CompanyCulture, CompBand, HiringProcess, Department
"""

import uuid
from datetime import datetime
from ..neo4j_client import run_query


# ── Company CRUD ──────────────────────────────────────────────────────────────

async def upsert_company(data: dict) -> dict:
    """Create or update a Company node."""
    company_id = data.get("id") or str(uuid.uuid4())
    result = await run_query("""
        MERGE (c:Company {id: $id})
        SET c.name            = $name,
            c.website         = $website,
            c.industry        = $industry,
            c.size            = $size,
            c.founded_year    = $founded_year,
            c.hq_location     = $hq_location,
            c.description     = $description,
            c.linkedin_url    = $linkedin_url,
            c.updated_at      = datetime()
        RETURN c.id AS id, c.name AS name
    """, {
        "id":           company_id,
        "name":         data.get("name", ""),
        "website":      data.get("website", ""),
        "industry":     data.get("industry", ""),
        "size":         data.get("size", ""),
        "founded_year": data.get("founded_year"),
        "hq_location":  data.get("hq_location", ""),
        "description":  data.get("description", ""),
        "linkedin_url": data.get("linkedin_url", ""),
    })
    return {"id": company_id, "name": data.get("name", ""), "created": True}


async def get_company(company_id: str) -> dict | None:
    rows = await run_query("""
        MATCH (c:Company {id: $id})
        OPTIONAL MATCH (c)-[:HAS_CULTURE]->(cu:CompanyCulture)
        OPTIONAL MATCH (c)-[:HAS_COMP_BAND]->(cb:CompBand)
        OPTIONAL MATCH (c)-[:HAS_DEPARTMENT]->(d:Department)
        OPTIONAL MATCH (c)-[:HAS_HIRING_PROCESS]->(hp:HiringProcess)
        WITH c, cu,
             COLLECT(DISTINCT {
                 level: cb.role_level, min: cb.min_salary,
                 max: cb.max_salary, currency: cb.currency
             }) AS comp_bands,
             COLLECT(DISTINCT {
                 name: d.name, head_count: d.head_count, open_roles: d.open_roles
             }) AS departments,
             COLLECT(DISTINCT {
                 avg_days: hp.avg_time_to_hire_days,
                 rounds: hp.interview_rounds, jd_id: hp.jd_id
             }) AS hiring_processes
        RETURN c.id AS id, c.name AS name, c.website AS website,
               c.industry AS industry, c.size AS size,
               c.founded_year AS founded_year, c.hq_location AS hq_location,
               c.description AS description, c.linkedin_url AS linkedin_url,
               cu.values AS culture_values, cu.work_style AS work_style,
               cu.remote_policy AS remote_policy, cu.team_vibe AS team_vibe,
               cu.interview_style AS interview_style,
               comp_bands, departments, hiring_processes
    """, {"id": company_id})
    if not rows:
        return None
    r = dict(rows[0])
    # Parse culture values if stored as string
    if isinstance(r.get("culture_values"), str):
        r["culture_values"] = [v.strip() for v in r["culture_values"].split(",")]
    return r


async def list_companies(limit: int = 50) -> list[dict]:
    rows = await run_query("""
        MATCH (c:Company)
        OPTIONAL MATCH (c)-[:HAS_JD]->(jd:JobDescription)
        WITH c, COUNT(jd) AS open_jds
        RETURN c.id AS id, c.name AS name, c.industry AS industry,
               c.size AS size, c.hq_location AS hq_location, open_jds
        ORDER BY c.name
        LIMIT $limit
    """, {"limit": limit})
    return [dict(r) for r in rows]


# ── Company Culture ───────────────────────────────────────────────────────────

async def upsert_culture(company_id: str, data: dict) -> dict:
    values = data.get("values", [])
    values_str = ", ".join(values) if isinstance(values, list) else str(values)
    await run_query("""
        MATCH (c:Company {id: $cid})
        MERGE (c)-[:HAS_CULTURE]->(cu:CompanyCulture {company_id: $cid})
        SET cu.values          = $values,
            cu.work_style      = $work_style,
            cu.remote_policy   = $remote_policy,
            cu.team_vibe       = $team_vibe,
            cu.interview_style = $interview_style,
            cu.growth_focus    = $growth_focus,
            cu.updated_at      = datetime()
    """, {
        "cid":            company_id,
        "values":         values_str,
        "work_style":     data.get("work_style", ""),
        "remote_policy":  data.get("remote_policy", ""),
        "team_vibe":      data.get("team_vibe", ""),
        "interview_style": data.get("interview_style", ""),
        "growth_focus":   data.get("growth_focus", ""),
    })
    return {"company_id": company_id, "culture_updated": True}


# ── Comp Bands ────────────────────────────────────────────────────────────────

async def upsert_comp_band(company_id: str, data: dict) -> dict:
    band_id = str(uuid.uuid4())
    await run_query("""
        MATCH (c:Company {id: $cid})
        MERGE (c)-[:HAS_COMP_BAND]->(cb:CompBand {company_id: $cid, role_level: $level})
        SET cb.id          = $bid,
            cb.min_salary  = $min_salary,
            cb.max_salary  = $max_salary,
            cb.currency    = $currency,
            cb.equity_pct  = $equity_pct,
            cb.bonus_pct   = $bonus_pct,
            cb.updated_at  = datetime()
    """, {
        "cid":        company_id,
        "bid":        band_id,
        "level":      data.get("role_level", ""),
        "min_salary": data.get("min_salary", 0),
        "max_salary": data.get("max_salary", 0),
        "currency":   data.get("currency", "INR"),
        "equity_pct": data.get("equity_pct", 0),
        "bonus_pct":  data.get("bonus_pct", 0),
    })
    return {"company_id": company_id, "role_level": data.get("role_level"), "updated": True}


# ── Departments ───────────────────────────────────────────────────────────────

async def upsert_department(company_id: str, data: dict) -> dict:
    await run_query("""
        MATCH (c:Company {id: $cid})
        MERGE (c)-[:HAS_DEPARTMENT]->(d:Department {company_id: $cid, name: $name})
        SET d.head_count = $head_count,
            d.open_roles = $open_roles,
            d.budget_band = $budget_band,
            d.updated_at = datetime()
    """, {
        "cid":         company_id,
        "name":        data.get("name", ""),
        "head_count":  data.get("head_count", 0),
        "open_roles":  data.get("open_roles", 0),
        "budget_band": data.get("budget_band", ""),
    })
    return {"company_id": company_id, "department": data.get("name")}


# ── Hiring Process / Velocity ─────────────────────────────────────────────────

async def record_hiring_process(company_id: str, jd_id: str, data: dict) -> dict:
    """Record hiring process metadata per JD (rounds, timelines, interviewers)."""
    await run_query("""
        MATCH (c:Company {id: $cid})
        MERGE (c)-[:HAS_HIRING_PROCESS]->(hp:HiringProcess {company_id: $cid, jd_id: $jd_id})
        SET hp.avg_time_to_hire_days = $avg_days,
            hp.interview_rounds      = $rounds,
            hp.interviewers          = $interviewers,
            hp.process_notes         = $notes,
            hp.updated_at            = datetime()
    """, {
        "cid":          company_id,
        "jd_id":        jd_id,
        "avg_days":     data.get("avg_time_to_hire_days", 30),
        "rounds":       data.get("interview_rounds", 3),
        "interviewers": str(data.get("interviewers", [])),
        "notes":        data.get("process_notes", ""),
    })
    return {"company_id": company_id, "jd_id": jd_id, "recorded": True}


async def get_hiring_velocity(company_id: str) -> dict:
    """Aggregate hiring velocity stats for a company."""
    rows = await run_query("""
        MATCH (c:Company {id: $cid})-[:HAS_HIRING_PROCESS]->(hp:HiringProcess)
        RETURN AVG(hp.avg_time_to_hire_days) AS avg_days,
               AVG(hp.interview_rounds)       AS avg_rounds,
               COUNT(hp)                      AS total_processes
    """, {"cid": company_id})
    if rows:
        r = dict(rows[0])
        return {
            "company_id":       company_id,
            "avg_days_to_hire": round(r.get("avg_days") or 0, 1),
            "avg_rounds":       round(r.get("avg_rounds") or 0, 1),
            "total_processes":  r.get("total_processes", 0),
        }
    return {"company_id": company_id, "avg_days_to_hire": 0, "avg_rounds": 0, "total_processes": 0}


# ── JD ↔ Company linkage ──────────────────────────────────────────────────────

async def link_jd_to_company(company_id: str, jd_id: str, jd_data: dict) -> None:
    """Create a JobDescription node linked to the Company."""
    await run_query("""
        MATCH (c:Company {id: $cid})
        MERGE (jd:JobDescription {id: $jd_id})
        SET jd.title              = $title,
            jd.department         = $dept,
            jd.seniority          = $seniority,
            jd.status             = $status,
            jd.hiring_manager     = $hiring_manager,
            jd.ta_lead            = $ta_lead,
            jd.created_at         = datetime()
        MERGE (c)-[:HAS_JD]->(jd)
    """, {
        "cid":            company_id,
        "jd_id":          jd_id,
        "title":          jd_data.get("job_title", ""),
        "dept":           jd_data.get("department", ""),
        "seniority":      jd_data.get("seniority", ""),
        "status":         jd_data.get("status", "draft"),
        "hiring_manager": jd_data.get("hiring_manager_name", ""),
        "ta_lead":        jd_data.get("ta_lead_name", ""),
    })


# ── Shortlist ─────────────────────────────────────────────────────────────────

async def create_shortlist_entry(jd_id: str, person_id: str, data: dict) -> dict:
    """Add a candidate to the shortlist for a JD."""
    await run_query("""
        MERGE (jd:JobDescription {id: $jd_id})
        ON CREATE SET jd.created_at = datetime()
        MATCH (p:Person {id: $pid})
        MERGE (jd)-[sl:SHORTLISTED]->(p)
        SET sl.match_score    = $score,
            sl.tier           = $tier,
            sl.stage          = $stage,
            sl.notes          = $notes,
            sl.shortlisted_at = datetime()
    """, {
        "jd_id": jd_id,
        "pid":   person_id,
        "score": data.get("match_score", 0),
        "tier":  data.get("tier", "Weak"),
        "stage": data.get("stage", "sourced"),
        "notes": data.get("notes", ""),
    })
    return {"jd_id": jd_id, "person_id": person_id, "stage": data.get("stage", "sourced")}


async def get_shortlist(jd_id: str) -> list[dict]:
    rows = await run_query("""
        MATCH (jd:JobDescription {id: $jd_id})-[sl:SHORTLISTED]->(p:Person)
        OPTIONAL MATCH (p)-[hs:HAS_SKILL]->(s:Skill)
        WITH p, sl, COLLECT(DISTINCT coalesce(s.name, s.display_name))[0..5]
          AS top_skills
        RETURN p.id AS person_id,
               'Candidate #' + toString(id(p)) AS display_name,
               sl.match_score AS match_score,
               sl.tier AS tier,
               sl.stage AS stage,
               sl.notes AS notes,
               toString(sl.shortlisted_at) AS shortlisted_at,
               top_skills
        ORDER BY sl.match_score DESC
    """, {"jd_id": jd_id})
    return [dict(r) for r in rows]


async def update_shortlist_stage(jd_id: str, person_id: str, stage: str, notes: str = "") -> dict:
    await run_query("""
        MATCH (jd:JobDescription {id: $jd_id})-[sl:SHORTLISTED]->(p:Person {id: $pid})
        SET sl.stage = $stage, sl.notes = $notes, sl.updated_at = datetime()
    """, {"jd_id": jd_id, "pid": person_id, "stage": stage, "notes": notes})
    return {"jd_id": jd_id, "person_id": person_id, "stage": stage}


# ── Analytics ─────────────────────────────────────────────────────────────────

async def get_recruiter_analytics(company_id: str) -> dict:
    """Pipeline funnel + source breakdown for a company."""
    funnel = await run_query("""
        MATCH (c:Company {id: $cid})-[:HAS_JD]->(jd:JobDescription)
               -[sl:SHORTLISTED]->(p:Person)
        RETURN sl.stage AS stage, COUNT(p) AS cnt
        ORDER BY cnt DESC
    """, {"cid": company_id})

    jd_stats = await run_query("""
        MATCH (c:Company {id: $cid})-[:HAS_JD]->(jd:JobDescription)
        RETURN jd.status AS status, COUNT(jd) AS cnt
    """, {"cid": company_id})

    velocity = await get_hiring_velocity(company_id)
    return {
        "company_id": company_id,
        "funnel":     [dict(r) for r in funnel],
        "jd_summary": [dict(r) for r in jd_stats],
        "velocity":   velocity,
    }
