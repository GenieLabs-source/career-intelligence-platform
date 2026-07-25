from __future__ import annotations

import hashlib
import math
import os
from contextlib import asynccontextmanager
from typing import Any, Literal, Optional

from fastapi import FastAPI, HTTPException, Request, Response, UploadFile, File, Form
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from ai_gateway import EmbeddingGateway, gateway
from authn import (
    SessionAuthMiddleware,
    SessionConfig,
    clear_session_cookie,
    require_person_access,
)
from settings import settings as app_settings

from .graph.neo4j_client import close_driver, get_driver, initialize_schema
from .graph.queries.trajectory import trajectory_query
from .graph.queries.skill_gap import skill_gap_query
from .ingestion.resume_pipeline import ingest_resume, reserve_resume_upload_order
from .ingestion.discovery_pipeline import (
    start_discovery,
    send_message,
    complete_discovery,
    get_session_status,
    get_session_person_id,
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
from .privacy.mediator import grant_consent, list_consent, revoke_consent


async def _startup():
    get_driver()
    await initialize_schema()
    await init_job_tables()
    start_scheduler()


async def _shutdown():
    await close_driver()
    stop_scheduler()


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    await _startup()
    try:
        yield
    finally:
        await _shutdown()


app = FastAPI(title="Career DNA Service", version="1.0.0", lifespan=_lifespan)
auth_session_config = SessionConfig.from_settings(app_settings)
_cors_origins = [
    origin.strip()
    for origin in os.getenv(
        "CORS_ALLOWED_ORIGINS",
        "http://localhost:3000,http://127.0.0.1:3000",
    ).split(",")
    if origin.strip()
]
app.add_middleware(
    SessionAuthMiddleware,
    config=auth_session_config,
    public_paths={"/health", "/openapi.json"},
    public_prefixes={"/docs", "/redoc"},
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(jobs_router)

# Lazy import to avoid import-time Redis connection failure
_cache = None
_embedding_gateway = EmbeddingGateway()


def _get_cache():
    global _cache
    if _cache is None:
        from brain_api.cache import redis_cache  # noqa: F401 — used via its functions directly
        import brain_api.cache as c
        _cache = c
    return _cache


# ── Runtime helpers ─────────────────────────────────────────────────────────

def _asyncpg_dsn() -> str:
    dsn = os.environ.get("POSTGRES_DSN")
    if dsn:
        return dsn.replace("postgresql+asyncpg://", "postgresql://", 1)
    return (
        f"postgresql://{os.environ['POSTGRES_USER']}:{os.environ['POSTGRES_PASSWORD']}"
        f"@{os.environ.get('POSTGRES_HOST', 'postgres')}:{os.environ.get('POSTGRES_PORT', '5432')}"
        f"/{os.environ['POSTGRES_DB']}"
    )


_CREATE_ERASURE_TOMBSTONES_SQL = """
    CREATE TABLE IF NOT EXISTS privacy_erasure_tombstones (
        subject_id_hash TEXT PRIMARY KEY,
        erased_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
"""

_ACQUIRE_PERSON_ERASURE_LOCKS_SQL = """
    WITH primary_lock AS MATERIALIZED (
      SELECT pg_advisory_xact_lock($1)
    ), semantic_lock AS MATERIALIZED (
      SELECT pg_advisory_xact_lock(
        hashtextextended('privacy-erasure-semantic:' || $2, 0)
      )
      FROM primary_lock
    )
    SELECT 1 FROM semantic_lock
"""


def _person_erasure_hash(person_id: str) -> str:
    return hashlib.sha256(person_id.encode()).hexdigest()


def _person_erasure_lock_id(person_id: str) -> int:
    digest = hashlib.sha256(f"privacy-erasure:{person_id}".encode()).digest()[:8]
    return int.from_bytes(digest, byteorder="big", signed=True)


def _graph_unavailable(exc: Exception) -> HTTPException:
    return HTTPException(
        status_code=503,
        detail="Career graph is unavailable right now. Start Neo4j and try again.",
    )


async def _require_readable_person(person_id: str) -> None:
    """Use Neo4j as the authority before returning any cached profile data."""
    from .graph.neo4j_client import run_query

    try:
        rows = await run_query(
            """
            MATCH (p:Person {id: $person_id})
            WHERE p.deleted_at IS NULL
            RETURN 1 AS is_readable
            """,
            {"person_id": person_id},
        )
    except Exception as exc:
        raise _graph_unavailable(exc) from exc

    if not rows:
        raise HTTPException(status_code=404, detail="Person not found")


def _postgres_identifier(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


async def _purge_postgres_person_data(person_id: str) -> list[str]:
    """Delete a person's rows from every user table scoped by person_id."""
    import asyncpg

    connection = await asyncpg.connect(_asyncpg_dsn())
    try:
        await connection.execute(_CREATE_ERASURE_TOMBSTONES_SQL)
        async with connection.transaction():
            await connection.execute(
                _ACQUIRE_PERSON_ERASURE_LOCKS_SQL,
                _person_erasure_lock_id(person_id),
                person_id,
            )
            await connection.execute(
                """
                INSERT INTO privacy_erasure_tombstones (subject_id_hash)
                VALUES ($1)
                ON CONFLICT (subject_id_hash) DO UPDATE
                SET erased_at = now()
                """,
                _person_erasure_hash(person_id),
            )

        # Keep the durable write barrier even if a later table purge fails.
        async with connection.transaction():
            await connection.execute(
                _ACQUIRE_PERSON_ERASURE_LOCKS_SQL,
                _person_erasure_lock_id(person_id),
                person_id,
            )
            rows = await connection.fetch(
                """
                SELECT DISTINCT c.table_schema, c.table_name
                FROM information_schema.columns AS c
                JOIN information_schema.tables AS t
                  ON t.table_schema = c.table_schema
                 AND t.table_name = c.table_name
                WHERE c.column_name = 'person_id'
                  AND t.table_type = 'BASE TABLE'
                  AND c.table_schema NOT IN ('pg_catalog', 'information_schema')
                  AND c.table_schema NOT LIKE '_timescaledb_%'
                ORDER BY c.table_schema, c.table_name
                """
            )
            purged_tables = []
            for row in rows:
                schema = str(row["table_schema"])
                table = str(row["table_name"])
                qualified_table = (
                    f"{_postgres_identifier(schema)}.{_postgres_identifier(table)}"
                )
                await connection.execute(
                    f"DELETE FROM {qualified_table} WHERE person_id = $1",
                    person_id,
                )
                purged_tables.append(f"{schema}.{table}")
        return purged_tables
    finally:
        await connection.close()


# ── Health ──────────────────────────────────────────────────────────────────

@app.get("/health")
async def health():
    return {
        "status": "ok",
        "service": "career_dna",
        "authentication_required": app_settings.auth_required,
        "authentication_configured": auth_session_config.configured,
        "llm_provider": app_settings.ai_provider,
        "llm_provider_configured": gateway.is_configured(),
        "embedding_provider": app_settings.embedding_provider,
        "embedding_provider_configured": _embedding_gateway.is_configured(),
        "models": {
            "extraction": app_settings.ai_model_extraction,
            "discovery": app_settings.ai_model_discovery,
            "behavioral": app_settings.ai_model_behavioral,
            "job_generation": app_settings.ai_model_job_generation,
            "embedding": app_settings.embedding_model,
        },
    }


# ── Behavioral Consent ─────────────────────────────────────────────────────

ConsentPurpose = Literal[
    "behavioral_profile",
    "retention_predict",
    "mentor_session",
]


class ConsentRequest(BaseModel):
    person_id: str = Field(min_length=1, max_length=200)
    purpose: ConsentPurpose
    scope: list[str] = Field(min_length=1, max_length=50)
    expires_days: int = Field(default=365, ge=1, le=3650)


def _normalized_consent_scope(scope: list[str]) -> list[str]:
    normalized = list(dict.fromkeys(item.strip() for item in scope if item.strip()))
    if not normalized or any(len(item) > 100 for item in normalized):
        raise HTTPException(
            status_code=422,
            detail="Consent scope must contain non-empty labels of at most 100 characters.",
        )
    return normalized


def _normalized_person_id(person_id: str) -> str:
    normalized = person_id.strip()
    if not normalized:
        raise HTTPException(status_code=422, detail="person_id is required")
    return normalized


def _authorized_person(http_request: Request | None, person_id: str) -> str:
    return require_person_access(
        http_request,
        _normalized_person_id(person_id),
        auth_session_config,
    )


def _authorize_discovery_session(
    http_request: Request | None,
    session_id: str,
) -> None:
    person_id = get_session_person_id(session_id)
    if person_id is not None:
        _authorized_person(http_request, person_id)


@app.post("/career-dna/consent")
async def grant_behavioral_consent(
    req: ConsentRequest,
    http_request: Request = None,
) -> dict[str, Any]:
    try:
        return await grant_consent(
            _authorized_person(http_request, req.person_id),
            req.purpose,
            _normalized_consent_scope(req.scope),
            req.expires_days,
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail="Consent storage is unavailable right now. Try again shortly.",
        ) from exc


@app.get("/career-dna/consent/{person_id}")
async def get_behavioral_consent(
    person_id: str,
    http_request: Request = None,
) -> dict[str, Any]:
    person_id = _authorized_person(http_request, person_id)
    try:
        return {"person_id": person_id, "consents": await list_consent(person_id)}
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail="Consent storage is unavailable right now. Try again shortly.",
        ) from exc


@app.delete("/career-dna/consent/{person_id}/{purpose}")
async def revoke_behavioral_consent(
    person_id: str,
    purpose: ConsentPurpose,
    http_request: Request = None,
) -> dict[str, Any]:
    person_id = _authorized_person(http_request, person_id)
    try:
        return await revoke_consent(person_id, purpose)
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail="Consent storage is unavailable right now. Try again shortly.",
        ) from exc


# ── Person Profile ──────────────────────────────────────────────────────────

@app.get("/career-dna/{person_id}")
async def get_career_dna_profile(
    person_id: str,
    http_request: Request = None,
) -> dict[str, Any]:
    from .graph.neo4j_client import run_query
    from . import cache

    person_id = _authorized_person(http_request, person_id)
    await _require_readable_person(person_id)

    # Cached profile payloads are safe only while the graph identity is active.
    cached = await cache.get_career_dna(person_id)
    if cached:
        await _require_readable_person(person_id)
        return cached

    try:
        rows = await run_query(
            """
            MATCH (p:Person {id: $person_id})
            WHERE p.deleted_at IS NULL
            OPTIONAL MATCH (p)-[hr:HELD_ROLE]->(r:Role)
            OPTIONAL MATCH (r)-[:AT_EMPLOYER]->(e:Employer)
            OPTIONAL MATCH (p)-[hs:HAS_SKILL]->(s:Skill)
            WITH p,
                 collect(DISTINCT CASE
                   WHEN r IS NOT NULL AND (
                     p.current_resume_fingerprint IS NULL OR
                     hr.resume_fingerprint = p.current_resume_fingerprint OR (
                       hr.resume_fingerprint IS NULL AND
                       hr.superseded_by_resume_fingerprint IS NULL AND
                       coalesce(hr.source, r.source) IS NOT NULL AND
                       NOT (toLower(toString(coalesce(hr.source, r.source))) IN [
                         'resume', 'resume_pipeline', 'resume_upload', 'cv',
                         'cv_import', 'legacy', 'legacy_import'
                       ])
                     )
                   ) THEN {
                     sequence:    hr.sequence,
                     title:       r.title_canonical,
                     employer:    e.name_canonical,
                     seniority:   r.seniority_band,
                     function:    r.function_canonical,
                     is_current:  r.is_current,
                     start_date:  toString(r.start_date)
                   } END) AS roles,
                 collect(DISTINCT CASE
                   WHEN s IS NOT NULL AND (
                     p.current_resume_fingerprint IS NULL OR
                     hs.resume_fingerprint = p.current_resume_fingerprint OR (
                       hs.resume_fingerprint IS NULL AND
                       hs.superseded_by_resume_fingerprint IS NULL AND
                       hs.source IS NOT NULL AND
                       NOT (toLower(toString(hs.source)) IN [
                         'resume', 'resume_pipeline', 'resume_upload', 'cv',
                         'cv_import', 'legacy', 'legacy_import'
                       ])
                     )
                   ) THEN {
                     skill_id:    s.canonical_id,
                     name:        s.name,
                     proficiency: hs.proficiency,
                     is_primary:  hs.is_primary,
                     years:       hs.years_of_use
                   } END) AS skills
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
    await _require_readable_person(person_id)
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
async def get_skill_gap(
    candidate_id: str,
    target_role: str,
    http_request: Request = None,
) -> dict[str, Any]:
    from . import cache

    candidate_id = _authorized_person(http_request, candidate_id)
    await _require_readable_person(candidate_id)
    cached = await cache.get_skill_gap(candidate_id, target_role)
    if cached:
        await _require_readable_person(candidate_id)
        return {"candidate_id": candidate_id, "target_role": target_role, "gaps": cached}

    try:
        gaps = await skill_gap_query(candidate_id=candidate_id, target_role=target_role)
    except Exception as exc:
        raise _graph_unavailable(exc) from exc
    await _require_readable_person(candidate_id)
    await cache.set_skill_gap(candidate_id, target_role, gaps)
    return {"candidate_id": candidate_id, "target_role": target_role, "gaps": gaps}


# ── Resume Ingestion ─────────────────────────────────────────────────────────

class ResumeIngestRequest(BaseModel):
    person_id: str
    resume_text: str


class ResumeUploadReservationRequest(BaseModel):
    person_id: str


@app.post("/career-dna/ingest/resume/reserve")
async def reserve_resume_upload(
    req: ResumeUploadReservationRequest,
    http_request: Request = None,
) -> dict[str, Any]:
    from memory.semantic import PersonErasedError

    person_id = _authorized_person(http_request, req.person_id)
    try:
        upload_order = await reserve_resume_upload_order(person_id)
    except PersonErasedError as exc:
        raise HTTPException(
            status_code=410,
            detail="Resume ingestion is disabled because this identity was erased.",
        ) from exc
    return {"person_id": person_id, "upload_order": upload_order}


@app.post("/career-dna/ingest/resume")
async def ingest_resume_endpoint(
    req: ResumeIngestRequest,
    http_request: Request = None,
) -> dict[str, Any]:
    from . import cache
    from memory.semantic import PersonErasedError

    person_id = _authorized_person(http_request, req.person_id)
    try:
        upload_order = await reserve_resume_upload_order(person_id)
    except PersonErasedError as exc:
        raise HTTPException(
            status_code=410,
            detail="Resume ingestion is disabled because this identity was erased.",
        ) from exc
    result = await ingest_resume(
        person_id=person_id,
        resume_text=req.resume_text,
        upload_order=upload_order,
    )
    if result.get("status") == "error":
        raise HTTPException(
            status_code=410 if result.get("reason") == "person_erased" else 422,
            detail=result,
        )

    if result.get("status") == "superseded":
        return result

    # Bust person's cache after ingest
    await cache.invalidate_person(person_id)

    embedding_usage = await _generate_embeddings(
        person_id,
        expected_resume_fingerprint=result.get("resume_fingerprint"),
        expected_upload_order=result.get("upload_order"),
    )
    return _include_embedding_usage(result, embedding_usage)


@app.post("/career-dna/ingest/resume/upload")
async def upload_resume_file(
    person_id: str = Form(...),
    file: UploadFile = File(...),
    upload_order: int | None = Form(None, ge=0),
    http_request: Request = None,
) -> dict[str, Any]:
    """
    Pipeline 1 (extension) — accept PDF, DOCX, or TXT resume file.
    Extracts text, then passes to the same ingest_resume pipeline as text paste.
    """
    from . import cache
    from memory.semantic import PersonErasedError

    person_id = _authorized_person(http_request, person_id)
    if upload_order is None:
        try:
            upload_order = await reserve_resume_upload_order(person_id)
        except PersonErasedError as exc:
            raise HTTPException(
                status_code=410,
                detail="Resume ingestion is disabled because this identity was erased.",
            ) from exc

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
    result = await ingest_resume(
        person_id=person_id,
        resume_text=resume_text,
        upload_order=upload_order,
    )
    if result.get("status") == "error":
        raise HTTPException(
            status_code=410 if result.get("reason") == "person_erased" else 422,
            detail=result,
        )

    if result.get("status") == "superseded":
        return {
            **result,
            "filename": file.filename,
            "format": fmt,
            "extracted_chars": len(resume_text),
        }

    await cache.invalidate_person(person_id)
    embedding_usage = await _generate_embeddings(
        person_id,
        expected_resume_fingerprint=result.get("resume_fingerprint"),
        expected_upload_order=result.get("upload_order"),
    )

    return {
        **_include_embedding_usage(result, embedding_usage),
        "filename": file.filename,
        "format": fmt,
        "extracted_chars": len(resume_text),
    }


async def _generate_embeddings(
    person_id: str,
    *,
    expected_resume_fingerprint: str | None = None,
    expected_upload_order: int | None = None,
) -> dict[str, Any]:
    """Generate profile embeddings and return complete, serializable usage."""
    try:
        from .embeddings import embed_profile_batch
        from .graph.queries.profile import get_career_narrative, get_full_profile

        summary = await get_career_narrative(person_id)
        profile = await get_full_profile(person_id)
        return await embed_profile_batch(
            person_id=person_id,
            summary_text=summary,
            roles=profile.get("roles", []),
            skills=profile.get("skills", []),
            expected_resume_fingerprint=expected_resume_fingerprint,
            expected_upload_order=expected_upload_order,
        )
    except Exception as exc:
        return {
            "status": "failed",
            "provider": app_settings.embedding_provider,
            "model": app_settings.embedding_model,
            "input_tokens": 0,
            "cost_usd": 0.0,
            "usage_source": "not_attempted",
            "call_count": 0,
            "item_count": 0,
            "success_count": 0,
            "failure_count": 0,
            "items": [],
            "failure": {
                "stage": "profile_load",
                "code": "profile_unavailable",
                "error_type": type(exc).__name__,
            },
        }


def _include_embedding_usage(
    result: dict[str, Any],
    embedding_usage: dict[str, Any],
) -> dict[str, Any]:
    """Add embedding spend without silently under-reporting unknown usage."""
    enriched = dict(result)
    ai_usage = dict(result.get("ai_usage") or {})
    generation_total = dict(ai_usage.get("total") or {})
    embedding_input = embedding_usage.get("input_tokens")
    embedding_cost = embedding_usage.get("cost_usd")
    usage_known = (
        type(embedding_input) is int
        and embedding_input >= 0
        and isinstance(embedding_cost, (int, float))
        and not isinstance(embedding_cost, bool)
        and math.isfinite(float(embedding_cost))
        and float(embedding_cost) >= 0.0
    )

    if usage_known:
        input_tokens = int(generation_total.get("input_tokens") or 0) + embedding_input
        output_tokens = int(generation_total.get("output_tokens") or 0)
        total_tokens = int(generation_total.get("total_tokens") or 0) + embedding_input
        estimated_cost = round(
            float(generation_total.get("estimated_cost_usd") or 0.0)
            + float(embedding_cost),
            10,
        )
    else:
        input_tokens = None
        output_tokens = int(generation_total.get("output_tokens") or 0)
        total_tokens = None
        estimated_cost = None

    ai_usage["generation_total"] = generation_total
    ai_usage["embedding"] = embedding_usage
    ai_usage["total"] = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
        "estimated_cost_usd": estimated_cost,
        "cost_complete": usage_known,
    }
    enriched["ai_usage"] = ai_usage
    enriched["embedding_usage"] = embedding_usage
    enriched["tokens_used"] = total_tokens
    enriched["estimated_cost_usd"] = estimated_cost
    return enriched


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
async def write_event(
    req: EventRequest,
    http_request: Request = None,
) -> dict[str, Any]:
    import asyncpg
    import json

    person_id = _authorized_person(http_request, req.person_id)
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
            person_id,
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
async def ingest_outcome(
    req: OutcomeRequest,
    http_request: Request = None,
) -> dict[str, Any]:
    person_id = _authorized_person(http_request, req.person_id)
    try:
        return await record_outcome(
            person_id=person_id,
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
async def get_applications(
    person_id: str,
    http_request: Request = None,
) -> dict[str, Any]:
    """Full application tracker with status counters and timeline."""
    person_id = _authorized_person(http_request, person_id)
    try:
        return await get_application_tracker(person_id)
    except Exception as exc:
        raise _graph_unavailable(exc) from exc


@app.get("/career-dna/rejections/{person_id}")
async def get_rejections(
    person_id: str,
    http_request: Request = None,
) -> dict[str, Any]:
    """All rejection records for rejection_analysis agent."""
    person_id = _authorized_person(http_request, person_id)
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
async def ingest_github_endpoint(
    req: GitHubIngestRequest,
    http_request: Request = None,
) -> dict[str, Any]:
    person_id = _authorized_person(http_request, req.person_id)
    try:
        return await ingest_github(person_id, req.username, req.token)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"GitHub or graph error: {str(exc)}")


@app.post("/career-dna/proof/manual")
async def ingest_manual_endpoint(
    req: ManualProofRequest,
    http_request: Request = None,
) -> dict[str, Any]:
    person_id = _authorized_person(http_request, req.person_id)
    try:
        return await ingest_manual_proof(
            person_id=person_id,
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
async def get_proof_endpoint(
    person_id: str,
    http_request: Request = None,
) -> dict[str, Any]:
    person_id = _authorized_person(http_request, person_id)
    try:
        return await get_proof_of_work(person_id)
    except Exception as exc:
        raise _graph_unavailable(exc) from exc


@app.get("/career-dna/platforms/{person_id}")
async def get_platforms_endpoint(
    person_id: str,
    http_request: Request = None,
) -> dict[str, Any]:
    person_id = _authorized_person(http_request, person_id)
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
async def discovery_start(
    req: DiscoveryStartRequest,
    http_request: Request = None,
) -> dict[str, Any]:
    person_id = _authorized_person(http_request, req.person_id)
    try:
        return await start_discovery(person_id, req.career_dna_summary)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/career-dna/discovery/{session_id}/message")
async def discovery_message(
    session_id: str,
    req: DiscoveryMessageRequest,
    http_request: Request = None,
) -> dict[str, Any]:
    _authorize_discovery_session(http_request, session_id)
    try:
        return await send_message(session_id, req.message)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/career-dna/discovery/{session_id}/complete")
async def discovery_complete(
    session_id: str,
    http_request: Request = None,
) -> dict[str, Any]:
    _authorize_discovery_session(http_request, session_id)
    try:
        return await complete_discovery(session_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/career-dna/discovery/{session_id}/status")
async def discovery_status(
    session_id: str,
    http_request: Request = None,
) -> dict[str, Any]:
    _authorize_discovery_session(http_request, session_id)
    try:
        return await get_session_status(session_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


# ── Career DNA Full Profile ──────────────────────────────────────────────────

@app.get("/career-dna/profile/{person_id}")
async def get_full_profile_endpoint(
    person_id: str,
    http_request: Request = None,
) -> dict[str, Any]:
    """Full Career DNA profile — all nodes: roles, skills, goals, motivators, proof, etc."""
    from .graph.queries.profile import PersonNotFoundError, get_full_profile
    person_id = _authorized_person(http_request, person_id)
    try:
        return await get_full_profile(person_id)
    except PersonNotFoundError as exc:
        raise HTTPException(404, "Person not found") from exc
    except Exception as exc:
        raise HTTPException(500, str(exc))


@app.get("/career-dna/narrative/{person_id}")
async def get_narrative(
    person_id: str,
    http_request: Request = None,
) -> dict[str, Any]:
    """AI-ready Career DNA narrative string — for use as LLM context."""
    from .graph.queries.profile import PersonNotFoundError, get_career_narrative
    person_id = _authorized_person(http_request, person_id)
    try:
        narrative = await get_career_narrative(person_id)
        return {"person_id": person_id, "narrative": narrative}
    except PersonNotFoundError as exc:
        raise HTTPException(404, "Person not found") from exc
    except Exception as exc:
        raise HTTPException(500, str(exc))


# ── Application Tracker (enhanced) ───────────────────────────────────────────

@app.get("/career-dna/tracker/{person_id}")
async def get_tracker(
    person_id: str,
    http_request: Request = None,
) -> dict[str, Any]:
    """
    Enhanced application tracker with:
    - Status counters (applied/screening/interview/offer/rejected/hired)
    - Per-application event timeline
    - Funnel stats
    """
    from .graph.queries.application_tracker import get_tracker_summary, get_pipeline_stats
    person_id = _authorized_person(http_request, person_id)
    try:
        summary = await get_tracker_summary(person_id)
        stats = await get_pipeline_stats(person_id)
        return {**summary, "pipeline_stats": stats}
    except Exception as exc:
        raise HTTPException(500, str(exc))


@app.get("/career-dna/tracker/{person_id}/application/{application_id}")
async def get_application_detail_endpoint(
    person_id: str,
    application_id: str,
    http_request: Request = None,
) -> dict[str, Any]:
    """Full detail for a single application including events, rejection records, salary offers."""
    from .graph.queries.application_tracker import get_application_detail
    _authorized_person(http_request, person_id)
    detail = await get_application_detail(person_id, application_id)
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
async def find_referral_candidates(
    req: ReferralJobRequest,
    http_request: Request = None,
) -> dict[str, Any]:
    """
    Referral matching — user posts a role, Brain returns best-fit anonymised candidates
    from the Career DNA graph, ranked by skill match.
    """
    from .graph.queries.referrals import find_candidates_for_role
    _authorized_person(http_request, req.referrer_person_id)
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
async def record_referral_endpoint(
    req: RecordReferralRequest,
    http_request: Request = None,
) -> dict[str, Any]:
    """Record that a user referred a candidate to a role."""
    from .graph.queries.referrals import record_referral
    referrer_person_id = _authorized_person(
        http_request,
        req.referrer_person_id,
    )
    try:
        return await record_referral(
            referrer_person_id=referrer_person_id,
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


# ── GDPR erasure ─────────────────────────────────────────────────────────────

_TOMBSTONE_PERSON_QUERY = """
    MERGE (p:Person {id: $person_id})
    WITH p, coalesce(p.deleted_at, datetime()) AS deleted_at
    SET p = {
      id: $person_id,
      deleted_at: deleted_at,
      deletion_status: 'tombstoned'
    }
    RETURN p.id AS person_id
"""

_PERSON_GRAPH_CLEANUP_QUERIES = (
    """
    MATCH (p:Person {id: $person_id})
    MATCH (p)-[]->(parent)-[]->(child)
    WHERE (
      (parent:Role AND child:Achievement) OR
      (parent:Application AND (
        child:OutcomeEvent OR child:RejectionRecord OR child:SalaryRecord
      ))
    )
      AND (
        parent.person_id = $person_id OR
        NOT EXISTS {
          MATCH (other:Person)-[*1..2]->(child)
          WHERE other.id <> $person_id
        }
      )
    WITH collect(DISTINCT child) AS private_children
    FOREACH (child IN private_children | DETACH DELETE child)
    RETURN size(private_children) AS deleted_nodes
    """,
    """
    MATCH (p:Person {id: $person_id})-[]-(node)
    WHERE (
      node:ResumeSource OR node:Role OR node:Achievement OR node:Degree OR
      node:Education OR node:AdditionalEvidence OR node:Goal OR
      node:Motivator OR node:WorkStyle OR node:Constraint OR
      node:HiddenStrength OR node:DefiningStory OR node:PlatformConnection OR
      node:ProofOfWork OR node:Application OR node:OutcomeEvent OR
      node:RejectionRecord OR node:SalaryRecord OR node:ProfessionalProfile
    )
      AND (
        node.person_id = $person_id OR
        NOT EXISTS {
          MATCH (other:Person)-[*1..2]->(node)
          WHERE other.id <> $person_id
        }
      )
    WITH collect(DISTINCT node) AS private_nodes
    FOREACH (node IN private_nodes | DETACH DELETE node)
    RETURN size(private_nodes) AS deleted_nodes
    """,
    """
    MATCH (node)
    WHERE node.person_id = $person_id
      AND NOT node:Person
    WITH collect(DISTINCT node) AS scoped_nodes
    FOREACH (node IN scoped_nodes | DETACH DELETE node)
    RETURN size(scoped_nodes) AS deleted_nodes
    """,
    """
    MATCH (p:Person {id: $person_id})
    OPTIONAL MATCH (p)-[rel]-()
    WITH collect(rel) AS person_relationships
    FOREACH (rel IN person_relationships | DELETE rel)
    RETURN size(person_relationships) AS deleted_relationships
    """,
)

_DELETE_PERSON_TOMBSTONE_QUERY = """
    MATCH (p:Person {id: $person_id})
    WHERE p.deleted_at IS NOT NULL
    DETACH DELETE p
    RETURN $person_id AS person_id
"""

@app.delete("/career-dna/{person_id}")
async def tombstone_person(
    person_id: str,
    http_request: Request = None,
    response: Response = None,
) -> dict[str, Any]:
    """Establish a durable write barrier, then erase graph and relational data."""
    from .graph.neo4j_client import run_write, run_write_batch
    from . import cache

    person_id = _authorized_person(http_request, person_id)
    persistence = {
        "neo4j_tombstone": "pending",
        "neo4j_person_data": "pending",
        "postgres_person_data": "pending",
        "profile_cache": "pending",
        "neo4j_identity": "pending",
    }
    errors = []
    purged_tables: list[str] = []

    # The Postgres marker is the cross-store authority. Establish it before graph
    # cleanup so an ingestion that starts later cannot recreate the Neo4j identity.
    try:
        purged_tables = await _purge_postgres_person_data(person_id)
        persistence["postgres_person_data"] = "complete"
    except Exception as exc:
        persistence["postgres_person_data"] = "failed"
        errors.append({
            "component": "postgres_person_data",
            "error_type": type(exc).__name__,
        })

    try:
        await run_write(_TOMBSTONE_PERSON_QUERY, {"person_id": person_id})
        persistence["neo4j_tombstone"] = "complete"
    except Exception as exc:
        persistence["neo4j_tombstone"] = "failed"
        persistence["neo4j_person_data"] = "skipped"
        errors.append({"component": "neo4j_tombstone", "error_type": type(exc).__name__})

    try:
        await cache.erase_person(person_id)
        persistence["profile_cache"] = "complete"
    except Exception as exc:
        persistence["profile_cache"] = "failed"
        errors.append({"component": "profile_cache", "error_type": type(exc).__name__})

    if persistence["neo4j_tombstone"] == "complete":
        try:
            await run_write_batch([
                (query, {"person_id": person_id})
                for query in _PERSON_GRAPH_CLEANUP_QUERIES
            ])
            persistence["neo4j_person_data"] = "complete"
        except Exception as exc:
            persistence["neo4j_person_data"] = "failed"
            errors.append({
                "component": "neo4j_person_data",
                "error_type": type(exc).__name__,
            })

    if not errors:
        try:
            await run_write(
                _DELETE_PERSON_TOMBSTONE_QUERY,
                {"person_id": person_id},
            )
            persistence["neo4j_identity"] = "complete"
        except Exception as exc:
            persistence["neo4j_identity"] = "failed"
            errors.append({
                "component": "neo4j_identity",
                "error_type": type(exc).__name__,
            })

    if errors:
        if persistence["neo4j_identity"] == "pending":
            persistence["neo4j_identity"] = (
                "retained"
                if persistence["neo4j_tombstone"] == "complete"
                else "skipped"
            )
        completed = any(value == "complete" for value in persistence.values())
        raise HTTPException(
            status_code=503,
            detail={
                "status": "partial" if completed else "failed",
                "person_id": person_id,
                "message": "Deletion did not complete in every persistence layer.",
                "persistence": persistence,
                "errors": errors,
                "retryable": True,
            },
        )

    if response is not None:
        clear_session_cookie(response, auth_session_config)
    return {
        "status": "deleted",
        "person_id": person_id,
        "persistence": persistence,
        "postgres_tables_purged": purged_tables,
    }
