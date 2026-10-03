from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import time
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any, Literal, Optional
from urllib.parse import quote, urlencode

from fastapi import (
    BackgroundTasks,
    FastAPI,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationInfo, field_validator
from ai_gateway import EmbeddingGateway, gateway
from authn import (
    AuthenticatedUser,
    SessionAuthMiddleware,
    SessionConfig,
    clear_session_cookie,
)
from settings import settings as app_settings

from .graph.neo4j_client import close_driver, get_driver, initialize_schema, reset_driver
from .graph.queries.trajectory import trajectory_query
from .graph.queries.skill_gap import skill_gap_query
from .ingestion.resume_pipeline import (
    AI_PROVIDER_ERROR_REASONS,
    ingest_resume,
    rebuild_profile_from_snapshot,
    reserve_resume_upload_order,
)
from .ingestion.discovery_pipeline import (
    DiscoveryAnswerStoredError,
    DiscoverySessionStoreUnavailable,
    start_discovery,
    send_message,
    complete_discovery,
    get_current_discovery_session,
    get_session_status,
    redo_last_question,
)
from .ingestion.phase1_pipeline import ingest_phase1
from .ingestion.file_parser import (
    ACCEPTED_FORMATS_LABEL,
    MAX_BYTES,
    NeedsTranscription,
    detect_format,
    extract_text_from_bytes,
    normalize_resume_text,
)
from .ingestion.resume_jobs import ReservationNotCurrent

# Reading the file has to fit inside the request, which CloudFront caps
# at 60s; 40s leaves room for the durable hand-off that follows.
_RESUME_TEXT_EXTRACTION_SECONDS = 40
# A scan or a photo is read by a model before the upload is accepted, inside
# the same request: it gets whatever of the minute the file read left, less
# room for the hand-off. Below the floor there is no time to read a page.
_RESUME_UPLOAD_REQUEST_SECONDS = 55.0
_RESUME_TRANSCRIPTION_MIN_SECONDS = 10.0
_RESUME_TOO_SHORT_MESSAGE = (
    "Extracted text is too short to be a valid resume. Check the "
    "file, or export the original document as a PDF from Word or "
    "Google Docs and upload that."
)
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
from .privacy.auth import (
    auth_readiness,
    authorize_person,
    canonical_person_id,
    browser_session_configured,
    ensure_person_not_erased,
    google_session_configured,
    password_session_configured,
    require_authenticated,
    require_internal,
    require_privileged,
    require_recruiter,
)
from memory import episodic as episodic_memory
from memory import semantic as semantic_memory


logger = logging.getLogger(__name__)


_legacy_erasure_reconciliation_complete = False
_legacy_erasure_reconciliation_lock = asyncio.Lock()
_LEGACY_ERASURE_RECONCILIATION_TIMEOUT_SECONDS = 10


async def _ensure_legacy_erasure_reconciliation() -> None:
    """Make the Postgres tombstone the complete cross-store write barrier.

    Older deployments could leave an erasure marker only on the Neo4j Person.
    Reconcile those identities once per service process before accepting authored
    input. Current deletion establishes the Postgres marker first, so after this
    pass transient graph outages must not prevent the exact input ledger write.
    """
    global _legacy_erasure_reconciliation_complete
    if _legacy_erasure_reconciliation_complete:
        return

    async with _legacy_erasure_reconciliation_lock:
        if _legacy_erasure_reconciliation_complete:
            return

        from .graph.neo4j_client import run_query
        rows = await run_query(
            """
            MATCH (person:Person)
            WHERE person.deleted_at IS NOT NULL
            RETURN person.id AS person_id
            """,
            {},
        )
        erased_person_ids = []
        for row in rows:
            try:
                person_id = str(row["person_id"] or "").strip()
            except (KeyError, TypeError):
                continue
            if person_id:
                erased_person_ids.append(person_id)

        for person_id in erased_person_ids:
            # The barrier must precede cleanup so concurrent writers stop, but
            # reconciliation must also remove rows that survived the legacy
            # graph-only erasure or arrived before this process saw it.
            await _purge_postgres_person_data(person_id)

        _legacy_erasure_reconciliation_complete = True
        logging.getLogger(__name__).info(
            "Legacy erasure reconciliation complete count=%d",
            len(erased_person_ids),
        )


async def _startup():
    get_driver()
    graph_initialized = False
    try:
        await initialize_schema()
        graph_initialized = True
    except Exception as exc:  # noqa: BLE001 - the graph is optional at boot
        # A missing or unreachable graph must not take the whole service down.
        # Independent Postgres-backed routes (for example jobs and consent)
        # keep working. Authored profile input remains fail-closed until the
        # graph reconnects once and legacy erasure markers are reconciled;
        # /ready reports neo4j=false so the degradation is visible.
        logging.getLogger(__name__).warning(
            "Neo4j schema initialisation failed; starting without the graph: %s",
            exc,
        )
    await init_job_tables()
    if graph_initialized:
        try:
            await asyncio.wait_for(
                _ensure_legacy_erasure_reconciliation(),
                timeout=_LEGACY_ERASURE_RECONCILIATION_TIMEOUT_SECONDS,
            )
        except Exception as exc:  # noqa: BLE001 - readiness remains degraded
            logging.getLogger(__name__).warning(
                "Legacy erasure reconciliation is not ready: %s",
                type(exc).__name__,
            )
    start_scheduler()


async def _shutdown():
    # Stop producers and drain detached resume recovery workers before closing
    # the Neo4j driver they use. An interrupted worker deliberately leaves its
    # durable payload pending so the next process can reclaim it.
    stop_scheduler()
    from .ingestion import resume_jobs

    await resume_jobs.drain_recovery_tasks(timeout_seconds=5)
    await close_driver()


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    await _startup()
    try:
        yield
    finally:
        await _shutdown()


# Uvicorn configures its own loggers but leaves the root logger at WARNING, so
# every application-level logger.info() was discarded before reaching
# CloudWatch. That silently disabled all spend accounting. basicConfig is a
# no-op once a handler exists, so the level is set explicitly as well.
_LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").strip().upper()
logging.basicConfig(
    level=_LOG_LEVEL,
    format="%(levelname)s %(name)s %(message)s",
)
logging.getLogger().setLevel(_LOG_LEVEL)

async def _session_identity_is_current(user: AuthenticatedUser) -> bool:
    """Reject a session issued before this identity was deleted.

    A session minted by a sign-in method that has since been switched off is
    treated the same way: it is no longer a session this deployment honours.
    """
    if user.provider == "password" and not password_session_configured():
        return False
    try:
        current_epoch = await semantic_memory.person_identity_epoch(user.person_id)
    except semantic_memory.PersonErasedError:
        return False
    return current_epoch == user.identity_epoch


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
    session_allowed=browser_session_configured,
    session_validator=_session_identity_is_current,
    public_paths={"/health", "/ready", "/openapi.json"},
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

_CREATE_IDENTITY_EPOCHS_SQL = """
    CREATE TABLE IF NOT EXISTS privacy_identity_epochs (
        subject_id_hash TEXT PRIMARY KEY,
        identity_epoch BIGINT NOT NULL DEFAULT 0 CHECK (identity_epoch >= 0),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
"""

_ADVANCE_IDENTITY_EPOCH_SQL = """
    INSERT INTO privacy_identity_epochs (
        subject_id_hash,
        identity_epoch,
        updated_at
    )
    VALUES ($1, 1, now())
    ON CONFLICT (subject_id_hash) DO UPDATE
    SET identity_epoch = privacy_identity_epochs.identity_epoch + 1,
        updated_at = now()
"""

_PRIVACY_REACTIVATION_PROTOCOL = "identity-epoch-v1"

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


async def _runtime_dependency_readiness() -> dict[str, bool]:
    async def postgres_ready() -> bool:
        connection = None
        try:
            import asyncpg

            connection = await asyncio.wait_for(
                asyncpg.connect(_asyncpg_dsn()),
                timeout=2,
            )
            return await asyncio.wait_for(
                connection.fetchval("SELECT 1"),
                timeout=2,
            ) == 1
        except Exception:
            return False
        finally:
            if connection is not None:
                await connection.close()

    async def redis_ready() -> bool:
        try:
            from .cache import _get_redis

            return bool(
                await asyncio.wait_for(
                    _get_redis().ping(),
                    timeout=2,
                )
            )
        except Exception:
            return False

    async def neo4j_ready() -> bool:
        # Two attempts: a cached driver built while the database was unreachable
        # never recovers on its own, so a first failure drops it and the retry
        # builds a fresh one. This makes the readiness probe self-healing after
        # an AuraDB pause rather than requiring a redeploy. The timeout also
        # allows for a cold instance, which takes longer than a warm one.
        for attempt in (1, 2):
            try:
                await asyncio.wait_for(
                    get_driver().verify_connectivity(),
                    timeout=5,
                )
            except Exception:
                if attempt == 1:
                    await reset_driver()
                    continue
                return False
            try:
                await asyncio.wait_for(
                    _ensure_legacy_erasure_reconciliation(),
                    timeout=_LEGACY_ERASURE_RECONCILIATION_TIMEOUT_SECONDS,
                )
            except Exception:
                # A healthy graph must not be discarded because Postgres or
                # reconciliation is unavailable. The overall probe still
                # fails closed until the cross-store barrier is complete.
                return False
            return True
        return False

    postgres, redis, neo4j = await asyncio.gather(
        postgres_ready(),
        redis_ready(),
        neo4j_ready(),
    )
    return {"postgres": postgres, "redis": redis, "neo4j": neo4j}


def _graph_unavailable(exc: Exception) -> HTTPException:
    return HTTPException(
        status_code=503,
        detail="Career graph is unavailable right now. Start Neo4j and try again.",
    )


async def _require_graph_person_active(
    person_id: str,
    *,
    require_identity: bool = False,
) -> None:
    """Reject graph tombstones while allowing writes that create new people."""
    from .graph.neo4j_client import run_query

    try:
        rows = await run_query(
            """
            MATCH (p:Person {id: $person_id})
            RETURN p.deleted_at IS NOT NULL AS is_tombstoned
            LIMIT 1
            """,
            {"person_id": person_id},
        )
    except Exception as exc:
        raise _graph_unavailable(exc) from exc

    if rows and bool(rows[0]["is_tombstoned"]):
        raise HTTPException(
            status_code=410,
            detail="This identity was erased and is no longer available",
        )
    if require_identity and not rows:
        raise HTTPException(status_code=404, detail="Person not found")


async def _require_active_person(
    person_id: str,
    *,
    require_identity: bool = False,
) -> None:
    person_id = _normalized_person_id(person_id)
    await ensure_person_not_erased(person_id)
    await _require_graph_person_active(
        person_id,
        require_identity=require_identity,
    )


async def _require_readable_person(person_id: str) -> None:
    """Validate both durable and graph erasure state for profile reads."""
    await _require_active_person(person_id, require_identity=True)


async def _active_identity_epoch(person_id: str) -> int:
    """Return the durable generation or translate privacy rejection to HTTP."""
    try:
        return await semantic_memory.person_identity_epoch(person_id)
    except semantic_memory.PersonErasedError as exc:
        raise HTTPException(
            status_code=410,
            detail="This identity was erased and is no longer available",
        ) from exc


async def _require_identity_epoch(person_id: str, expected_epoch: int) -> None:
    if await _active_identity_epoch(person_id) != expected_epoch:
        raise HTTPException(
            status_code=410,
            detail="This identity changed while data was being prepared.",
        )


@asynccontextmanager
async def _person_read_guard(
    person_id: str,
    *,
    require_identity: bool = False,
):
    """Validate erasure state both before and after a person-scoped read."""
    await _require_active_person(person_id, require_identity=require_identity)
    yield
    await _require_active_person(person_id, require_identity=require_identity)


async def _filter_active_person_rows(
    rows: list[dict[str, Any]],
    *,
    person_id_key: str = "person_id",
) -> list[dict[str, Any]]:
    """Remove erased people from privileged multi-person result sets."""
    visible = []
    for row in rows:
        person_id = str(row.get(person_id_key, "")).strip()
        if not person_id:
            continue
        try:
            await _require_active_person(person_id, require_identity=True)
        except HTTPException as exc:
            if exc.status_code in {404, 410}:
                continue
            raise
        visible.append(row)
    return visible


def _postgres_identifier(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


_RETAINED_POSTGRES_PERSON_TABLE_NAMES = frozenset({
    # Soft deletion keeps the provider identity so a deliberate future sign-in
    # maps to the same person rather than creating an unrelated account.
    "auth_accounts",
    # Commercial and immutable audit records have independent retention
    # obligations.  They are deactivated/anonymised by their owning service,
    # not swept as Career DNA profile data.
    "subscriptions",
    "subscription_payment_conflicts",
    "event_log",
})


def _retained_postgres_person_tables(schema: str) -> frozenset[tuple[str, str]]:
    """Fully qualified tables owned by the application's active schema."""
    return frozenset(
        (schema, table)
        for table in _RETAINED_POSTGRES_PERSON_TABLE_NAMES
    )


async def _purge_postgres_person_data(person_id: str) -> list[str]:
    """Delete person-scoped product data while retaining account ledgers."""
    import asyncpg

    connection = await asyncpg.connect(_asyncpg_dsn())
    try:
        await connection.execute(_CREATE_ERASURE_TOMBSTONES_SQL)
        await connection.execute(_CREATE_IDENTITY_EPOCHS_SQL)
        async with connection.transaction():
            await connection.execute(
                _ACQUIRE_PERSON_ERASURE_LOCKS_SQL,
                _person_erasure_lock_id(person_id),
                person_id,
            )
            # This watermark is retained after reactivation.  Advancing it
            # before the tombstone makes every operation admitted before this
            # deletion permanently distinguishable from the fresh identity.
            await connection.execute(
                _ADVANCE_IDENTITY_EPOCH_SQL,
                _person_erasure_hash(person_id),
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
            active_schema = await connection.fetchval("SELECT current_schema()")
            if not isinstance(active_schema, str) or not active_schema:
                raise RuntimeError("Postgres active schema could not be resolved")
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
                  AND c.table_schema NOT LIKE 'pg_toast%'
                  AND c.table_schema NOT LIKE 'pg_temp_%'
                  AND c.table_schema NOT LIKE '_timescaledb%'
                ORDER BY c.table_schema, c.table_name
                """
            )
            purged_tables = []
            for row in rows:
                schema = str(row["table_schema"])
                table = str(row["table_name"])
                if (schema, table) in _retained_postgres_person_tables(
                    active_schema
                ):
                    continue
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


async def _establish_postgres_erasure_barrier(person_id: str) -> None:
    """Commit the durable write barrier without purging storage metadata."""
    import asyncpg

    connection = await asyncpg.connect(_asyncpg_dsn())
    try:
        await connection.execute(_CREATE_ERASURE_TOMBSTONES_SQL)
        await connection.execute(_CREATE_IDENTITY_EPOCHS_SQL)
        async with connection.transaction():
            await connection.execute(
                _ACQUIRE_PERSON_ERASURE_LOCKS_SQL,
                _person_erasure_lock_id(person_id),
                person_id,
            )
            await connection.execute(
                _ADVANCE_IDENTITY_EPOCH_SQL,
                _person_erasure_hash(person_id),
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
    finally:
        await connection.close()


# ── Health ──────────────────────────────────────────────────────────────────

async def _lift_postgres_erasure_barrier(person_id: str) -> None:
    """Remove the Postgres erasure barrier so this identity can be used again.

    The barrier is what stops an in-flight write from resurrecting data during
    a deletion. It is not meant to be a life sentence: once the wipe has
    finished, a deliberate sign-in by the same person should be able to start
    over rather than find the account permanently unusable.
    """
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
            deletion_complete = await connection.fetchval(
                """
                SELECT
                  EXISTS (
                    SELECT 1
                    FROM privacy_erasure_tombstones
                    WHERE subject_id_hash = $1
                  )
                  AND EXISTS (
                    SELECT 1
                    FROM auth_accounts
                    WHERE person_id = $2
                      AND deactivated_at IS NOT NULL
                  )
                """,
                _person_erasure_hash(person_id),
                person_id,
            )
            if deletion_complete is not True:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "Account deletion is incomplete; the reactivation "
                        "barrier remains in place."
                    ),
                )
            await connection.execute(
                "SELECT set_config("
                "'starity.privacy_reactivation_protocol', $1, true)",
                _PRIVACY_REACTIVATION_PROTOCOL,
            )
            await connection.execute(
                "DELETE FROM privacy_erasure_tombstones "
                "WHERE subject_id_hash = $1",
                _person_erasure_hash(person_id),
            )
    finally:
        await connection.close()


@app.post("/career-dna/{person_id}/reactivate")
async def reactivate_person(
    person_id: str,
    request: Request = None,
    x_brain_internal_secret: str = Header(default=""),
    x_privacy_reactivation_protocol: str = Header(default=""),
) -> dict[str, Any]:
    """Lift a deletion so the same identity can start again, empty.

    Deletion wipes the graph outright - every private node is DETACH DELETEd -
    and leaves only a tombstone acting as a barrier. Without a way to lift it,
    signing in again returned a permanently dead account: authenticated, unable
    to ingest a resume, with no recovery path in the codebase at all.

    Nothing is restored. The Career DNA and the uploaded resume are gone for
    good; this only clears the barrier so a fresh profile can be built.
    """
    from . import cache
    from .ingestion.discovery_pipeline import erase_person_sessions

    person_id = canonical_person_id(person_id)
    if x_privacy_reactivation_protocol != _PRIVACY_REACTIVATION_PROTOCOL:
        raise HTTPException(
            status_code=409,
            detail="privacy reactivation protocol is not supported",
        )
    if request is None and x_brain_internal_secret:
        import hmac

        expected = os.environ.get("BRAIN_INTERNAL_SHARED_SECRET", "")
        if not expected or not hmac.compare_digest(
            x_brain_internal_secret,
            expected,
        ):
            raise HTTPException(status_code=401, detail="invalid internal credential")
    else:
        await require_internal(request)

    from .graph.neo4j_client import run_write, run_write_batch

    # Reactivation is a retry of the wipe, not merely removal of its markers.
    # A previously interrupted delete can have left private relational rows,
    # graph children or a discovery session behind.  Re-establish/advance the
    # durable barrier and repeat every cleanup before admitting writes.
    await _purge_postgres_person_data(person_id)
    await run_write(_TOMBSTONE_PERSON_QUERY, {"person_id": person_id})
    await run_write_batch([
        (query, {"person_id": person_id})
        for query in _PERSON_GRAPH_CLEANUP_QUERIES
    ])
    await erase_person_sessions(person_id)
    await run_write(
        _DELETE_PERSON_TOMBSTONE_QUERY,
        {"person_id": person_id},
    )
    # Redis stays blocked until every old Career DNA cache entry is gone.  If
    # this fails, the durable Postgres barrier is intentionally left in place
    # and the next sign-in retries the whole operation.
    await cache.reactivate_person(person_id)
    # This is the commit point.  Graph and cache state are empty before writes
    # are admitted again, so a partial reactivation cannot resurrect old data.
    await _lift_postgres_erasure_barrier(person_id)
    return {"status": "reactivated", "person_id": person_id}


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "service": "career_dna",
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


@app.get("/ready")
async def readiness():
    llm_ready = gateway.is_configured()
    embedding_ready = _embedding_gateway.is_configured()
    authentication = auth_readiness()
    production = authentication["environment"] in {"staging", "production"}
    internal_auth_ready = bool(os.environ.get("BRAIN_INTERNAL_SHARED_SECRET", ""))
    dependencies = await _runtime_dependency_readiness()
    ready = (
        llm_ready and embedding_ready and internal_auth_ready
    ) if production else True
    ready = bool(
        ready
        and authentication["ready"]
        and all(dependencies.values())
    )
    payload = {
        "status": "ready" if ready else "not_ready",
        "service": "career_dna",
        "llm_provider_configured": llm_ready,
        "embedding_provider_configured": embedding_ready,
        "internal_auth_configured": internal_auth_ready,
        "authentication": authentication,
        "dependencies": dependencies,
    }
    if not ready:
        return JSONResponse(content=payload, status_code=503)
    return payload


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


@asynccontextmanager
async def _person_write_guard(person_id: str):
    from memory.semantic import PersonErasedError

    try:
        async with semantic_memory.person_ingestion_guard(person_id):
            await _require_graph_person_active(person_id)
            yield
    except PersonErasedError as exc:
        raise HTTPException(
            status_code=410,
            detail="Writes are disabled because this identity was erased.",
        ) from exc


@asynccontextmanager
async def _person_write_guards(*person_ids: str):
    async with AsyncExitStack() as stack:
        for person_id in sorted(set(person_ids)):
            await stack.enter_async_context(_person_write_guard(person_id))
        yield


@app.post("/career-dna/consent")
async def grant_behavioral_consent(
    req: ConsentRequest,
    request: Request = None,
) -> dict[str, Any]:
    person_id = _normalized_person_id(req.person_id)
    scope = _normalized_consent_scope(req.scope)
    await authorize_person(request, person_id)
    if request is not None:
        await _require_graph_person_active(person_id)
    try:
        return await grant_consent(
            person_id,
            req.purpose,
            scope,
            req.expires_days,
        )
    except HTTPException:
        raise
    except semantic_memory.PersonErasedError as exc:
        raise HTTPException(
            status_code=410,
            detail="Consent cannot be granted because this identity was erased.",
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail="Consent storage is unavailable right now. Try again shortly.",
        ) from exc


@app.get("/career-dna/consent/{person_id}")
async def get_behavioral_consent(
    person_id: str,
    request: Request = None,
) -> dict[str, Any]:
    person_id = _normalized_person_id(person_id)
    await authorize_person(request, person_id)
    try:
        if request is None:
            consents = await list_consent(person_id)
        else:
            async with _person_read_guard(person_id):
                consents = await list_consent(person_id)
        return {"person_id": person_id, "consents": consents}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail="Consent storage is unavailable right now. Try again shortly.",
        ) from exc


@app.delete("/career-dna/consent/{person_id}/{purpose}")
async def revoke_behavioral_consent(
    person_id: str,
    purpose: ConsentPurpose,
    request: Request = None,
) -> dict[str, Any]:
    person_id = _normalized_person_id(person_id)
    await authorize_person(request, person_id)
    if request is not None:
        await _require_graph_person_active(person_id)
    try:
        return await revoke_consent(person_id, purpose)
    except semantic_memory.PersonErasedError as exc:
        raise HTTPException(
            status_code=410,
            detail="Consent cannot be changed because this identity was erased.",
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail="Consent storage is unavailable right now. Try again shortly.",
        ) from exc


# ── Person Profile ──────────────────────────────────────────────────────────

@app.get("/career-dna/{person_id}")
async def get_career_dna_profile(
    person_id: str,
    request: Request = None,
) -> dict[str, Any]:
    from .graph.neo4j_client import run_query
    from . import cache

    await authorize_person(request, person_id, allow_privileged=True)
    await _require_readable_person(person_id)
    identity_epoch = await _active_identity_epoch(person_id)

    # Cached profile payloads are safe only while the graph identity is active.
    cached = await cache.get_career_dna(person_id)
    if cached:
        await _require_readable_person(person_id)
        try:
            await _require_identity_epoch(person_id, identity_epoch)
        except HTTPException:
            await cache.invalidate_person(person_id, strict=True)
            raise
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
                     entry_kind:  coalesce(r.entry_kind, 'employment'),
                     entry_kind_inferred: r.entry_kind IS NULL,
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
                     skill_id:    coalesce(s.id, s.canonical_id),
                     taxonomy_id: coalesce(s.taxonomy_id, s.canonical_id),
                     name:        coalesce(s.name, s.display_name),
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

    from .work_history import positions as held_positions

    row = rows[0]
    roles = sorted(
        [r for r in row["roles"] if r.get("title")],
        key=lambda x: x.get("sequence", 99),
    )
    result = {
        "person_id": row["person_id"],
        "roles": roles,
        # The positions held, most recent first - the agents that read this
        # took the first three rows as the career so far, and on a resume
        # that lists PROJECTS first those were three project names.
        "positions": held_positions(roles),
        "skills": [s for s in row["skills"] if s.get("skill_id")],
    }
    await _require_readable_person(person_id)
    try:
        await cache.set_career_dna(
            person_id,
            result,
            identity_epoch=identity_epoch,
        )
    except semantic_memory.PersonErasedError as exc:
        raise HTTPException(
            status_code=410,
            detail="This identity changed while the profile was being read.",
        ) from exc
    return result


# ── Trajectory Query ─────────────────────────────────────────────────────────

class TrajectoryRequest(BaseModel):
    current_role: str
    current_seniority: str = "mid"
    target_role: str
    max_years: int = 5
    limit: int = 20


@app.post("/career-dna/trajectory")
async def get_trajectory(
    req: TrajectoryRequest,
    request: Request = None,
) -> dict[str, Any]:
    from . import cache

    if request is not None:
        await require_authenticated(request)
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
    request: Request = None,
) -> dict[str, Any]:
    from . import cache

    await authorize_person(request, candidate_id, allow_privileged=True)
    await _require_readable_person(candidate_id)
    identity_epoch = await _active_identity_epoch(candidate_id)
    cached = await cache.get_skill_gap(candidate_id, target_role)
    if cached:
        await _require_readable_person(candidate_id)
        try:
            await _require_identity_epoch(candidate_id, identity_epoch)
        except HTTPException:
            await cache.invalidate_person(candidate_id, strict=True)
            raise
        return {"candidate_id": candidate_id, "target_role": target_role, "gaps": cached}

    try:
        gaps = await skill_gap_query(candidate_id=candidate_id, target_role=target_role)
    except Exception as exc:
        raise _graph_unavailable(exc) from exc
    await _require_readable_person(candidate_id)
    try:
        await cache.set_skill_gap(
            candidate_id,
            target_role,
            gaps,
            identity_epoch=identity_epoch,
        )
    except semantic_memory.PersonErasedError as exc:
        raise HTTPException(
            status_code=410,
            detail="This identity changed while the skill gap was being read.",
        ) from exc
    return {"candidate_id": candidate_id, "target_role": target_role, "gaps": gaps}


# ── Resume Ingestion ─────────────────────────────────────────────────────────

class ResumeIngestRequest(BaseModel):
    person_id: str
    resume_text: str


class ResumeUploadReservationRequest(BaseModel):
    person_id: str
    # The browser derives this from the selected file. Replaying a reserve
    # request after a lost response must return the same order instead of
    # turning a user's first successful upload into a later "version".
    idempotency_key: str | None = Field(default=None, min_length=16, max_length=128)


def _raise_for_resume_ingest_error(result: dict[str, Any]) -> None:
    """Map a failed ingestion result onto the status code it deserves.

    An AI provider outage or an exhausted provider balance is a dependency
    failure, not a bad upload: report it as 503 so callers, monitors, and the
    resume page can tell "retry later" apart from "this file is unusable".
    """
    if result.get("status") != "error":
        return
    # A failed ingest has usually already paid for the extraction call — this
    # one cost $0.023 and recorded nothing, because spend was only logged on
    # the success path. Failures are the runs you most want to see.
    _log_resume_ingest_spend(result, source="failed")
    reason = result.get("reason")
    if reason == "person_erased":
        status_code = 410
    elif reason in AI_PROVIDER_ERROR_REASONS:
        status_code = 503
    else:
        status_code = 422
    raise HTTPException(status_code=status_code, detail=result)


@app.post("/career-dna/ingest/resume/reserve")
async def reserve_resume_upload(
    req: ResumeUploadReservationRequest,
    request: Request = None,
) -> dict[str, Any]:
    from memory.semantic import PersonErasedError, person_identity_epoch

    await authorize_person(request, req.person_id)
    try:
        identity_epoch = await person_identity_epoch(req.person_id)
        reservation_options: dict[str, Any] = {
            "expected_identity_epoch": identity_epoch,
        }
        if req.idempotency_key is not None:
            reservation_options["idempotency_key"] = req.idempotency_key
        upload_order = await reserve_resume_upload_order(
            req.person_id,
            **reservation_options,
        )
    except PersonErasedError as exc:
        raise HTTPException(
            status_code=410,
            detail="Resume ingestion is disabled because this identity was erased.",
        ) from exc
    return {
        "person_id": req.person_id,
        "upload_order": upload_order,
        "identity_epoch": identity_epoch,
    }


@app.post("/career-dna/profile/{person_id}/rebuild")
async def rebuild_profile_endpoint(
    person_id: str,
    re_extract: bool = False,
    request: Request = None,
) -> dict[str, Any]:
    """Re-run the graph write for the resume already on file.

    A change to how the graph is written reaches a fresh upload immediately and
    an existing profile never: uploading the same resume again takes the
    snapshot-reuse path and reports nodes_created: 0. This is the way an
    existing profile picks up a corrected write.

    ``re_extract=true`` reads the resume again with the model instead of
    replaying the stored extraction. A change to how a resume is read cannot
    reach an existing profile any other way: the stored extraction is what that
    reading produced, and it is kept post-quarantine, so records dropped as
    ungrounded are not in it to recover. It costs a full extraction, which is
    why it is opt-in.
    """
    from . import cache

    await authorize_person(request, person_id)
    identity_epoch = await _active_identity_epoch(person_id)
    result = await rebuild_profile_from_snapshot(
        person_id,
        re_extract=re_extract,
        expected_identity_epoch=identity_epoch,
    )
    _raise_for_resume_ingest_error(result)

    try:
        await cache.invalidate_person(
            person_id,
            expected_identity_epoch=identity_epoch,
        )
    except semantic_memory.PersonErasedError as exc:
        raise HTTPException(
            status_code=410,
            detail="This identity changed while the profile was rebuilt.",
        ) from exc
    embedding_usage = await _generate_embeddings(
        person_id,
        expected_resume_fingerprint=result.get("resume_fingerprint"),
        expected_upload_order=result.get("upload_order"),
        expected_identity_epoch=identity_epoch,
    )
    await _require_identity_epoch(person_id, identity_epoch)
    enriched = _include_embedding_usage(result, embedding_usage)
    _log_resume_ingest_spend(enriched, source="rebuild")
    return enriched


@app.post("/career-dna/ingest/resume")
async def ingest_resume_endpoint(
    req: ResumeIngestRequest,
    request: Request = None,
) -> dict[str, Any]:
    from . import cache
    from memory.semantic import PersonErasedError

    await authorize_person(request, req.person_id)
    try:
        identity_epoch = await semantic_memory.person_identity_epoch(req.person_id)
        upload_order = await reserve_resume_upload_order(
            req.person_id,
            expected_identity_epoch=identity_epoch,
        )
    except PersonErasedError as exc:
        raise HTTPException(
            status_code=410,
            detail="Resume ingestion is disabled because this identity was erased.",
        ) from exc
    result = await ingest_resume(
        person_id=req.person_id,
        resume_text=req.resume_text,
        upload_order=upload_order,
        expected_identity_epoch=identity_epoch,
    )
    _raise_for_resume_ingest_error(result)

    if result.get("status") == "superseded":
        return result

    # Bust person's cache after ingest
    try:
        await cache.invalidate_person(
            req.person_id,
            expected_identity_epoch=identity_epoch,
        )
    except semantic_memory.PersonErasedError as exc:
        raise HTTPException(
            status_code=410,
            detail="This identity changed while the resume was processed.",
        ) from exc

    embedding_usage = await _generate_embeddings(
        req.person_id,
        expected_resume_fingerprint=result.get("resume_fingerprint"),
        expected_upload_order=result.get("upload_order"),
        expected_identity_epoch=identity_epoch,
    )
    await _require_identity_epoch(req.person_id, identity_epoch)
    enriched = _include_embedding_usage(result, embedding_usage)
    _log_resume_ingest_spend(enriched, source="text")
    return enriched


@app.post("/career-dna/ingest/resume/upload")
async def upload_resume_file(
    background: BackgroundTasks,
    person_id: str = Form(...),
    file: UploadFile = File(...),
    upload_order: int | None = Form(None, ge=1),
    identity_epoch: int | None = Form(None, ge=0),
    retry: bool = Form(False),
    request: Request = None,
):
    """
    Pipeline 1 (extension) - accept a resume file in any format file_parser reads.
    Extracts text, then passes to the same ingest_resume pipeline as text paste.
    """
    from . import cache

    request_started = time.monotonic()
    from memory.semantic import (
        PersonErasedError,
        PersonIdentitySupersededError,
        person_identity_epoch,
    )

    # Direct unit callers receive FastAPI's Form descriptor when they omit the
    # optional argument; HTTP callers receive a real bool after parsing.
    retry = retry if type(retry) is bool else False

    await authorize_person(request, person_id)
    # Bind admission to the generation returned by /reserve before reading the
    # uploaded bytes. An order reserved by identity N must never be relabelled
    # as identity N+1 after delete/reactivate.
    try:
        active_identity_epoch = await person_identity_epoch(person_id)
        if upload_order is None:
            upload_order = await reserve_resume_upload_order(
                person_id,
                expected_identity_epoch=active_identity_epoch,
            )
            identity_epoch = active_identity_epoch
        elif type(identity_epoch) is not int:
            raise HTTPException(
                status_code=409,
                detail=(
                    "The resume reservation identity is missing. Reserve a new "
                    "upload and retry."
                ),
            )
        elif identity_epoch != active_identity_epoch:
            raise HTTPException(
                status_code=409,
                detail=(
                    "This resume reservation belongs to an older account "
                    "identity. Reserve a new upload and retry."
                ),
            )
    except PersonErasedError as exc:
        raise HTTPException(
            status_code=410,
            detail="Resume ingestion is disabled because this identity was erased.",
        ) from exc

    # Size guard. Read one byte past the limit and no further: the whole body
    # used to be read into memory before the check, so one oversized upload
    # could exhaust the task's 512 MB - and every ingest in flight on it -
    # before it was refused.
    data = await file.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"File too large. Maximum size is {MAX_BYTES // (1024*1024)} MB.",
        )

    # Format detection reads the bytes before trusting the name: a .doc renamed
    # .docx, or a PDF saved with no extension, is still the document it is.
    content_type = file.content_type or ""
    fmt = detect_format(file.filename or "", content_type, data)
    if fmt is None:
        raise HTTPException(
            status_code=415,
            detail=(
                f"Unsupported file type '{content_type or file.filename}'. "
                f"Upload {ACCEPTED_FORMATS_LABEL}."
            ),
        )

    # Extract text - in a worker thread, and bounded. pypdf is pure Python;
    # run inline on this process's one event loop, a large or badly built PDF
    # stalled every status poll, the ingest lease heartbeats and /health for
    # as long as it took, and past ~60s CloudFront answered 504 while the
    # server, once unblocked, still queued the job - so the person re-uploaded
    # and paid for two extractions. Nothing a parser raises is the service's
    # fault, so nothing it raises may be a 500.
    transcribed = False
    try:
        resume_text = await asyncio.wait_for(
            asyncio.to_thread(extract_text_from_bytes, data, fmt),
            timeout=_RESUME_TEXT_EXTRACTION_SECONDS,
        )
    except NeedsTranscription as needs:
        resume_text = await _transcribe_upload(
            data, needs, file.filename or "", request_started=request_started,
        )
        transcribed = True
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except asyncio.TimeoutError:
        raise HTTPException(
            status_code=422,
            detail=(
                "This file took too long to read. Export the original document "
                "as a PDF from Word or Google Docs (not a scan), then upload."
            ),
        )
    except Exception as exc:
        logger.warning(
            "resume_text_extraction_failed person_id=%s format=%s error_type=%s",
            person_id, fmt, type(exc).__name__,
        )
        raise HTTPException(
            status_code=422,
            detail="This file could not be read. Export it again, then upload.",
        ) from exc

    if len(resume_text.strip()) < 100 and fmt == "pdf" and not transcribed:
        # A design tool can draw a page's words as shapes and store a stray
        # label as text: a PDF that reads as a few characters is a picture.
        resume_text = await _transcribe_upload(
            data,
            NeedsTranscription(_RESUME_TOO_SHORT_MESSAGE, media_type="application/pdf"),
            file.filename or "",
            request_started=request_started,
        )
    if len(resume_text.strip()) < 100:
        raise HTTPException(status_code=422, detail=_RESUME_TOO_SHORT_MESSAGE)

    resume_fingerprint = hashlib.sha256(resume_text.encode("utf-8")).hexdigest()
    # The upload ends here. Everything past this point - an extraction, the
    # canonicalization calls, the embedding pass - is minutes of work, and it
    # was being done inside this request: CloudFront gives an origin sixty
    # seconds and then returns a 504, so the browser was told the upload had
    # failed while the ingest carried on behind it and finished. The file is
    # accepted, the work is handed off, and the outcome is collected from
    # /career-dna/ingest/resume/status.
    # FastAPI background tasks live only as long as this process. Persist the
    # extracted payload before claiming or returning HTTP 202 so a replacement
    # ECS task can recover an upload accepted by a process that disappears.
    from .ingestion import resume_jobs

    try:
        durable_job = await resume_jobs.persist(
            person_id=person_id,
            resume_text=resume_text,
            upload_order=upload_order,
            identity_epoch=identity_epoch,
            resume_fingerprint=resume_fingerprint,
            filename=file.filename or "",
            fmt=fmt,
        )
    except PersonIdentitySupersededError as exc:
        raise HTTPException(
            status_code=409,
            detail=(
                "This resume reservation belongs to an older account identity. "
                "Reserve a new upload and retry."
            ),
        ) from exc
    except PersonErasedError as exc:
        raise HTTPException(
            status_code=410,
            detail="Resume ingestion is disabled because this identity was erased.",
        ) from exc
    except ReservationNotCurrent as exc:
        # signup.html routes a 409 to a fresh reservation; nothing here is
        # an outage, and a retry of the same order can never succeed.
        raise HTTPException(
            status_code=409,
            detail=(
                "This upload was replaced by a newer one. Choose the file "
                "again to upload it."
            ),
        ) from exc
    except Exception as exc:
        logger.warning(
            "resume_upload_durable_handoff_unavailable person_id=%s error_type=%s",
            person_id,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=503,
            detail=(
                "Resume upload could not be safely queued. Your file was not "
                "accepted; please retry."
            ),
        ) from exc

    try:
        admission = await cache.claim_resume_job(person_id, {
            "status": "processing",
            "filename": file.filename,
            "format": fmt,
            "extracted_chars": len(resume_text),
            "upload_order": upload_order,
            "identity_epoch": identity_epoch,
            "resume_fingerprint": resume_fingerprint,
            "started_at": _utc_now_iso(),
        }, retry=retry)
    except PersonIdentitySupersededError as exc:
        raise HTTPException(
            status_code=409,
            detail=(
                "This resume reservation belongs to an older account identity. "
                "Reserve a new upload and retry."
            ),
        ) from exc
    except PersonErasedError as exc:
        raise HTTPException(
            status_code=410,
            detail="Resume ingestion is disabled because this identity was erased.",
        ) from exc
    except Exception as exc:
        logger.warning(
            "resume_upload_admission_unavailable person_id=%s error_type=%s",
            person_id,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=503,
            detail="Resume upload admission is temporarily unavailable. Please retry.",
        ) from exc
    action = admission.get("action")
    admitted_job = admission.get("job")
    if action == "rejected" or not isinstance(admitted_job, dict):
        try:
            await resume_jobs.discard_unclaimed(durable_job["job_id"])
        except Exception as exc:  # recovery will retry the safe discard
            logger.warning(
                "resume_upload_rejected_payload_cleanup_failed "
                "person_id=%s error_type=%s",
                person_id,
                type(exc).__name__,
            )
        raise HTTPException(
            status_code=409,
            detail=(
                "This resume upload is no longer current or the identity is "
                "being deleted. Reserve a new upload and retry."
            ),
        )
    if action not in {"start", "existing"}:
        raise HTTPException(
            status_code=503,
            detail="Resume upload admission returned an invalid state. Please retry.",
        )

    # A newer reservation for the same document can be coalesced onto the
    # canonical existing job. Both the worker and its poll URL must use the
    # admitted tuple, never the request tuple that happened to find it.
    try:
        bound_job = await resume_jobs.bind_claim(
            durable_job["job_id"],
            admitted_job={**admitted_job, "person_id": person_id},
            replace_claim=action == "start",
        )
    except Exception as exc:
        logger.warning(
            "resume_upload_claim_binding_failed person_id=%s error_type=%s",
            person_id,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=503,
            detail=(
                "Resume upload could not be safely queued. Your reservation "
                "is preserved; please retry."
            ),
        ) from exc
    if bound_job is None:
        raise HTTPException(
            status_code=503,
            detail=(
                "Resume upload could not acquire its processing claim. Your "
                "reservation is preserved; please retry."
            ),
        )

    canonical_order = bound_job.get("upload_order")
    canonical_epoch = bound_job.get("identity_epoch")
    if type(canonical_order) is not int or type(canonical_epoch) is not int:
        raise HTTPException(
            status_code=503,
            detail="Resume upload admission returned an invalid reservation.",
        )
    admitted_status = admitted_job.get("status")
    if admitted_status == "processing" and bound_job.get("should_launch") is True:
        background.add_task(
            _process_resume_upload,
            person_id=person_id,
            resume_text=bound_job["resume_text"],
            upload_order=canonical_order,
            identity_epoch=canonical_epoch,
            filename=bound_job["filename"],
            fmt=bound_job["format"],
            attempt=bound_job["attempt"],
            claim_id=bound_job["claim_id"],
            durable_job_id=bound_job["job_id"],
            durable_claim_id=bound_job["claim_id"],
        )
    elif admitted_status == "processing":
        pass
    elif admitted_status in {"ok", "partial", "error", "superseded"}:
        # A replay after the terminal Redis write needs no durable payload. The
        # exact-claim delete is safe even when another attempt has since won.
        try:
            await resume_jobs.complete_if_claim(
                bound_job["job_id"],
                bound_job["claim_id"],
            )
        except Exception as exc:
            logger.warning(
                "resume_upload_terminal_payload_cleanup_failed "
                "person_id=%s error_type=%s",
                person_id,
                type(exc).__name__,
            )
    else:
        raise HTTPException(
            status_code=503,
            detail="Resume upload admission returned an invalid state. Please retry.",
        )

    poll_path = _resume_upload_poll_path(
        person_id,
        upload_order=canonical_order,
        identity_epoch=canonical_epoch,
    )

    # A replay of a request whose result was already recorded returns that
    # result directly. Replays of a live job reattach to its poll URL without
    # launching a second extraction.
    response_status = 202 if admitted_job.get("status") == "processing" else 200
    return JSONResponse(
        status_code=response_status,
        content={
            "person_id": person_id,
            **_public_resume_job(admitted_job),
            "poll": poll_path,
        },
    )


async def _transcribe_upload(
    data: bytes,
    needs: NeedsTranscription,
    filename: str,
    *,
    request_started: float,
) -> str:
    """Have a scanned or photographed resume read, or refuse it as before.

    Every way this can fail - no provider that can see a page, no time left in
    the request, an outage, a page the model cannot read - ends in the refusal
    the upload always gave, so reading pictures can only add uploads that
    succeed.
    """
    from .ingestion import transcription

    budget = _RESUME_UPLOAD_REQUEST_SECONDS - (time.monotonic() - request_started)
    if budget < _RESUME_TRANSCRIPTION_MIN_SECONDS or not transcription.can_transcribe():
        raise HTTPException(status_code=422, detail=str(needs))
    try:
        text = await asyncio.wait_for(
            transcription.transcribe_resume(data, needs.media_type, filename),
            timeout=budget,
        )
    except Exception as exc:
        logger.warning(
            "resume_transcription_failed media_type=%s error_type=%s",
            needs.media_type,
            type(exc).__name__,
        )
        raise HTTPException(status_code=422, detail=str(needs)) from exc
    return normalize_resume_text(text)


def _resume_upload_poll_path(
    person_id: str,
    *,
    upload_order: int,
    identity_epoch: int,
) -> str:
    query = urlencode({
        "upload_order": upload_order,
        "identity_epoch": identity_epoch,
    })
    return (
        "/career-dna/ingest/resume/status/"
        f"{quote(person_id, safe='')}?{query}"
    )


def _utc_now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


_RESUME_JOB_SUMMARY_FIELDS = frozenset({
    "status",
    "reason",
    "message",
    "retryable",
    "graph_status",
    "reused_snapshot",
    "concurrent_reuse",
    "nodes_created",
    "edges_created",
    "work_history_entries",
    "education_entries",
    "skills_extracted",
    "skills_written",
    "certifications",
    "additional_evidence",
    "skipped",
    "review_queue_size",
    "validation_status",
    "provenance_mode",
    "quarantined_records",
    "retried_sections",
    "structured_sections",
    "preserved_source_lines",
    "finished_at",
})

# Well below the two-minute Redis processing lease. A live worker keeps its
# exact claim fresh; a dead process stops heartbeating and becomes reclaimable.
_RESUME_JOB_HEARTBEAT_SECONDS = 30

# The browser waits fifteen minutes for an accepted upload (awaitResumeIngest
# in starity-api.js). A healthy ingest ends well inside that. One still running
# at twelve is stuck - a provider connection held open by keep-alives, a stalled
# graph write - and its own heartbeat kept the lease, so the upload stayed
# "processing" past the page's patience and every retry re-attached to it.
_RESUME_INGEST_DEADLINE_SECONDS = 12 * 60


def _resume_memory_sync_summary(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    allowed = {
        "status",
        "operation",
        "retryable",
        "message",
        "tracking_status",
        "graph_status",
    }
    return {key: value[key] for key in allowed if key in value}


def _resume_job_record(result: dict[str, Any], trailer: dict[str, Any]) -> dict[str, Any]:
    """Keep polling state useful without caching raw model/resume diagnostics."""
    record = {
        key: result[key]
        for key in _RESUME_JOB_SUMMARY_FIELDS
        if key in result
    }
    memory_sync = _resume_memory_sync_summary(result.get("memory_sync"))
    if memory_sync is not None:
        record["memory_sync"] = memory_sync
    record.update(trailer)
    return record


def _public_resume_job(job: dict[str, Any]) -> dict[str, Any]:
    """Project a cached job onto the status contract exposed to the browser."""
    public_fields = _RESUME_JOB_SUMMARY_FIELDS | {
        "upload_order",
        "identity_epoch",
        "attempt",
        "started_at",
        "finished_at",
        "format",
        "extracted_chars",
    }
    result = {key: job[key] for key in public_fields if key in job}
    memory_sync = _resume_memory_sync_summary(job.get("memory_sync"))
    if memory_sync is not None:
        result["memory_sync"] = memory_sync
    return result


async def _process_resume_upload(
    *,
    person_id: str,
    resume_text: str,
    upload_order: int | None,
    filename: str,
    fmt: str,
    identity_epoch: int,
    attempt: int = 1,
    claim_id: str = "",
    durable_job_id: str = "",
    durable_claim_id: str = "",
) -> None:
    """Run the ingest after the upload has already been answered.

    Nothing here may raise into the request - there is no longer a request to
    raise into. Every outcome, including a failure, is written to the job so the
    page can collect it and say something true.
    """
    from . import cache
    from memory import semantic as semantic_memory

    trailer = {
        "filename": filename,
        "format": fmt,
        "extracted_chars": len(resume_text),
        "upload_order": upload_order,
        "identity_epoch": identity_epoch,
        "resume_fingerprint": hashlib.sha256(
            resume_text.encode("utf-8")
        ).hexdigest(),
        "attempt": attempt,
    }
    if claim_id:
        trailer["claim_id"] = claim_id
    heartbeat_task: asyncio.Task[None] | None = None
    if claim_id and type(upload_order) is int and upload_order > 0:
        # Re-check Redis immediately before any provider or graph work. A claim
        # can be delayed between cache admission and durable binding while a
        # Redis restart lets a newer claim win; the graph's empty-claim branch
        # alone cannot identify that stale launcher.
        try:
            owns_claim = await cache.renew_resume_job_lease(
                person_id,
                identity_epoch=identity_epoch,
                upload_order=upload_order,
                resume_fingerprint=trailer["resume_fingerprint"],
                attempt=attempt,
                claim_id=claim_id,
            )
        except semantic_memory.PersonErasedError:
            return
        except Exception as exc:
            logger.warning(
                "resume_upload_initial_claim_check_failed "
                "person_id=%s error_type=%s",
                person_id,
                type(exc).__name__,
            )
            # The durable payload remains pending. Recovery will retry after
            # the cache becomes reachable; processing without ownership would
            # create an unfenced duplicate.
            return
        if not owns_claim:
            logger.info(
                "resume_upload_stale_claim_not_started person_id=%s "
                "identity_epoch=%s upload_order=%s",
                person_id,
                identity_epoch,
                upload_order,
            )
            return
        worker_task = asyncio.current_task()
        heartbeat_task = asyncio.create_task(
            _resume_job_lease_heartbeat(
                person_id=person_id,
                identity_epoch=identity_epoch,
                upload_order=upload_order,
                resume_fingerprint=trailer["resume_fingerprint"],
                attempt=attempt,
                claim_id=claim_id,
                owner_task=worker_task,
            ),
            name=f"resume-lease-{claim_id[:12]}",
        )
    try:
        ingest_kwargs: dict[str, Any] = {
            "person_id": person_id,
            "resume_text": resume_text,
            "upload_order": upload_order,
        }
        if identity_epoch is not None:
            ingest_kwargs["expected_identity_epoch"] = identity_epoch
        result = await asyncio.wait_for(
            ingest_resume(**ingest_kwargs),
            timeout=_RESUME_INGEST_DEADLINE_SECONDS,
        )
        if result.get("status") in {"error", "superseded"}:
            await _cancel_resume_job_heartbeat(heartbeat_task)
            heartbeat_task = None
            finished = {**trailer, "finished_at": _utc_now_iso()}
            written = await cache.set_resume_job(
                person_id,
                _resume_job_record(result, finished),
            )
            await _complete_durable_resume_job(
                written=written,
                person_id=person_id,
                durable_job_id=durable_job_id,
                durable_claim_id=durable_claim_id,
            )
            _log_resume_ingest_spend({**result, **trailer}, source="upload")
            return

        await cache.invalidate_person(
            person_id,
            expected_identity_epoch=identity_epoch,
        )
        # The person's result is final here. Embeddings are a post-step - a
        # narrative read, twenty profile queries and a provider call - and sat
        # between the commit and the status the page was polling for, adding
        # ~40s to every upload before anyone saw their profile.
        finished = {**result, **trailer, "finished_at": _utc_now_iso()}
        await _cancel_resume_job_heartbeat(heartbeat_task)
        heartbeat_task = None
        written = await cache.set_resume_job(
            person_id,
            _resume_job_record(finished, trailer),
        )
        await _complete_durable_resume_job(
            written=written,
            person_id=person_id,
            durable_job_id=durable_job_id,
            durable_claim_id=durable_claim_id,
        )
        try:
            embedding_usage = await _generate_embeddings(
                person_id,
                expected_resume_fingerprint=result.get("resume_fingerprint"),
                expected_upload_order=result.get("upload_order"),
                expected_identity_epoch=identity_epoch,
            )
        except semantic_memory.PersonErasedError:
            raise
        except Exception as exc:  # noqa: BLE001 - the profile is already committed
            # Before the reorder this exception reached the outer handler and
            # rewrote a finished upload as "could not be processed".
            logger.warning(
                "resume_embeddings_post_step_failed person_id=%s error_type=%s",
                person_id, type(exc).__name__,
            )
            embedding_usage = {}
        _log_resume_ingest_spend(
            _include_embedding_usage(finished, embedding_usage), source="upload",
        )
    except semantic_memory.PersonErasedError:
        # Deletion/reactivation won after this upload was accepted. The old
        # generation must leave no status record in the fresh identity.
        logger.info(
            "resume_upload_abandoned_stale_identity person_id=%s "
            "identity_epoch=%s",
            person_id,
            identity_epoch,
        )
        return
    except TimeoutError:
        logger.warning(
            "resume_upload_processing_timed_out person_id=%s deadline_seconds=%s",
            person_id,
            _RESUME_INGEST_DEADLINE_SECONDS,
        )
        await _record_resume_processing_error(
            person_id=person_id,
            identity_epoch=identity_epoch,
            trailer=trailer,
            heartbeat_task=heartbeat_task,
            durable_job_id=durable_job_id,
            durable_claim_id=durable_claim_id,
            reason="resume_processing_timed_out",
            message=(
                "Reading your resume took too long and was stopped. Your saved "
                "resume data was not changed. Please upload it again."
            ),
            error_type="TimeoutError",
        )
        heartbeat_task = None
    except Exception as exc:  # noqa: BLE001 - the job is the only place to report
        # Provider/validation exceptions can contain source excerpts. Keep the
        # operational signal without putting resume text into CloudWatch.
        logger.warning(
            "resume_upload_processing_failed person_id=%s error_type=%s",
            person_id,
            type(exc).__name__,
        )
        await _record_resume_processing_error(
            person_id=person_id,
            identity_epoch=identity_epoch,
            trailer=trailer,
            heartbeat_task=heartbeat_task,
            durable_job_id=durable_job_id,
            durable_claim_id=durable_claim_id,
            reason="resume_processing_failed",
            message=(
                "Your resume was uploaded but could not be processed. "
                "Please try uploading it again."
            ),
            error_type=type(exc).__name__,
        )
        heartbeat_task = None
    finally:
        await _cancel_resume_job_heartbeat(heartbeat_task)


async def _record_resume_processing_error(
    *,
    person_id: str,
    identity_epoch: int,
    trailer: dict[str, Any],
    heartbeat_task: asyncio.Task[None] | None,
    durable_job_id: str,
    durable_claim_id: str,
    reason: str,
    message: str,
    error_type: str,
) -> None:
    """End the job the page is polling with a retryable error it can show."""
    from . import cache

    try:
        await _cancel_resume_job_heartbeat(heartbeat_task)
        finished = {**trailer, "finished_at": _utc_now_iso()}
        written = await cache.set_resume_job(
            person_id,
            _resume_job_record({
                "status": "error",
                "reason": reason,
                "message": message,
                "retryable": True,
                "error_type": error_type,
            }, finished),
        )
        await _complete_durable_resume_job(
            written=written,
            person_id=person_id,
            durable_job_id=durable_job_id,
            durable_claim_id=durable_claim_id,
        )
    except semantic_memory.PersonErasedError:
        logger.info(
            "resume_upload_error_not_recorded_stale_identity "
            "person_id=%s identity_epoch=%s",
            person_id,
            identity_epoch,
        )


async def _resume_job_lease_heartbeat(
    *,
    person_id: str,
    identity_epoch: int,
    upload_order: int,
    resume_fingerprint: str,
    attempt: int,
    claim_id: str,
    interval_seconds: float = _RESUME_JOB_HEARTBEAT_SECONDS,
    owner_task: asyncio.Task[Any] | None = None,
) -> None:
    """Renew only this worker's exact claim until it finishes or loses it."""
    from . import cache
    from memory import semantic as semantic_memory

    while True:
        await asyncio.sleep(interval_seconds)
        try:
            renewed = await cache.renew_resume_job_lease(
                person_id,
                identity_epoch=identity_epoch,
                upload_order=upload_order,
                resume_fingerprint=resume_fingerprint,
                attempt=attempt,
                claim_id=claim_id,
            )
        except semantic_memory.PersonErasedError:
            if owner_task is not None and not owner_task.done():
                owner_task.cancel()
            return
        except Exception as exc:  # the next heartbeat may outlive a short outage
            logger.warning(
                "resume_upload_lease_renewal_failed "
                "person_id=%s error_type=%s",
                person_id,
                type(exc).__name__,
            )
            continue
        if not renewed:
            # Another claim (or eviction followed by recovery) now owns this
            # logical job. Stop the expensive old extraction as well as fencing
            # its terminal write; otherwise every failover still does duplicate
            # model and graph work until the stale worker happens to finish.
            if owner_task is not None and not owner_task.done():
                owner_task.cancel()
            return


async def _cancel_resume_job_heartbeat(
    heartbeat_task: asyncio.Task[None] | None,
) -> None:
    if heartbeat_task is None:
        return
    heartbeat_task.cancel()
    try:
        await heartbeat_task
    except asyncio.CancelledError:
        pass


async def _complete_durable_resume_job(
    *,
    written: bool,
    person_id: str,
    durable_job_id: str,
    durable_claim_id: str,
) -> None:
    """Delete private queued text only after the exact terminal cache write."""
    if not written or not durable_job_id or not durable_claim_id:
        return
    from .ingestion import resume_jobs

    try:
        await resume_jobs.complete_if_claim(durable_job_id, durable_claim_id)
    except Exception as exc:
        # Redis already contains the terminal result. Leave the payload for the
        # recovery sweep to clean; never turn completed work into a false error.
        logger.warning(
            "resume_upload_durable_cleanup_failed person_id=%s error_type=%s",
            person_id,
            type(exc).__name__,
        )


@app.get("/career-dna/ingest/resume/status/{person_id}")
async def resume_upload_status(
    person_id: str,
    upload_order: int | None = Query(None, ge=1),
    identity_epoch: int | None = Query(None, ge=0),
    request: Request = None,
) -> dict[str, Any]:
    """Where the ingest for the last upload has got to.

    "no_job" is not an error: a person who has never uploaded, or whose job has
    aged out of the store, has nothing in flight and the page should say so
    rather than spin.
    """
    from . import cache

    await authorize_person(request, person_id)
    upload_order = upload_order if type(upload_order) is int else None
    identity_epoch = identity_epoch if type(identity_epoch) is int else None
    try:
        # Hold the same durable identity lock used by ingestion and erasure.
        # This makes the read linearizable with delete/reactivate and checks the
        # requested identity epoch against Postgres, not only cached metadata.
        async with semantic_memory.person_ingestion_guard(
            person_id,
            expected_identity_epoch=identity_epoch,
        ) as active_epoch:
            job = await cache.get_resume_job(person_id)
            if (
                isinstance(job, dict)
                and job.get("identity_epoch") != active_epoch
            ):
                job = None
    except semantic_memory.PersonIdentitySupersededError:
        return {
            "status": "superseded",
            "reason": "resume_identity_epoch_conflict",
            "person_id": person_id,
            "upload_order": upload_order,
            "identity_epoch": identity_epoch,
        }
    except semantic_memory.PersonErasedError as exc:
        raise HTTPException(
            status_code=410,
            detail="This identity was erased and is no longer available.",
        ) from exc
    except Exception as exc:
        logger.warning(
            "resume_upload_status_unavailable person_id=%s error_type=%s",
            person_id,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=503,
            detail=(
                "Resume status is temporarily unavailable. Please keep this "
                "page open while the status check retries."
            ),
        ) from exc
    if not isinstance(job, dict):
        return {"status": "no_job", "person_id": person_id}

    # Legacy callers may omit the qualifiers. New onboarding clients always
    # bind the poll to the exact reservation so an older tab cannot mistake a
    # newer upload (or a reactivated identity's upload) for its own result.
    if identity_epoch is not None and job.get("identity_epoch") != identity_epoch:
        return {
            "status": "superseded",
            "reason": "resume_identity_epoch_conflict",
            "person_id": person_id,
            "upload_order": upload_order,
            "identity_epoch": identity_epoch,
        }
    if upload_order is not None and job.get("upload_order") != upload_order:
        return {
            "status": "superseded",
            "reason": "resume_upload_order_conflict",
            "person_id": person_id,
            "upload_order": upload_order,
            "identity_epoch": identity_epoch,
        }
    return {"person_id": person_id, **_public_resume_job(job)}


async def _generate_embeddings(
    person_id: str,
    *,
    expected_resume_fingerprint: str | None = None,
    expected_upload_order: int | None = None,
    expected_identity_epoch: int | None = None,
) -> dict[str, Any]:
    """Generate profile embeddings and return complete, serializable usage."""
    try:
        from .embeddings import embed_profile_batch
        from .graph.queries.profile import get_career_narrative, get_full_profile

        if expected_identity_epoch is None:
            expected_identity_epoch = await semantic_memory.person_identity_epoch(
                person_id
            )
        summary = await get_career_narrative(person_id)
        profile = await get_full_profile(person_id)
        return await embed_profile_batch(
            person_id=person_id,
            summary_text=summary,
            roles=profile.get("roles", []),
            skills=profile.get("skills", []),
            expected_resume_fingerprint=expected_resume_fingerprint,
            expected_upload_order=expected_upload_order,
            expected_identity_epoch=expected_identity_epoch,
        )
    except Exception as exc:
        logger.warning(
            "Profile embedding skipped person_id=%s reason=profile_unavailable "
            "error_type=%s",
            person_id,
            type(exc).__name__,
        )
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


_GATE_ERROR_LOG_LIMIT = 6


def _validation_failure_summary(result: dict[str, Any]) -> str:
    """Compact `path:code` list from whichever quality gate rejected the resume.

    A quality-gate rejection carries no flat `errors` list - the detail sits in
    contract.errors and correlation.completeness.failure_reasons - so this
    logged "-" for every gate failure and made each one undiagnosable without
    catching the 422 in a browser. It now reports whichever gate rejected, with
    the coverage figures needed to tell "the model summarised the resume" from
    "one number went missing".
    """
    validation = result.get("validation")
    if not isinstance(validation, dict):
        return "-"

    errors = validation.get("errors")
    if not isinstance(errors, list) or not errors:
        parts: list[str] = []
        contract = validation.get("contract")
        if isinstance(contract, dict) and not contract.get("passed", True):
            for error in (contract.get("errors") or [])[:_GATE_ERROR_LOG_LIMIT]:
                if isinstance(error, dict):
                    parts.append(f"{error.get('path', '?')}:{error.get('code', '?')}")
        correlation = validation.get("correlation")
        if isinstance(correlation, dict):
            recheck = correlation.get("recheck") or {}
            remaining = recheck.get(
                "claims_unsupported", correlation.get("claims_unsupported")
            )
            if remaining:
                for claim in (correlation.get("unsupported_claims") or [])[
                    :_GATE_ERROR_LOG_LIMIT
                ]:
                    if isinstance(claim, dict):
                        fields = ",".join(
                            str(failure.get("field"))
                            for failure in (claim.get("evidence_failures") or [])
                            if isinstance(failure, dict) and failure.get("field")
                        )
                        parts.append(
                            f"{claim.get('path', '?')}:{claim.get('reason', '?')}"
                            + (f"[{fields}]" if fields else "")
                        )
            completeness = correlation.get("completeness")
            if isinstance(completeness, dict) and not completeness.get("passed", True):
                for reason in completeness.get("failure_reasons") or []:
                    parts.append(f"completeness:{reason}")
                # The coverage figures are what separate a summarised resume
                # from one that lost a single anchor.
                parts.append(
                    "cov(token=%s,unit=%s,num=%s/%s)" % (
                        completeness.get("source_token_coverage"),
                        completeness.get("source_unit_coverage"),
                        completeness.get("numeric_anchors_accounted"),
                        completeness.get("numeric_anchors"),
                    )
                )
            quarantined = correlation.get("quarantined_records") or []
            if quarantined:
                parts.append(f"quarantined={len(quarantined)}")
        return ",".join(parts) or "-"
    parts = []
    for error in errors[:_GATE_ERROR_LOG_LIMIT]:
        if not isinstance(error, dict):
            continue
        parts.append(
            f"{error.get('path', '?')}:{error.get('code', '?')}"
        )
    if len(errors) > _GATE_ERROR_LOG_LIMIT:
        parts.append(f"(+{len(errors) - _GATE_ERROR_LOG_LIMIT} more)")
    return ",".join(parts) or "-"


def _log_resume_ingest_spend(result: dict[str, Any], *, source: str) -> None:
    """Emit one greppable line per resume ingest.

    The pipeline already returns its own usage in the response body, but nothing
    recorded it, so per-resume cost could only be estimated by hand.
    `canonicalization_calls` is the interesting one: each is a separate LLM call
    for a skill that missed the exact and fuzzy taxonomy layers, and the same
    misses are re-paid for by every user until they are stored.
    """
    usage = result.get("ai_usage") or {}
    # A quality gate rejects with structured path/code errors. Without them the
    # log says only which gate failed, and the actual defect has to be recovered
    # from a response body pasted by hand.
    gate_detail = _validation_failure_summary(result)
    total = usage.get("total") or {}
    canonicalization = usage.get("canonicalization") or {}
    cost = total.get("estimated_cost_usd")
    # A failed ingest is a defect report, not routine accounting: log it at
    # WARNING so it survives even if INFO is disabled somewhere downstream.
    failed = result.get("status") == "error"
    emit = (
        logging.getLogger(__name__).warning
        if failed
        else logging.getLogger(__name__).info
    )
    emit(
        "resume_ingest_spend source=%s status=%s reason=%s cost_usd=%s "
        "cost_complete=%s input_tokens=%s output_tokens=%s "
        "canonicalization_calls=%s extracted_chars=%s gate_errors=%s",
        source,
        result.get("status", "unknown"),
        result.get("reason", "-"),
        "unknown" if cost is None else f"{float(cost):.6f}",
        total.get("cost_complete", False),
        total.get("input_tokens"),
        total.get("output_tokens"),
        canonicalization.get("calls", 0),
        result.get("extracted_chars", "-"),
        gate_detail,
    )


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
    request: Request = None,
) -> dict[str, Any]:
    import asyncpg
    import json

    await authorize_person(request, req.person_id)
    async with _person_write_guard(req.person_id):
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
async def ingest_outcome(
    req: OutcomeRequest,
    request: Request = None,
) -> dict[str, Any]:
    await authorize_person(request, req.person_id)
    try:
        async with _person_write_guard(req.person_id):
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
    except HTTPException:
        raise
    except Exception as exc:
        raise _graph_unavailable(exc) from exc


@app.get("/career-dna/applications/{person_id}")
async def get_applications(
    person_id: str,
    request: Request = None,
) -> dict[str, Any]:
    """Full application tracker with status counters and timeline."""
    await authorize_person(request, person_id, allow_privileged=True)
    try:
        async with _person_read_guard(person_id):
            return await get_application_tracker(person_id)
    except HTTPException:
        raise
    except Exception as exc:
        raise _graph_unavailable(exc) from exc


@app.get("/career-dna/rejections/{person_id}")
async def get_rejections(
    person_id: str,
    request: Request = None,
) -> dict[str, Any]:
    """All rejection records for rejection_analysis agent."""
    await authorize_person(request, person_id, allow_privileged=True)
    try:
        async with _person_read_guard(person_id):
            records = await get_rejection_history(person_id)
    except Exception as exc:
        if isinstance(exc, HTTPException):
            raise
        raise _graph_unavailable(exc) from exc
    return {"person_id": person_id, "rejections": records, "total": len(records)}


@app.get("/career-dna/outcomes/types")
async def list_outcome_types(request: Request = None) -> dict[str, Any]:
    """Return all valid outcome types."""
    if request is not None:
        await require_authenticated(request)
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
    request: Request = None,
) -> dict[str, Any]:
    await authorize_person(request, req.person_id)
    try:
        async with _person_write_guard(req.person_id):
            return await ingest_github(req.person_id, req.username, req.token)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"GitHub or graph error: {str(exc)}")


@app.post("/career-dna/proof/manual")
async def ingest_manual_endpoint(
    req: ManualProofRequest,
    request: Request = None,
) -> dict[str, Any]:
    await authorize_person(request, req.person_id)
    try:
        async with _person_write_guard(req.person_id):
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
    except HTTPException:
        raise
    except Exception as exc:
        raise _graph_unavailable(exc) from exc


@app.get("/career-dna/proof/{person_id}")
async def get_proof_endpoint(
    person_id: str,
    request: Request = None,
) -> dict[str, Any]:
    await authorize_person(request, person_id, allow_privileged=True)
    try:
        async with _person_read_guard(person_id):
            return await get_proof_of_work(person_id)
    except HTTPException:
        raise
    except Exception as exc:
        raise _graph_unavailable(exc) from exc


@app.get("/career-dna/resume/{person_id}")
async def get_current_resume_endpoint(
    person_id: str,
    request: Request = None,
) -> dict[str, Any]:
    """The text of the resume on file for this person.

    Their own uploaded document, so it is not gated: withholding it would be
    charging someone to read a file they wrote. ``has_resume`` is false rather
    than a 404 when nothing has been uploaded, because "you have not uploaded
    one yet" is a normal state the page has to draw, not an error.
    """
    from .ingestion.resume_pipeline import load_current_resume

    await authorize_person(request, person_id, allow_privileged=True)
    try:
        async with _person_read_guard(person_id):
            stored = await load_current_resume(person_id)
    except HTTPException:
        raise
    except Exception as exc:
        raise _graph_unavailable(exc) from exc
    if not stored:
        return {"person_id": person_id, "has_resume": False, "resume_text": ""}
    return {"person_id": person_id, "has_resume": True, **stored}


@app.get("/career-dna/platforms/{person_id}")
async def get_platforms_endpoint(
    person_id: str,
    request: Request = None,
) -> dict[str, Any]:
    await authorize_person(request, person_id, allow_privileged=True)
    try:
        async with _person_read_guard(person_id):
            connections = await get_platform_connections(person_id)
    except HTTPException:
        raise
    except Exception as exc:
        raise _graph_unavailable(exc) from exc
    return {"person_id": person_id, "connections": connections}


# ── Pipeline 2 — Discovery Chat ─────────────────────────────────────────────

_DISCOVERY_ONBOARDING_STRING_FIELDS = {
    "name",
    "title",
    "company",
    "career_stage",
    "next_move",
}
_DISCOVERY_ONBOARDING_LIST_FIELDS = {
    "motivators",
    "work_setup",
    "locations",
}
_DISCOVERY_ONBOARDING_NUMBER_FIELDS = {
    "risk_tolerance",
    "salary_target",
}


class DiscoveryStartRequest(BaseModel):
    person_id: str
    career_dna_summary: str = ""
    # The signup UI has always posted the resume's roles here. Nothing declared
    # the field, so Pydantic dropped it and the interview stopped being shaped
    # by the resume at all. The plan is still derived from the graph first;
    # this is the fallback for a profile whose roles have not landed yet.
    resume_sections: list[str] = Field(default_factory=list, max_length=50)
    onboarding_answers: dict[str, Any] = Field(default_factory=dict)
    request_id: str = Field(min_length=8, max_length=100)

    @field_validator("resume_sections", mode="before")
    @classmethod
    def clean_resume_sections(cls, value: Any) -> list[str]:
        if value in (None, ""):
            return []
        if not isinstance(value, list):
            raise ValueError("resume_sections must be a list of strings")
        cleaned: list[str] = []
        for item in value[:50]:
            if not isinstance(item, str):
                continue
            label = " ".join(item.split())[:120].strip()
            if label and label not in cleaned:
                cleaned.append(label)
        return cleaned

    @field_validator("onboarding_answers", mode="before")
    @classmethod
    def allowlist_onboarding_answers(cls, value: Any) -> dict[str, Any]:
        """Accept only bounded, typed onboarding facts as discovery context."""
        if value in (None, ""):
            return {}
        if not isinstance(value, dict):
            raise ValueError("onboarding_answers must be an object")

        allowed: dict[str, Any] = {}
        for key in _DISCOVERY_ONBOARDING_STRING_FIELDS:
            if key not in value:
                continue
            item = value[key]
            if not isinstance(item, str) or len(item) > 300:
                raise ValueError(f"onboarding_answers.{key} must be a short string")
            allowed[key] = item
        for key in _DISCOVERY_ONBOARDING_LIST_FIELDS:
            if key not in value:
                continue
            raw_items = value[key]
            if isinstance(raw_items, str):
                raw_items = [raw_items]
            if (
                not isinstance(raw_items, list)
                or len(raw_items) > 20
                or any(not isinstance(item, str) or len(item) > 200 for item in raw_items)
            ):
                raise ValueError(
                    f"onboarding_answers.{key} must be a bounded string list"
                )
            allowed[key] = list(raw_items)
        for key in _DISCOVERY_ONBOARDING_NUMBER_FIELDS:
            if key not in value:
                continue
            item = value[key]
            if isinstance(item, bool) or not isinstance(item, (int, float)):
                raise ValueError(f"onboarding_answers.{key} must be numeric")
            if not math.isfinite(float(item)):
                raise ValueError(f"onboarding_answers.{key} must be finite")
            allowed[key] = item
        return allowed

    @field_validator("request_id")
    @classmethod
    def validate_request_id(cls, value: str) -> str:
        normalized = value.strip()
        if len(normalized) < 8:
            raise ValueError("request_id must contain at least 8 characters")
        return normalized


class DiscoveryMessageRequest(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    request_id: str = Field(min_length=8, max_length=100)

    @field_validator("message")
    @classmethod
    def validate_message(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("message must not be blank")
        return normalized

    @field_validator("request_id")
    @classmethod
    def validate_request_id(cls, value: str) -> str:
        normalized = value.strip()
        if len(normalized) < 8:
            raise ValueError("request_id must contain at least 8 characters")
        return normalized


@app.post("/career-dna/discovery/start")
async def discovery_start(
    req: DiscoveryStartRequest,
    request: Request = None,
) -> dict[str, Any]:
    await authorize_person(request, req.person_id)
    try:
        await _ensure_legacy_erasure_reconciliation()
        await _require_graph_person_active(req.person_id)
        result = await start_discovery(
            req.person_id,
            onboarding_answers=req.onboarding_answers,
            request_id=req.request_id,
            resume_sections=req.resume_sections,
        )
        try:
            await _require_active_person(req.person_id)
        except HTTPException as exc:
            if exc.status_code == 410:
                raise
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "discovery_start_post_write_verification_unavailable",
                    "message": (
                        "Career discovery was started, but account-state "
                        "verification is temporarily unavailable. Please retry."
                    ),
                    "interaction_stored": True,
                    "session_stored": True,
                    "retryable": True,
                },
            ) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "discovery_start_post_write_verification_unavailable",
                    "message": (
                        "Career discovery was started, but account-state "
                        "verification is temporarily unavailable. Please retry."
                    ),
                    "interaction_stored": True,
                    "session_stored": True,
                    "retryable": True,
                },
            ) from exc
        return result
    except semantic_memory.PersonErasedError as exc:
        raise HTTPException(
            status_code=410,
            detail="Discovery is disabled because this identity was erased.",
        ) from exc
    except HTTPException:
        raise
    except Exception as exc:
        # The type alone is not enough to act on. DiscoverySessionStoreUnavailable
        # says a Redis call raised and nothing else - not which call, and not
        # what Redis actually said - so the only visible symptom of a broken
        # session store was a 503 with no cause attached to it anywhere.
        cause = exc.__cause__ or exc.__context__
        logging.getLogger(__name__).warning(
            "Discovery start failed (%s: %s) cause=%s: %s",
            type(exc).__name__,
            exc,
            type(cause).__name__ if cause else "none",
            cause if cause else "",
        )
        raise HTTPException(
            status_code=503,
            detail={
                "error": "discovery_start_unavailable",
                "message": "Career discovery could not be started. Please retry.",
                "retryable": True,
            },
        ) from exc


@app.get("/career-dna/discovery/active/{person_id}")
async def active_discovery_session(
    person_id: str,
    request: Request = None,
    session_id_hint: str | None = Query(default=None, max_length=200),
    request_id_hint: str | None = None,
) -> dict[str, Any]:
    """Return current state or the exact session needed for a safe retry."""
    await authorize_person(request, person_id)
    try:
        await _ensure_legacy_erasure_reconciliation()
        await ensure_person_not_erased(person_id)
        session = await get_current_discovery_session(
            person_id,
            session_id_hint=session_id_hint,
            request_id_hint=request_id_hint,
        )
        # Suppress a response if erasure won the race with the Redis read.
        await ensure_person_not_erased(person_id)
        return {
            "person_id": person_id,
            "active": session is not None,
            "session": session,
        }
    except semantic_memory.PersonErasedError as exc:
        raise HTTPException(
            status_code=410,
            detail="Discovery is disabled because this identity was erased.",
        ) from exc
    except HTTPException:
        raise
    except DiscoverySessionStoreUnavailable as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "discovery_recovery_unavailable",
                "message": (
                    "Career discovery state is temporarily unavailable. "
                    "Please retry."
                ),
                "retryable": True,
            },
        ) from exc
    except Exception as exc:
        logging.getLogger(__name__).warning(
            "Discovery recovery failed (%s)",
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=503,
            detail={
                "error": "discovery_recovery_unavailable",
                "message": (
                    "Career discovery state is temporarily unavailable. "
                    "Please retry."
                ),
                "retryable": True,
            },
        ) from exc


@app.post("/career-dna/discovery/{session_id}/message")
async def discovery_message(
    session_id: str,
    req: DiscoveryMessageRequest,
    request: Request = None,
) -> dict[str, Any]:
    person_id: str | None = None
    try:
        status = await get_session_status(session_id)
        person_id = status["person_id"]
        await authorize_person(request, person_id)
        # Session start already validated the graph identity, and the one-time
        # legacy reconciliation makes Postgres the complete write barrier.
        # Do not let a later Neo4j outage prevent the exact authored answer
        # from reaching the Postgres interaction ledger.
        await _ensure_legacy_erasure_reconciliation()
        result = await send_message(
            session_id,
            req.message,
            request_id=req.request_id,
        )
        try:
            await _require_active_person(person_id)
        except HTTPException as exc:
            if exc.status_code == 410:
                raise
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "discovery_post_write_verification_unavailable",
                    "message": (
                        "Your answer was saved, but account-state verification "
                        "is temporarily unavailable. Please retry."
                    ),
                    "interaction_stored": True,
                    "retryable": True,
                },
            ) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "discovery_post_write_verification_unavailable",
                    "message": (
                        "Your answer was saved, but account-state verification "
                        "is temporarily unavailable. Please retry."
                    ),
                    "interaction_stored": True,
                    "retryable": True,
                },
            ) from exc
        return result
    except DiscoveryAnswerStoredError as exc:
        try:
            if person_id is not None:
                await _require_active_person(person_id)
        except HTTPException as active_exc:
            if active_exc.status_code == 410:
                raise active_exc from exc
        except Exception:
            # The exact answer is already durable. Preserve that fact while
            # keeping the downstream processing failure retryable.
            pass
        raise HTTPException(
            status_code=503,
            detail={
                "error": "discovery_processing_unavailable",
                "message": (
                    "Your answer was saved, but Career Discovery could not "
                    "continue. Please retry."
                ),
                "interaction_stored": True,
                "retryable": True,
            },
        ) from exc
    except episodic_memory.IdempotencyConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except semantic_memory.PersonErasedError as exc:
        raise HTTPException(
            status_code=410,
            detail="Discovery is disabled because this identity was erased.",
        ) from exc
    except HTTPException:
        raise
    except Exception as exc:
        logging.getLogger(__name__).warning(
            "Discovery message failed (%s)",
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=503,
            detail={
                "error": "discovery_message_unavailable",
                "message": "Your answer could not be processed. Please retry.",
                "interaction_stored": False,
                "retryable": True,
            },
        ) from exc


@app.post("/career-dna/discovery/{session_id}/complete")
async def discovery_complete(
    session_id: str,
    request: Request = None,
) -> dict[str, Any]:
    try:
        status = await get_session_status(session_id)
        await authorize_person(request, status["person_id"])
        await _require_graph_person_active(status["person_id"])
        # Building the Career DNA can outlast the CloudFront origin read
        # timeout (iac/cloudfront.tf origin_read_timeout = 60). Holding the
        # connection for it means the browser gets an edge 504 with no body and
        # the progress bar stops wherever it was. Wait for a bounded slice of
        # that budget, then hand back a poll URL; the completion itself is
        # shielded and keeps running.
        completion = asyncio.ensure_future(complete_discovery(session_id))
        try:
            result = await asyncio.wait_for(
                asyncio.shield(completion),
                timeout=app_settings.discovery_completion_budget_seconds,
            )
        except asyncio.TimeoutError:
            if completion.done():
                # A timeout raised by the completion itself, not our budget.
                result = completion.result()
            else:
                completion.add_done_callback(_log_detached_completion)
                return JSONResponse(
                    status_code=202,
                    content={
                        "status": "in_progress",
                        "session_id": session_id,
                        "poll": _discovery_status_poll_path(session_id),
                    },
                )
        if result.get("status") != "completed":
            # An invalid extraction is an upstream AI failure, not a successful
            # completion. Keep the response retryable and structured without
            # reflecting raw provider output back to the browser.
            detail = {
                "error": "discovery_extraction_failed",
                "reason": result.get("reason", "completion_incomplete"),
                "session_id": session_id,
                "retryable": True,
            }
            for key in (
                "detail",
                "tokens_used",
                "estimated_cost_usd",
                "ai_usage",
            ):
                if key in result:
                    detail[key] = result[key]
            raise HTTPException(status_code=502, detail=detail)
        try:
            await _require_active_person(status["person_id"])
        except HTTPException as exc:
            if exc.status_code == 410:
                raise
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "discovery_completion_post_write_verification_unavailable",
                    "message": (
                        "Career discovery was completed, but account-state "
                        "verification is temporarily unavailable. Please retry."
                    ),
                    "interaction_stored": True,
                    "completion_stored": True,
                    "retryable": True,
                },
            ) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "discovery_completion_post_write_verification_unavailable",
                    "message": (
                        "Career discovery was completed, but account-state "
                        "verification is temporarily unavailable. Please retry."
                    ),
                    "interaction_stored": True,
                    "completion_stored": True,
                    "retryable": True,
                },
            ) from exc
        return result
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except semantic_memory.PersonErasedError as exc:
        raise HTTPException(
            status_code=410,
            detail="Discovery is disabled because this identity was erased.",
        ) from exc
    except HTTPException:
        raise
    except Exception as exc:
        logging.getLogger(__name__).warning(
            "Discovery completion failed (%s)",
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=503,
            detail={
                "error": "discovery_completion_unavailable",
                "message": "Career discovery could not be completed. Please retry.",
                "retryable": True,
            },
        ) from exc


def _log_detached_completion(task: asyncio.Task) -> None:
    """Collect the outcome of a completion the caller stopped waiting for.

    The reason is already recorded on the session for the status endpoint to
    report; this only keeps the outcome from surfacing as an unretrieved task
    exception.
    """
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logging.getLogger(__name__).warning(
            "Detached discovery completion failed (%s)",
            type(exc).__name__,
        )


def _discovery_status_poll_path(session_id: str) -> str:
    return f"/career-dna/discovery/{quote(session_id, safe='')}/status"


@app.get("/career-dna/discovery/{session_id}/status")
async def discovery_status(
    session_id: str,
    request: Request = None,
) -> dict[str, Any]:
    try:
        status = await get_session_status(session_id)
        await authorize_person(request, status["person_id"])
        async with _person_read_guard(status["person_id"]):
            return status
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/internal/entitlements/{person_id}/invalidate")
async def invalidate_entitlements(
    person_id: str,
    request: Request = None,
) -> dict[str, Any]:
    """Forget what we cached about this person's plan.

    The profile endpoint gates on a plan it caches for a minute. brain_api owns
    the subscription, so it is the only thing that knows a plan just changed;
    this is how it says so. Without it, someone who has just paid keeps seeing
    the locks until the TTL runs out.
    """
    await require_internal(request)
    from . import cache

    await cache.forget_entitlements(canonical_person_id(person_id))
    return {"status": "ok"}


# ── Career DNA Full Profile ──────────────────────────────────────────────────

@app.get("/career-dna/profile/{person_id}")
async def get_full_profile_endpoint(
    person_id: str,
    request: Request = None,
) -> dict[str, Any]:
    """Full Career DNA profile — all nodes: roles, skills, goals, motivators, proof, etc."""
    from .graph.queries.profile import PersonNotFoundError, get_full_profile
    from .entitlements import EntitlementsUnavailable, apply_to_profile, fetch_features
    principal = await authorize_person(request, person_id, allow_privileged=True)
    try:
        async with _person_read_guard(person_id, require_identity=True):
            profile = await get_full_profile(person_id)
    except PersonNotFoundError as exc:
        raise HTTPException(404, "Person not found") from exc
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(500, str(exc))

    # A trusted service gets the whole record. The lock exists to keep paid
    # analysis out of a browser's network tab, and the Brain is not a browser:
    # it reads these records to compute a score and returns the score, never the
    # records. Gating it here meant the same person scored 36% on free and 82%
    # on starter off identical history, because the skills had been stripped
    # before anything counted them - a plan changing what someone's career is
    # worth, rather than what they are shown.
    if getattr(principal, "internal", False):
        return profile

    # Withhold what has not been paid for. Hiding it in the browser would leave
    # the analysis sitting in the network tab; the lock is only real here.
    try:
        entitlements = await fetch_features(person_id)
    except EntitlementsUnavailable:
        # Fail closed on the data - a billing outage must not become a
        # free-content giveaway - but say so, so the page can report that it
        # could not confirm the plan rather than telling a paying customer to
        # upgrade.
        profile["entitlements_unavailable"] = True
        return apply_to_profile(profile, {})
    return apply_to_profile(profile, entitlements.get("features") or {})



@app.get("/career-dna/narrative/{person_id}")
async def get_narrative(
    person_id: str,
    lossless: bool = True,
    request: Request = None,
) -> dict[str, Any]:
    """AI-ready Career DNA narrative string - for use as LLM context.

    ``lossless=false`` returns the readable prose without the structured dump,
    for a caller that has to reason over it rather than store it. The default
    is unchanged: the voice service and the analysis agents read this too.
    """
    from .graph.queries.profile import PersonNotFoundError, get_career_narrative
    await authorize_person(request, person_id, allow_privileged=True)
    try:
        async with _person_read_guard(person_id, require_identity=True):
            narrative = await get_career_narrative(person_id, lossless=lossless)
            return {"person_id": person_id, "narrative": narrative}
    except PersonNotFoundError as exc:
        raise HTTPException(404, "Person not found") from exc
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(500, str(exc))


# ── Application Tracker (enhanced) ───────────────────────────────────────────

@app.get("/career-dna/tracker/{person_id}")
async def get_tracker(
    person_id: str,
    request: Request = None,
) -> dict[str, Any]:
    """
    Enhanced application tracker with:
    - Status counters (applied/screening/interview/offer/rejected/hired)
    - Per-application event timeline
    - Funnel stats
    """
    await authorize_person(request, person_id, allow_privileged=True)
    from .graph.queries.application_tracker import get_tracker_summary, get_pipeline_stats
    try:
        async with _person_read_guard(person_id):
            summary = await get_tracker_summary(person_id)
            stats = await get_pipeline_stats(person_id)
            return {**summary, "pipeline_stats": stats}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(500, str(exc))


@app.get("/career-dna/tracker/{person_id}/application/{application_id}")
async def get_application_detail_endpoint(
    person_id: str,
    application_id: str,
    request: Request = None,
) -> dict[str, Any]:
    """Full detail for a single application including events, rejection records, salary offers."""
    await authorize_person(request, person_id, allow_privileged=True)
    from .graph.neo4j_client import run_query
    from .graph.queries.application_tracker import get_application_detail
    async with _person_read_guard(person_id):
        owned = await run_query(
            """
            MATCH (p:Person {id: $person_id})-[:HAS_APPLICATION|APPLIED_TO]->
                  (application:Application {id: $application_id})
            RETURN application.id AS application_id
            LIMIT 1
            """,
            {
                "person_id": person_id,
                "application_id": application_id,
            },
        )
        if not owned:
            raise HTTPException(404, f"Application {application_id} not found")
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
async def find_referral_candidates(
    req: ReferralJobRequest,
    request: Request = None,
) -> dict[str, Any]:
    """
    Referral matching — user posts a role, Brain returns best-fit anonymised candidates
    from the Career DNA graph, ranked by skill match.
    """
    principal = await require_recruiter(request)
    from .graph.queries.referrals import find_candidates_for_role
    try:
        candidates = await find_candidates_for_role(
            required_skills=req.required_skills,
            seniority=req.seniority,
            location_pref=req.location,
            include_person_id=principal.internal,
        )
        return {
            "job_title": req.job_title,
            "company": req.company,
            "matched_candidates": candidates,
            "total": len(candidates),
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(500, str(exc))


@app.post("/referrals/record")
async def record_referral_endpoint(
    req: RecordReferralRequest,
    request: Request = None,
) -> dict[str, Any]:
    """Record that a user referred a candidate to a role."""
    await authorize_person(
        request,
        req.referrer_person_id,
        allow_privileged=True,
    )
    from .graph.queries.referrals import record_referral
    try:
        async with _person_write_guards(
            req.referrer_person_id,
            req.referred_person_id,
        ):
            return await record_referral(
                referrer_person_id=req.referrer_person_id,
                referred_person_id=req.referred_person_id,
                job_title=req.job_title,
                company=req.company,
            )
    except HTTPException:
        raise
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
async def create_company(
    req: CompanyCreateRequest,
    request: Request = None,
) -> dict[str, Any]:
    await require_privileged(request)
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
async def get_company_endpoint(
    company_id: str,
    request: Request = None,
) -> dict[str, Any]:
    if request is not None:
        await require_authenticated(request)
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
async def list_companies_endpoint(
    limit: int = 50,
    request: Request = None,
) -> dict[str, Any]:
    if request is not None:
        await require_authenticated(request)
    from .graph.queries.company import list_companies
    try:
        return {"companies": await list_companies(limit)}
    except Exception as exc:
        raise HTTPException(500, str(exc))


@app.put("/company/{company_id}/culture")
async def update_culture(
    company_id: str,
    req: CultureRequest,
    request: Request = None,
) -> dict[str, Any]:
    await require_privileged(request)
    from .graph.queries.company import upsert_culture
    try:
        return await upsert_culture(company_id, req.dict(exclude_none=True))
    except Exception as exc:
        raise HTTPException(500, str(exc))


@app.post("/company/{company_id}/comp-bands")
async def add_comp_band(
    company_id: str,
    req: CompBandRequest,
    request: Request = None,
) -> dict[str, Any]:
    await require_privileged(request)
    from .graph.queries.company import upsert_comp_band
    try:
        return await upsert_comp_band(company_id, req.dict())
    except Exception as exc:
        raise HTTPException(500, str(exc))


@app.post("/company/{company_id}/departments")
async def add_department(
    company_id: str,
    req: DepartmentRequest,
    request: Request = None,
) -> dict[str, Any]:
    await require_privileged(request)
    from .graph.queries.company import upsert_department
    try:
        return await upsert_department(company_id, req.dict())
    except Exception as exc:
        raise HTTPException(500, str(exc))


@app.post("/company/{company_id}/jd/{jd_id}/hiring-process")
async def record_hiring_process_endpoint(
    company_id: str,
    jd_id: str,
    req: HiringProcessRequest,
    request: Request = None,
) -> dict[str, Any]:
    await require_privileged(request)
    from .graph.queries.company import record_hiring_process
    try:
        return await record_hiring_process(company_id, jd_id, req.dict(exclude_none=True))
    except Exception as exc:
        raise HTTPException(500, str(exc))


@app.get("/company/{company_id}/velocity")
async def hiring_velocity(
    company_id: str,
    request: Request = None,
) -> dict[str, Any]:
    await require_privileged(request)
    from .graph.queries.company import get_hiring_velocity
    try:
        return await get_hiring_velocity(company_id)
    except Exception as exc:
        raise HTTPException(500, str(exc))


@app.get("/company/{company_id}/analytics")
async def company_analytics(
    company_id: str,
    request: Request = None,
) -> dict[str, Any]:
    await require_privileged(request)
    from .graph.queries.company import get_recruiter_analytics
    try:
        return await get_recruiter_analytics(company_id)
    except Exception as exc:
        raise HTTPException(500, str(exc))


# ── Shortlist endpoints ───────────────────────────────────────────────────────

@app.post("/jd/{jd_id}/shortlist")
async def add_to_shortlist(
    jd_id: str,
    req: ShortlistAddRequest,
    request: Request = None,
) -> dict[str, Any]:
    from .graph.queries.company import create_shortlist_entry
    await require_privileged(request)
    try:
        async with _person_write_guard(req.person_id):
            return await create_shortlist_entry(
                jd_id,
                req.person_id,
                req.dict(exclude_none=True),
            )
    except HTTPException:
        raise
    except Exception as exc:
        raise _graph_unavailable(exc) from exc


@app.get("/jd/{jd_id}/shortlist")
async def get_shortlist_endpoint(
    jd_id: str,
    request: Request = None,
) -> dict[str, Any]:
    from .graph.queries.company import get_shortlist
    await require_privileged(request)
    try:
        candidates = await get_shortlist(jd_id)
        return {
            "jd_id": jd_id,
            "candidates": await _filter_active_person_rows(candidates),
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise _graph_unavailable(exc) from exc


@app.put("/jd/{jd_id}/shortlist/stage")
async def update_stage(
    jd_id: str,
    req: ShortlistStageRequest,
    request: Request = None,
) -> dict[str, Any]:
    from .graph.queries.company import update_shortlist_stage
    await require_privileged(request)
    try:
        async with _person_write_guard(req.person_id):
            return await update_shortlist_stage(
                jd_id,
                req.person_id,
                req.stage,
                req.notes or "",
            )
    except HTTPException:
        raise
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


@app.post("/career-dna/{person_id}/erasure-barrier")
async def establish_erasure_barrier(
    person_id: str,
    request: Request = None,
    x_brain_internal_secret: str = Header(default=""),
) -> dict[str, Any]:
    """Block future writes before object-storage cleanup begins."""
    person_id = canonical_person_id(person_id)
    if request is None and x_brain_internal_secret:
        import hmac

        expected = os.environ.get("BRAIN_INTERNAL_SHARED_SECRET", "")
        if not expected or not hmac.compare_digest(
            x_brain_internal_secret,
            expected,
        ):
            raise HTTPException(status_code=401, detail="invalid internal credential")
    else:
        await require_internal(request)
    await _establish_postgres_erasure_barrier(person_id)
    return {"status": "blocked", "person_id": person_id}


@app.delete("/career-dna/{person_id}")
async def tombstone_person(
    person_id: str,
    request: Request = None,
    response: Response = None,
) -> dict[str, Any]:
    """Establish a durable write barrier, then erase graph and relational data."""
    from .graph.neo4j_client import run_write, run_write_batch
    from .ingestion.discovery_pipeline import erase_person_sessions
    from . import cache

    # Account deletion is orchestrated by Brain, which holds the cross-service
    # lifecycle lock while it retries every persistence layer. Allowing a
    # bearer to invoke this storage endpoint directly creates a check/use race
    # with reactivation, so network callers here must be the trusted Brain
    # service rather than a second user-facing deletion orchestrator.
    await require_internal(request)
    persistence = {
        "neo4j_tombstone": "pending",
        "neo4j_person_data": "pending",
        "postgres_person_data": "pending",
        "profile_cache": "pending",
        "discovery_sessions": "pending",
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

    try:
        await erase_person_sessions(person_id)
        persistence["discovery_sessions"] = "complete"
    except Exception as exc:
        persistence["discovery_sessions"] = "failed"
        errors.append({
            "component": "discovery_sessions",
            "error_type": type(exc).__name__,
        })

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


# ── Ported from Updated-Starity-Merged ────────────────────────────────────────
# Their ui/product/signup.html posts to /career-dna/ingest/phase1 and
# ui/product/coach.html posts to /career-dna/discovery/{id}/redo. Both pages
# ship on this branch, so without these two endpoints they 404 at runtime.

# The onboarding cards that feed these three fields now include free-text
# entry, and every value lands in Neo4j as-is. Bound them where they arrive.
# Generously: the widest card offers a handful of options, so twelve entries of
# eighty characters cannot be reached by any answer a person actually gives.
_PHASE1_MULTI_ANSWER_MAX_ENTRIES = 12
_PHASE1_MULTI_ANSWER_MAX_LENGTH = 80
# A scalar answer is stored exactly as it was written, separators included, so
# it is bounded as a whole too: the widest list that could have produced it.
_PHASE1_MULTI_ANSWER_MAX_TOTAL = _PHASE1_MULTI_ANSWER_MAX_ENTRIES * (
    _PHASE1_MULTI_ANSWER_MAX_LENGTH + 1
)


def _bounded_multi_answer(
    value: str | list[str],
    field_name: str,
) -> str | list[str]:
    """Bound a multi-answer onboarding field without changing a valid one.

    Blank entries are dropped rather than rejected — the ingestion normaliser
    already discards them, so rejecting one would fail a payload that means
    exactly what it did before.

    Every bound is measured on the text as written rather than on its stripped
    form, because stripping is not what the stores do: the graph normaliser
    strips, but the interaction ledger and the idempotency key take this value
    verbatim. Measuring the stripped length and keeping the raw one would leave
    padding unbounded in two stores out of three. A list answer is returned
    stripped, which is what the graph records anyway.
    """
    entries = value.split(",") if isinstance(value, str) else list(value)
    kept = [stripped for entry in entries if (stripped := entry.strip())]
    if len(kept) > _PHASE1_MULTI_ANSWER_MAX_ENTRIES:
        raise ValueError(
            f"{field_name} accepts at most "
            f"{_PHASE1_MULTI_ANSWER_MAX_ENTRIES} entries"
        )
    for entry in entries:
        if len(entry) > _PHASE1_MULTI_ANSWER_MAX_LENGTH:
            raise ValueError(
                f"each {field_name} entry must be at most "
                f"{_PHASE1_MULTI_ANSWER_MAX_LENGTH} characters"
            )
    if not isinstance(value, str):
        return kept
    # A scalar answer keeps its exact wording: it is copied verbatim into the
    # interaction ledger, and the comma split above is only for counting. That
    # verbatim copy is why its overall length has to be bounded here — blank
    # segments carry no entry to reject, but they are still stored.
    if len(value) > _PHASE1_MULTI_ANSWER_MAX_TOTAL:
        raise ValueError(
            f"{field_name} must be at most "
            f"{_PHASE1_MULTI_ANSWER_MAX_TOTAL} characters"
        )
    return value


class IdentityUpdateRequest(BaseModel):
    """What Edit Profile may change. Every field optional; at least one given."""

    name: str | None = Field(default=None, min_length=1, max_length=200)
    current_title: str | None = Field(default=None, max_length=200)
    current_company: str | None = Field(default=None, max_length=200)
    sector: str | None = Field(default=None, max_length=120)
    current_salary: float | None = Field(default=None, ge=0, le=100_000_000)
    location: str | None = Field(default=None, max_length=200)

    def provided(self) -> dict[str, Any]:
        return {
            key: (value.strip() if isinstance(value, str) else value)
            for key, value in self.model_dump().items()
            if value is not None
        }


@app.patch("/career-dna/profile/{person_id}/identity")
async def update_profile_identity(
    person_id: str,
    req: IdentityUpdateRequest,
    request: Request = None,
) -> dict[str, Any]:
    """Edit the identity the profile shows: name, title, company, sector, CTC, location.

    These live on the Person node - the graph is the profile's source of truth
    (ADR-001) - and a name set here outranks both the account name onboarding
    wrote and the name the resume gave, because the person typed it.
    """
    from . import cache
    from .graph.neo4j_client import run_write_batch
    from .graph.queries.profile import PersonNotFoundError, get_full_profile

    await authorize_person(request, person_id)
    fields = req.provided()
    if not fields:
        raise HTTPException(status_code=422, detail="Nothing to update.")
    assignments = ", ".join(f"p.{key} = ${key}" for key in fields)
    if "name" in fields:
        assignments += ", p.name_source = 'user'"
    try:
        async with _person_write_guard(person_id):
            await run_write_batch([(
                f"""
                MATCH (p:Person {{id: $person_id}})
                WHERE p.deleted_at IS NULL
                SET {assignments}, p.identity_updated_at = datetime()
                RETURN p.id AS id
                """,
                {"person_id": person_id, **fields},
            )])
            await cache.invalidate_person(person_id)
            profile = await get_full_profile(person_id)
    except PersonNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Person not found") from exc
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "profile_storage_unavailable",
                "message": "Your profile could not be saved. Please retry.",
                "retryable": True,
            },
        ) from exc
    return {"person_id": person_id, "identity": profile["identity"]}


class Phase1Request(BaseModel):
    person_id: str = Field(min_length=1, max_length=200)
    career_stage: str = Field(default="", max_length=200)
    motivators: list[str] = Field(default_factory=list)
    next_move: str = Field(default="", max_length=200)
    work_setup: str | list[str] = ""
    risk_tolerance: float | None = Field(default=None, ge=1, le=10)
    salary_target: float | None = Field(default=None, ge=5, le=100)
    current_salary: float | None = Field(default=None, ge=1, le=100)
    locations: str | list[str] = ""
    name: str = Field(default="", max_length=200)
    title: str = Field(default="", max_length=200)
    company: str = Field(default="", max_length=200)
    answer_key: Literal[
        "career_stage",
        "motivators",
        "next_move",
        "work_setup",
        "risk_tolerance",
        "salary_target",
        "current_salary",
        "locations",
        "completed",
    ] | None = None
    question: str = Field(default="", max_length=300)
    request_id: str | None = Field(default=None, min_length=8, max_length=100)

    @field_validator("motivators", "work_setup", "locations", mode="after")
    @classmethod
    def bound_multi_answers(
        cls,
        value: str | list[str],
        info: ValidationInfo,
    ) -> str | list[str]:
        return _bounded_multi_answer(value, info.field_name or "answer")

    @field_validator("request_id")
    @classmethod
    def normalize_request_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if len(normalized) < 8:
            raise ValueError("request_id must contain at least 8 characters")
        return normalized


_PHASE1_ANSWER_FIELDS = (
    "career_stage",
    "motivators",
    "next_move",
    "work_setup",
    "risk_tolerance",
    "salary_target",
    "current_salary",
    "locations",
)


def _phase1_interaction_content(req: Phase1Request) -> dict[str, Any]:
    """Build an allowlisted, exact envelope for the raw interaction ledger."""
    if req.answer_key and req.answer_key != "completed":
        answer_keys = (req.answer_key,)
    else:
        answer_keys = _PHASE1_ANSWER_FIELDS
    answers = {key: getattr(req, key) for key in answer_keys}
    return {
        "schema_version": 1,
        "provenance": "user_asserted",
        "answer_key": req.answer_key or "completed",
        "question": req.question,
        "answers": answers,
        "profile_eligible": True,
        "resume_eligible": False,
    }


def _phase1_idempotency_key(
    req: Phase1Request,
    content: dict[str, Any],
) -> str:
    if req.request_id:
        return req.request_id
    digest = hashlib.sha256(
        json.dumps(
            content,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    return f"phase1:{digest}"


class DiscoveryRedoRequest(BaseModel):
    request_id: str | None = Field(default=None, min_length=8, max_length=100)

    @field_validator("request_id")
    @classmethod
    def validate_request_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if len(normalized) < 8:
            raise ValueError("request_id must contain at least 8 characters")
        return normalized


@app.post("/career-dna/ingest/phase1")
async def ingest_phase1_endpoint(
    req: Phase1Request,
    request: Request = None,
) -> dict[str, Any]:
    await authorize_person(request, req.person_id)
    interaction_content = _phase1_interaction_content(req)
    try:
        # Once legacy graph-only tombstones have been copied to Postgres, the
        # interaction ledger can accept this exact answer without depending on
        # Neo4j availability. The graph projection happens afterward.
        await _ensure_legacy_erasure_reconciliation()
        interaction_event_id = await episodic_memory.write_event(
            person_id=req.person_id,
            turn_type=(
                "onboarding_completed"
                if interaction_content["answer_key"] == "completed"
                else "onboarding_answer"
            ),
            content=interaction_content,
            surface="signup",
            source="user",
            idempotency_key=_phase1_idempotency_key(req, interaction_content),
        )
    except episodic_memory.IdempotencyConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except semantic_memory.PersonErasedError as exc:
        raise HTTPException(
            status_code=410,
            detail="Onboarding is disabled because this identity was erased.",
        ) from exc
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "interaction_persistence_unavailable",
                "message": "Your answer could not be saved. Please retry.",
                "retryable": True,
            },
        ) from exc
    try:
        selected_key = (
            req.answer_key
            if req.answer_key and req.answer_key != "completed"
            else None
        )

        def selected(field_name: str, empty: Any) -> Any:
            if selected_key and selected_key != field_name:
                return empty
            return getattr(req, field_name)

        result = await ingest_phase1(
            person_id=req.person_id,
            career_stage=selected("career_stage", ""),
            motivators=selected("motivators", None),
            next_move=selected("next_move", ""),
            work_setup=selected("work_setup", ""),
            risk_tolerance=selected("risk_tolerance", None),
            salary_target=selected("salary_target", None),
            current_salary=selected("current_salary", None),
            locations=selected("locations", ""),
            name=req.name if selected_key is None else "",
            title=req.title if selected_key is None else "",
            company=req.company if selected_key is None else "",
            source_interaction_id=interaction_event_id,
            submitted_fields=(
                {selected_key}
                if selected_key is not None
                else set(_PHASE1_ANSWER_FIELDS)
            ),
        )
        try:
            await _require_active_person(req.person_id)
        except HTTPException as exc:
            if exc.status_code == 410:
                raise
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "phase1_post_write_verification_unavailable",
                    "message": (
                        "Your answer was saved, but account-state verification "
                        "is temporarily unavailable. Please retry."
                    ),
                    "interaction_stored": True,
                    "interaction_event_id": interaction_event_id,
                    "retryable": True,
                },
            ) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "phase1_post_write_verification_unavailable",
                    "message": (
                        "Your answer was saved, but account-state verification "
                        "is temporarily unavailable. Please retry."
                    ),
                    "interaction_stored": True,
                    "interaction_event_id": interaction_event_id,
                    "retryable": True,
                },
            ) from exc
        return {
            **result,
            "interaction_stored": True,
            "interaction_event_id": interaction_event_id,
        }
    except semantic_memory.PersonErasedError as exc:
        raise HTTPException(
            status_code=410,
            detail="Onboarding is disabled because this identity was erased.",
        ) from exc
    except HTTPException:
        raise
    except Exception as exc:
        try:
            await _require_active_person(req.person_id)
        except HTTPException as active_exc:
            if active_exc.status_code == 410:
                raise active_exc from exc
        except Exception:
            # The immutable interaction event was already committed. Preserve
            # its retry identity even if the follow-up status check is down.
            pass
        graph_error = _graph_unavailable(exc)
        graph_error.detail = {
            "error": "career_graph_unavailable",
            "message": (
                "Your answer was saved, but Career DNA could not be updated. "
                "Please retry."
            ),
            "interaction_stored": True,
            "interaction_event_id": interaction_event_id,
            "retryable": True,
        }
        raise graph_error from exc


@app.post("/career-dna/discovery/{session_id}/redo")
async def discovery_redo(
    session_id: str,
    request: Request = None,
    req: DiscoveryRedoRequest | None = None,
) -> dict[str, Any]:
    """Undo the last answer and re-present the previous question."""
    try:
        status = await get_session_status(session_id)
        await authorize_person(request, status["person_id"])
        await _require_graph_person_active(status["person_id"])
        result = await redo_last_question(
            session_id,
            request_id=req.request_id if req else None,
        )
        await _require_active_person(status["person_id"])
        return result
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except semantic_memory.PersonErasedError as exc:
        raise HTTPException(
            status_code=410,
            detail="Discovery is disabled because this identity was erased.",
        ) from exc
    except HTTPException:
        raise
