from __future__ import annotations

"""
PostgreSQL storage for the job scraper.
Tables:
  - discovered_jobs — all scraped + scored jobs
  - job_search_configs — search queries (replaces Google Sheet "Search Strings_*")
"""

import os
from datetime import datetime
from typing import Any, Optional

import asyncpg

_user = os.getenv("POSTGRES_USER", "brain")
_pass = os.getenv("POSTGRES_PASSWORD", "brainsecret")
_db   = os.getenv("POSTGRES_DB", "brain")
_host = os.getenv("POSTGRES_HOST", "brain_postgres")
_port = os.getenv("POSTGRES_PORT", "5432")
DSN = os.getenv("DATABASE_URL", f"postgresql://{_user}:{_pass}@{_host}:{_port}/{_db}")

_pool: asyncpg.Pool | None = None


async def get_pool() -> asyncpg.Pool:
    global _pool
    if _pool is None:
        _pool = await asyncpg.create_pool(DSN, min_size=1, max_size=5)
    return _pool


async def init_tables() -> None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS job_search_configs (
                id          SERIAL PRIMARY KEY,
                query       TEXT NOT NULL,
                source      VARCHAR(50) NOT NULL DEFAULT 'general',
                enabled     BOOLEAN DEFAULT TRUE,
                created_at  TIMESTAMPTZ DEFAULT NOW()
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS discovered_jobs (
                id              SERIAL PRIMARY KEY,
                job_key         TEXT NOT NULL,
                title           TEXT,
                company         TEXT,
                role            TEXT,
                url             TEXT,
                description     TEXT,
                location        TEXT,
                salary          TEXT,
                date_posted     TEXT,
                experience_years TEXT,
                job_type        TEXT,
                required_skills TEXT,
                source          VARCHAR(50),
                match_score     INT DEFAULT 0,
                match_quality   VARCHAR(20),
                match_reasons   TEXT,
                red_flags       TEXT,
                career_dna_score INT DEFAULT 0,
                industry_score   INT DEFAULT 0,
                salary_score     INT DEFAULT 0,
                growth_score     INT DEFAULT 0,
                top_reasons      TEXT,
                match_source     TEXT DEFAULT 'local',
                match_trace_id   TEXT,
                analysis_mode    TEXT,
                ai_semantic_used BOOLEAN DEFAULT FALSE,
                fallback_used    BOOLEAN DEFAULT FALSE,
                match_scored_at  TIMESTAMPTZ,
                contact_email   TEXT,
                recruiter_name  TEXT,
                recruiter_title TEXT,
                discovered_at   TIMESTAMPTZ DEFAULT NOW(),
                UNIQUE(job_key)
            )
        """)
        # Migrate existing tables — add new columns if not present
        for col, definition in [
            ("job_type",        "TEXT"),
            ("required_skills", "TEXT"),
            ("career_dna_score","INT DEFAULT 0"),
            ("industry_score",  "INT DEFAULT 0"),
            ("salary_score",    "INT DEFAULT 0"),
            ("growth_score",    "INT DEFAULT 0"),
            ("top_reasons",     "TEXT"),
            ("match_source",    "TEXT DEFAULT 'local'"),
            ("match_trace_id",  "TEXT"),
            ("analysis_mode",   "TEXT"),
            ("ai_semantic_used","BOOLEAN DEFAULT FALSE"),
            ("fallback_used",   "BOOLEAN DEFAULT FALSE"),
            ("match_scored_at", "TIMESTAMPTZ"),
            ("via",             "TEXT"),
            ("thumbnail",       "TEXT"),
        ]:
            try:
                await conn.execute(f"ALTER TABLE discovered_jobs ADD COLUMN IF NOT EXISTS {col} {definition}")
            except Exception:
                pass
        # Insert default search configs if table is empty
        count = await conn.fetchval("SELECT COUNT(*) FROM job_search_configs")
        if count == 0:
            from .scraper import DEFAULT_SEARCH_CONFIGS
            await conn.executemany(
                "INSERT INTO job_search_configs (query, source) VALUES ($1, $2)",
                [(c["query"], c["source"]) for c in DEFAULT_SEARCH_CONFIGS],
            )


async def get_search_configs(source: Optional[str] = None) -> list[dict]:
    pool = await get_pool()
    async with pool.acquire() as conn:
        if source:
            rows = await conn.fetch(
                "SELECT * FROM job_search_configs WHERE enabled=TRUE AND source=$1", source
            )
        else:
            rows = await conn.fetch("SELECT * FROM job_search_configs WHERE enabled=TRUE")
    return [dict(r) for r in rows]


async def get_existing_keys() -> set[str]:
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT job_key FROM discovered_jobs")
    return {r["job_key"] for r in rows}


async def upsert_job(job_data: dict) -> bool:
    """Insert job if not duplicate. Returns True if inserted."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        existing = await conn.fetchval(
            "SELECT id FROM discovered_jobs WHERE job_key=$1", job_data["job_key"]
        )
        await conn.execute("""
            INSERT INTO discovered_jobs (
                job_key, title, company, role, url, description, location,
                salary, date_posted, experience_years, job_type, required_skills, source,
                match_score, match_quality, match_reasons, red_flags,
                career_dna_score, industry_score, salary_score, growth_score, top_reasons, match_source,
                match_trace_id, analysis_mode, ai_semantic_used, fallback_used, match_scored_at,
                via, thumbnail,
                contact_email, recruiter_name, recruiter_title
            ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19,$20,$21,$22,$23,$24,$25,$26,$27,$28,$29,$30,$31,$32,$33)
            ON CONFLICT (job_key) DO UPDATE SET
                match_score      = EXCLUDED.match_score,
                match_quality    = EXCLUDED.match_quality,
                match_reasons    = EXCLUDED.match_reasons,
                red_flags        = EXCLUDED.red_flags,
                career_dna_score = EXCLUDED.career_dna_score,
                industry_score   = EXCLUDED.industry_score,
                salary_score     = EXCLUDED.salary_score,
                salary           = CASE WHEN EXCLUDED.salary != '' THEN EXCLUDED.salary ELSE discovered_jobs.salary END,
                growth_score     = EXCLUDED.growth_score,
                top_reasons      = EXCLUDED.top_reasons,
                match_source     = EXCLUDED.match_source,
                match_trace_id   = EXCLUDED.match_trace_id,
                analysis_mode    = EXCLUDED.analysis_mode,
                ai_semantic_used = EXCLUDED.ai_semantic_used,
                fallback_used    = EXCLUDED.fallback_used,
                match_scored_at  = EXCLUDED.match_scored_at,
                via              = EXCLUDED.via,
                thumbnail        = EXCLUDED.thumbnail
        """,
            job_data.get("job_key", ""),
            job_data.get("title", ""),
            job_data.get("company", ""),
            job_data.get("role", ""),
            job_data.get("url", ""),
            job_data.get("description", ""),
            job_data.get("location", ""),
            job_data.get("salary", ""),
            job_data.get("date_posted", ""),
            job_data.get("experience_years", ""),
            job_data.get("job_type", ""),
            job_data.get("required_skills", ""),
            job_data.get("source", ""),
            job_data.get("match_score", 0),
            job_data.get("match_quality", "Low"),
            job_data.get("match_reasons", ""),
            job_data.get("red_flags", "None"),
            job_data.get("career_dna_score", 0),
            job_data.get("industry_score", 0),
            job_data.get("salary_score", 0),
            job_data.get("growth_score", 0),
            job_data.get("top_reasons", ""),
            job_data.get("match_source", "local"),
            job_data.get("match_trace_id"),
            job_data.get("analysis_mode"),
            bool(job_data.get("ai_semantic_used", False)),
            bool(job_data.get("fallback_used", False)),
            job_data.get("match_scored_at"),
            job_data.get("via", ""),
            job_data.get("thumbnail", ""),
            job_data.get("contact_email"),
            job_data.get("recruiter_name"),
            job_data.get("recruiter_title"),
        )
    return existing is None


async def get_jobs(
    min_score: int = 0,
    source: Optional[str] = None,
    quality: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
) -> list[dict]:
    pool = await get_pool()
    filters = ["match_score >= $1"]
    args: list[Any] = [min_score]
    idx = 2
    if source:
        filters.append(f"source = ${idx}")
        args.append(source)
        idx += 1
    if quality:
        filters.append(f"match_quality = ${idx}")
        args.append(quality)
        idx += 1
    where = " AND ".join(filters)
    args += [limit, offset]

    async with (await get_pool()).acquire() as conn:
        rows = await conn.fetch(
            f"""SELECT * FROM discovered_jobs WHERE {where}
                ORDER BY match_score DESC, discovered_at DESC
                LIMIT ${idx} OFFSET ${idx+1}""",
            *args,
        )
    return [dict(r) for r in rows]


async def add_search_config(query: str, source: str = "general") -> dict:
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "INSERT INTO job_search_configs (query, source) VALUES ($1, $2) RETURNING *",
            query, source,
        )
    return dict(row)


async def get_job_stats() -> dict:
    pool = await get_pool()
    async with pool.acquire() as conn:
        total = await conn.fetchval("SELECT COUNT(*) FROM discovered_jobs")
        high  = await conn.fetchval("SELECT COUNT(*) FROM discovered_jobs WHERE match_quality='High'")
        med   = await conn.fetchval("SELECT COUNT(*) FROM discovered_jobs WHERE match_quality='Medium'")
        today = await conn.fetchval(
            "SELECT COUNT(*) FROM discovered_jobs WHERE discovered_at >= NOW() - INTERVAL '24 hours'"
        )
    return {"total": total, "high_match": high, "medium_match": med, "added_today": today}
