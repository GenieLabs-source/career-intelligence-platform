from __future__ import annotations

import asyncio
import hashlib
from contextlib import asynccontextmanager

import pytest


@pytest.mark.asyncio
async def test_committed_episodic_event_survives_connection_close_error(monkeypatch):
    from memory import episodic

    class Connection:
        @asynccontextmanager
        async def transaction(self):
            yield

        async def execute(self, *_args):
            return None

        async def fetchval(self, *_args):
            return "durable-event-id"

        async def fetchrow(self, *_args):
            return None

        async def close(self):
            raise RuntimeError("socket teardown failed after commit")

    async def connect():
        return Connection()

    monkeypatch.setattr(episodic, "_conn", connect)
    monkeypatch.setattr(episodic, "_source_column_ready", True)

    event_id = await episodic.write_event(
        person_id="person-1",
        turn_type="onboarding_answer",
        content={"answers": {"career_stage": "Growth phase"}},
        idempotency_key="phase1-request-1",
    )

    assert event_id == "durable-event-id"


@pytest.mark.asyncio
async def test_legacy_graph_erasure_reconciliation_builds_postgres_barriers_once(
    monkeypatch,
):
    import asyncpg
    import career_dna_service.main as main
    from career_dna_service.graph import neo4j_client

    graph_reads = 0
    executed: list[tuple[str, tuple[object, ...]]] = []

    async def graph_tombstones(_query, _params):
        nonlocal graph_reads
        graph_reads += 1
        return [
            {"person_id": "legacy-erased-person"},
            {"person_id": ""},
            {},
        ]

    class Connection:
        @asynccontextmanager
        async def transaction(self):
            yield

        async def execute(self, query, *args):
            executed.append((query, args))

        async def fetch(self, query):
            assert "information_schema.columns" in query
            return [{"table_schema": "public", "table_name": "episodic_memory"}]

        async def fetchval(self, query):
            assert query == "SELECT current_schema()"
            return "public"

        async def close(self):
            return None

    async def connect(_dsn):
        return Connection()

    monkeypatch.setattr(
        main,
        "_legacy_erasure_reconciliation_complete",
        False,
    )
    monkeypatch.setenv("POSTGRES_DSN", "postgresql://unused/test")
    monkeypatch.setattr(neo4j_client, "run_query", graph_tombstones)
    monkeypatch.setattr(asyncpg, "connect", connect)

    await main._ensure_legacy_erasure_reconciliation()
    await main._ensure_legacy_erasure_reconciliation()

    expected_hash = hashlib.sha256(b"legacy-erased-person").hexdigest()
    inserted_values = [
        args[0]
        for query, args in executed
        if "INSERT INTO privacy_erasure_tombstones" in query
    ]
    assert graph_reads == 1
    assert inserted_values == [expected_hash]
    assert "legacy-erased-person" not in inserted_values
    assert any(
        'DELETE FROM "public"."episodic_memory" WHERE person_id = $1' in query
        and args == ("legacy-erased-person",)
        for query, args in executed
    )


@pytest.mark.asyncio
async def test_phase1_durable_input_no_longer_needs_graph_preflight(monkeypatch):
    import career_dna_service.main as main

    calls: list[str] = []

    async def authorize(_request, _person_id):
        return None

    async def reconciled():
        calls.append("reconciled")

    async def persist(**_kwargs):
        calls.append("persisted")
        return "event-1"

    async def graph_projection(**_kwargs):
        calls.append("projection")
        raise RuntimeError("neo4j unavailable")

    monkeypatch.setattr(main, "authorize_person", authorize)
    monkeypatch.setattr(main, "_ensure_legacy_erasure_reconciliation", reconciled)
    monkeypatch.setattr(main.episodic_memory, "write_event", persist)
    monkeypatch.setattr(main, "ingest_phase1", graph_projection)

    with pytest.raises(main.HTTPException) as error:
        await main.ingest_phase1_endpoint(
            main.Phase1Request(
                person_id="person-1",
                career_stage="Growth phase",
                answer_key="career_stage",
                question="Where are you in your career?",
                request_id="phase1-request-1",
            )
        )

    assert calls == ["reconciled", "persisted", "projection"]
    assert error.value.status_code == 503
    assert error.value.detail["interaction_stored"] is True
    assert error.value.detail["interaction_event_id"] == "event-1"


@pytest.mark.asyncio
async def test_discovery_message_durable_input_no_longer_needs_graph_preflight(
    monkeypatch,
):
    import career_dna_service.main as main

    async def status(_session_id):
        return {"person_id": "person-1"}

    async def allow(*_args, **_kwargs):
        return None

    async def stored_then_failed(*_args, **_kwargs):
        raise main.DiscoveryAnswerStoredError("answer is durable")

    async def graph_preflight_must_not_run(*_args, **_kwargs):
        raise AssertionError("message capture must not depend on Neo4j")

    monkeypatch.setattr(main, "get_session_status", status)
    monkeypatch.setattr(main, "authorize_person", allow)
    monkeypatch.setattr(main, "_ensure_legacy_erasure_reconciliation", allow)
    monkeypatch.setattr(main, "_require_active_person", allow)
    monkeypatch.setattr(
        main,
        "_require_graph_person_active",
        graph_preflight_must_not_run,
    )
    monkeypatch.setattr(main, "send_message", stored_then_failed)

    with pytest.raises(main.HTTPException) as error:
        await main.discovery_message(
            "session-1",
            main.DiscoveryMessageRequest(
                message="My exact first discovery answer",
                request_id="discovery-request-1",
            ),
        )

    assert error.value.status_code == 503
    assert error.value.detail["interaction_stored"] is True


@pytest.mark.asyncio
async def test_readiness_does_not_reset_healthy_graph_for_reconciliation_failure(
    monkeypatch,
):
    import asyncpg
    import career_dna_service.cache as cache
    import career_dna_service.main as main

    calls = {"verify": 0, "reconcile": 0, "reset": 0}

    class Postgres:
        async def fetchval(self, _query):
            return 1

        async def close(self):
            return None

    class Redis:
        async def ping(self):
            return True

    class Driver:
        async def verify_connectivity(self):
            calls["verify"] += 1

    async def connect(_dsn):
        return Postgres()

    async def reconciliation_failure():
        calls["reconcile"] += 1
        raise RuntimeError("postgres reconciliation unavailable")

    async def reset():
        calls["reset"] += 1

    monkeypatch.setenv("POSTGRES_DSN", "postgresql://unused/test")
    monkeypatch.setattr(asyncpg, "connect", connect)
    monkeypatch.setattr(cache, "_get_redis", lambda: Redis())
    monkeypatch.setattr(main, "get_driver", lambda: Driver())
    monkeypatch.setattr(
        main,
        "_ensure_legacy_erasure_reconciliation",
        reconciliation_failure,
    )
    monkeypatch.setattr(main, "reset_driver", reset)

    dependencies = await main._runtime_dependency_readiness()

    assert dependencies == {"postgres": True, "redis": True, "neo4j": False}
    assert calls == {"verify": 1, "reconcile": 1, "reset": 0}


@pytest.mark.asyncio
async def test_startup_bounds_legacy_reconciliation_before_starting_scheduler(
    monkeypatch,
):
    import career_dna_service.main as main

    calls = []

    async def initialize():
        calls.append("schema")

    async def postgres():
        calls.append("postgres")

    async def blocked_reconciliation():
        calls.append("reconciliation")
        await asyncio.Event().wait()

    monkeypatch.setattr(main, "get_driver", lambda: calls.append("driver"))
    monkeypatch.setattr(main, "initialize_schema", initialize)
    monkeypatch.setattr(main, "init_job_tables", postgres)
    monkeypatch.setattr(
        main,
        "_ensure_legacy_erasure_reconciliation",
        blocked_reconciliation,
    )
    monkeypatch.setattr(
        main,
        "_LEGACY_ERASURE_RECONCILIATION_TIMEOUT_SECONDS",
        0.01,
    )
    monkeypatch.setattr(main, "start_scheduler", lambda: calls.append("scheduler"))

    await main._startup()

    assert calls == [
        "driver",
        "schema",
        "postgres",
        "reconciliation",
        "scheduler",
    ]


@pytest.mark.asyncio
async def test_discovery_start_reports_durable_session_on_post_write_check_failure(
    monkeypatch,
):
    import career_dna_service.main as main

    async def allow(*_args, **_kwargs):
        return None

    async def start(*_args, **_kwargs):
        return {"session_id": "discovery-session-1", "status": "active"}

    async def verification_failure(_person_id):
        raise RuntimeError("privacy verification unavailable")

    monkeypatch.setattr(main, "authorize_person", allow)
    monkeypatch.setattr(main, "_ensure_legacy_erasure_reconciliation", allow)
    monkeypatch.setattr(main, "_require_graph_person_active", allow)
    monkeypatch.setattr(main, "start_discovery", start)
    monkeypatch.setattr(main, "_require_active_person", verification_failure)

    with pytest.raises(main.HTTPException) as error:
        await main.discovery_start(
            main.DiscoveryStartRequest(
                person_id="person-1",
                request_id="discovery-start-1",
            )
        )

    assert error.value.status_code == 503
    assert error.value.detail["error"] == (
        "discovery_start_post_write_verification_unavailable"
    )
    assert error.value.detail["interaction_stored"] is True
    assert error.value.detail["session_stored"] is True
    assert error.value.detail["retryable"] is True


@pytest.mark.asyncio
async def test_discovery_success_reports_saved_answer_on_raw_post_write_failure(
    monkeypatch,
):
    import career_dna_service.main as main

    async def status(_session_id):
        return {"person_id": "person-1"}

    async def allow(*_args, **_kwargs):
        return None

    async def send(*_args, **_kwargs):
        return {"message": "Next question", "turn": 2}

    async def verification_failure(_person_id):
        raise RuntimeError("privacy verification unavailable")

    monkeypatch.setattr(main, "get_session_status", status)
    monkeypatch.setattr(main, "authorize_person", allow)
    monkeypatch.setattr(main, "_ensure_legacy_erasure_reconciliation", allow)
    monkeypatch.setattr(main, "send_message", send)
    monkeypatch.setattr(main, "_require_active_person", verification_failure)

    with pytest.raises(main.HTTPException) as error:
        await main.discovery_message(
            "session-1",
            main.DiscoveryMessageRequest(
                message="Keep this answer",
                request_id="discovery-answer-1",
            ),
        )

    assert error.value.status_code == 503
    assert error.value.detail["error"] == (
        "discovery_post_write_verification_unavailable"
    )
    assert error.value.detail["interaction_stored"] is True
    assert error.value.detail["retryable"] is True


@pytest.mark.asyncio
async def test_discovery_processing_failure_preserves_concurrent_erasure(
    monkeypatch,
):
    import career_dna_service.main as main

    async def status(_session_id):
        return {"person_id": "person-1"}

    async def allow(*_args, **_kwargs):
        return None

    async def stored_then_failed(*_args, **_kwargs):
        raise main.DiscoveryAnswerStoredError("answer is durable")

    async def erased(_person_id):
        raise main.HTTPException(status_code=410, detail="identity erased")

    monkeypatch.setattr(main, "get_session_status", status)
    monkeypatch.setattr(main, "authorize_person", allow)
    monkeypatch.setattr(main, "_ensure_legacy_erasure_reconciliation", allow)
    monkeypatch.setattr(main, "send_message", stored_then_failed)
    monkeypatch.setattr(main, "_require_active_person", erased)

    with pytest.raises(main.HTTPException) as error:
        await main.discovery_message(
            "session-1",
            main.DiscoveryMessageRequest(
                message="Erase-race answer",
                request_id="discovery-erasure-race",
            ),
        )

    assert error.value.status_code == 410
    assert error.value.detail == "identity erased"


@pytest.mark.asyncio
async def test_discovery_completion_reports_post_write_verification_failure(
    monkeypatch,
):
    import career_dna_service.main as main

    async def status(_session_id):
        return {"person_id": "person-1"}

    async def allow(*_args, **_kwargs):
        return None

    async def complete(_session_id):
        return {"status": "completed", "session_id": "session-1"}

    async def verification_failure(_person_id):
        raise RuntimeError("privacy verification unavailable")

    monkeypatch.setattr(main, "get_session_status", status)
    monkeypatch.setattr(main, "authorize_person", allow)
    monkeypatch.setattr(main, "_require_graph_person_active", allow)
    monkeypatch.setattr(main, "complete_discovery", complete)
    monkeypatch.setattr(main, "_require_active_person", verification_failure)

    with pytest.raises(main.HTTPException) as error:
        await main.discovery_complete("session-1")

    assert error.value.status_code == 503
    assert error.value.detail["error"] == (
        "discovery_completion_post_write_verification_unavailable"
    )
    assert error.value.detail["interaction_stored"] is True
    assert error.value.detail["completion_stored"] is True
    assert error.value.detail["retryable"] is True


@pytest.mark.asyncio
async def test_phase1_reports_raw_post_write_verification_failure_as_saved(
    monkeypatch,
):
    import career_dna_service.main as main

    async def allow(*_args, **_kwargs):
        return None

    async def persist(**_kwargs):
        return "phase1-event-1"

    async def project(**_kwargs):
        return {"status": "ok", "nodes_written": ["CareerStage"]}

    async def verification_failure(_person_id):
        raise RuntimeError("privacy verification unavailable")

    monkeypatch.setattr(main, "authorize_person", allow)
    monkeypatch.setattr(main, "_ensure_legacy_erasure_reconciliation", allow)
    monkeypatch.setattr(main.episodic_memory, "write_event", persist)
    monkeypatch.setattr(main, "ingest_phase1", project)
    monkeypatch.setattr(main, "_require_active_person", verification_failure)

    with pytest.raises(main.HTTPException) as error:
        await main.ingest_phase1_endpoint(
            main.Phase1Request(
                person_id="person-1",
                career_stage="Growth phase",
                answer_key="career_stage",
                request_id="phase1-post-write",
            )
        )

    assert error.value.status_code == 503
    assert error.value.detail["error"] == (
        "phase1_post_write_verification_unavailable"
    )
    assert error.value.detail["interaction_stored"] is True
    assert error.value.detail["interaction_event_id"] == "phase1-event-1"


@pytest.mark.asyncio
async def test_phase1_graph_failure_preserves_concurrent_erasure(monkeypatch):
    import career_dna_service.main as main

    async def allow(*_args, **_kwargs):
        return None

    async def persist(**_kwargs):
        return "phase1-event-1"

    async def projection_failure(**_kwargs):
        raise RuntimeError("neo4j unavailable")

    async def erased(_person_id):
        raise main.HTTPException(status_code=410, detail="identity erased")

    monkeypatch.setattr(main, "authorize_person", allow)
    monkeypatch.setattr(main, "_ensure_legacy_erasure_reconciliation", allow)
    monkeypatch.setattr(main.episodic_memory, "write_event", persist)
    monkeypatch.setattr(main, "ingest_phase1", projection_failure)
    monkeypatch.setattr(main, "_require_active_person", erased)

    with pytest.raises(main.HTTPException) as error:
        await main.ingest_phase1_endpoint(
            main.Phase1Request(
                person_id="person-1",
                career_stage="Growth phase",
                answer_key="career_stage",
                request_id="phase1-erasure-race",
            )
        )

    assert error.value.status_code == 410
    assert error.value.detail == "identity erased"
