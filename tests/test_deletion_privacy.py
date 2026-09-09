from __future__ import annotations

import os
from pathlib import Path
import uuid

import pytest


pytest.importorskip("apscheduler")

from fastapi import HTTPException

import career_dna_service.cache as career_cache
import career_dna_service.main as main
from career_dna_service.graph import neo4j_client
from career_dna_service.graph.queries import profile as profile_queries


class _Transaction:
    def __init__(self, connection):
        self.connection = connection

    async def __aenter__(self):
        self.connection.events.append("begin")
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        self.connection.events.append("rollback" if exc_type else "commit")


class _PostgresConnection:
    def __init__(self):
        self.events: list[str] = []
        self.executed: list[tuple[str, tuple]] = []
        self.fetched: list[str] = []

    def transaction(self):
        return _Transaction(self)

    async def fetch(self, sql):
        assert "information_schema.columns" in sql
        self.fetched.append(sql)
        return [
            {"table_schema": "private", "table_name": 'quoted"memory'},
            {"table_schema": "private", "table_name": "semantic_memory"},
        ]

    async def fetchval(self, sql, *_args):
        assert "current_schema()" in sql
        return "public"

    async def execute(self, sql, *args):
        self.executed.append((sql, args))

    async def close(self):
        self.events.append("close")


@pytest.mark.asyncio
async def test_startup_propagates_postgres_initialization_failure(monkeypatch):
    calls = []

    monkeypatch.setattr(main, "get_driver", lambda: calls.append("driver"))

    async def initialize_schema():
        calls.append("schema")

    async def fail_postgres():
        calls.append("postgres")
        raise RuntimeError("migration failed")

    monkeypatch.setattr(main, "initialize_schema", initialize_schema)
    monkeypatch.setattr(main, "init_job_tables", fail_postgres)
    monkeypatch.setattr(main, "start_scheduler", lambda: calls.append("scheduler"))

    with pytest.raises(RuntimeError, match="migration failed"):
        await main._startup()

    assert calls == ["driver", "schema", "postgres"]


@pytest.mark.asyncio
async def test_postgres_purge_discovers_and_quotes_every_person_table(monkeypatch):
    import asyncpg

    connection = _PostgresConnection()

    async def connect(_dsn):
        return connection

    monkeypatch.setattr(asyncpg, "connect", connect)
    monkeypatch.setattr(main, "_asyncpg_dsn", lambda: "postgresql://test")

    tables = await main._purge_postgres_person_data("person-1")

    assert tables == ["private.quoted\"memory", "private.semantic_memory"]
    assert connection.events == ["begin", "commit", "begin", "commit", "close"]
    discovery_query = connection.fetched[0]
    assert "c.table_schema = current_schema()" not in discovery_query
    assert "'pg_catalog'" in discovery_query
    assert "CREATE TABLE IF NOT EXISTS privacy_erasure_tombstones" in connection.executed[0][0]
    lock = next(
        item for item in connection.executed
        if "SELECT pg_advisory_xact_lock($1)" in item[0]
    )
    assert "privacy-erasure-semantic:" in lock[0]
    assert lock[1] == (
        main._person_erasure_lock_id("person-1"),
        "person-1",
    )
    marker = next(
        item for item in connection.executed
        if "INSERT INTO privacy_erasure_tombstones" in item[0]
    )
    assert marker[1] == (main._person_erasure_hash("person-1"),)
    assert sum("SELECT pg_advisory_xact_lock($1)" in sql
               for sql, _args in connection.executed) == 2
    deletes = [
        item for item in connection.executed
        if item[0].startswith("DELETE FROM")
    ]
    assert deletes == [
        (
            'DELETE FROM "private"."quoted""memory" WHERE person_id = $1',
            ("person-1",),
        ),
        (
            'DELETE FROM "private"."semantic_memory" WHERE person_id = $1',
            ("person-1",),
        ),
    ]


@pytest.mark.asyncio
async def test_postgres_purge_retains_identity_billing_and_audit_rows(monkeypatch):
    import asyncpg

    connection = _PostgresConnection()

    async def fetch(_sql):
        return [
            {"table_schema": "private", "table_name": "auth_accounts"},
            {"table_schema": "private", "table_name": "person_data"},
            {"table_schema": "public", "table_name": "auth_accounts"},
            {"table_schema": "public", "table_name": "event_log"},
            {"table_schema": "public", "table_name": "semantic_memory"},
            {"table_schema": "public", "table_name": "subscriptions"},
            {
                "table_schema": "public",
                "table_name": "subscription_payment_conflicts",
            },
        ]

    async def connect(_dsn):
        return connection

    connection.fetch = fetch
    monkeypatch.setattr(asyncpg, "connect", connect)
    monkeypatch.setattr(main, "_asyncpg_dsn", lambda: "postgresql://test")

    tables = await main._purge_postgres_person_data("person-1")

    assert tables == [
        "private.auth_accounts",
        "private.person_data",
        "public.semantic_memory",
    ]
    deletes = [
        sql for sql, _args in connection.executed if sql.startswith("DELETE")
    ]
    assert deletes == [
        'DELETE FROM "private"."auth_accounts" WHERE person_id = $1',
        'DELETE FROM "private"."person_data" WHERE person_id = $1',
        'DELETE FROM "public"."semantic_memory" WHERE person_id = $1'
    ]


@pytest.mark.asyncio
async def test_postgres_write_barrier_commits_before_purge_failure(monkeypatch):
    import asyncpg

    connection = _PostgresConnection()

    async def connect(_dsn):
        return connection

    async def fail_fetch(_sql):
        raise RuntimeError("catalog unavailable")

    connection.fetch = fail_fetch
    monkeypatch.setattr(asyncpg, "connect", connect)
    monkeypatch.setattr(main, "_asyncpg_dsn", lambda: "postgresql://test")

    with pytest.raises(RuntimeError, match="catalog unavailable"):
        await main._purge_postgres_person_data("person-1")

    assert connection.events == ["begin", "commit", "begin", "rollback", "close"]
    assert any(
        "INSERT INTO privacy_erasure_tombstones" in sql
        for sql, _args in connection.executed
    )


@pytest.mark.asyncio
async def test_delete_tombstones_before_idempotent_cross_store_cleanup(monkeypatch):
    events = []
    batches = []

    async def run_write(query, params):
        assert params == {"person_id": "person-1"}
        if query == main._TOMBSTONE_PERSON_QUERY:
            events.append("tombstone")
            assert "coalesce(p.deleted_at, datetime())" in query
            assert "SET p =" in query
        else:
            events.append("delete_identity")
            assert query == main._DELETE_PERSON_TOMBSTONE_QUERY
            assert "DETACH DELETE p" in query
        return [{"person_id": "person-1"}]

    async def run_write_batch(statements):
        events.append("graph_cleanup")
        batches.append(statements)
        return []

    async def invalidate(person_id):
        events.append("cache")
        assert person_id == "person-1"

    async def purge_postgres(person_id):
        events.append("postgres")
        assert person_id == "person-1"
        return ["public.semantic_memory", "public.discovered_jobs"]

    monkeypatch.setattr(neo4j_client, "run_write", run_write)
    monkeypatch.setattr(neo4j_client, "run_write_batch", run_write_batch)
    monkeypatch.setattr(career_cache, "erase_person", invalidate)
    monkeypatch.setattr(main, "_purge_postgres_person_data", purge_postgres)

    first = await main.tombstone_person("person-1")
    second = await main.tombstone_person("person-1")

    assert first == second
    assert first["status"] == "deleted"
    assert all(value == "complete" for value in first["persistence"].values())
    assert events == [
        "postgres", "tombstone", "cache", "graph_cleanup", "delete_identity",
        "postgres", "tombstone", "cache", "graph_cleanup", "delete_identity",
    ]
    assert len(batches) == 2
    assert len(batches[0]) == len(main._PERSON_GRAPH_CLEANUP_QUERIES)
    assert all(params == {"person_id": "person-1"} for _, params in batches[0])

    cleanup = "\n".join(query for query, _ in batches[0])
    assert "node:Skill" not in cleanup
    assert "node:Employer" not in cleanup
    assert "node:Institution" not in cleanup
    assert "node:Certification" not in cleanup
    assert "[*1..2]" in cleanup
    assert "OPTIONAL MATCH (p)-[rel]-()" in cleanup


@pytest.mark.asyncio
async def test_delete_reports_postgres_partial_failure(monkeypatch):
    graph_writes = []

    async def run_write(_query, _params):
        graph_writes.append(_query)
        return []

    async def run_write_batch(_statements):
        return []

    async def invalidate(_person_id):
        return None

    async def fail_postgres(_person_id):
        raise RuntimeError("postgres unavailable")

    monkeypatch.setattr(neo4j_client, "run_write", run_write)
    monkeypatch.setattr(neo4j_client, "run_write_batch", run_write_batch)
    monkeypatch.setattr(career_cache, "erase_person", invalidate)
    monkeypatch.setattr(main, "_purge_postgres_person_data", fail_postgres)

    with pytest.raises(HTTPException) as error:
        await main.tombstone_person("person-2")

    assert error.value.status_code == 503
    assert error.value.detail["status"] == "partial"
    assert error.value.detail["retryable"] is True
    assert error.value.detail["persistence"] == {
        "neo4j_tombstone": "complete",
        "neo4j_person_data": "complete",
        "postgres_person_data": "failed",
        "profile_cache": "complete",
        "discovery_sessions": "complete",
        "neo4j_identity": "retained",
    }
    assert error.value.detail["errors"] == [
        {"component": "postgres_person_data", "error_type": "RuntimeError"}
    ]
    assert graph_writes == [main._TOMBSTONE_PERSON_QUERY]


@pytest.mark.asyncio
async def test_delete_reports_final_identity_removal_failure(monkeypatch):
    async def run_write(query, _params):
        if query == main._DELETE_PERSON_TOMBSTONE_QUERY:
            raise RuntimeError("final graph write failed")
        return []

    async def run_write_batch(_statements):
        return []

    async def no_cache(_person_id):
        return None

    async def purge_postgres(_person_id):
        return ["public.semantic_memory"]

    monkeypatch.setattr(neo4j_client, "run_write", run_write)
    monkeypatch.setattr(neo4j_client, "run_write_batch", run_write_batch)
    monkeypatch.setattr(career_cache, "erase_person", no_cache)
    monkeypatch.setattr(main, "_purge_postgres_person_data", purge_postgres)

    with pytest.raises(HTTPException) as error:
        await main.tombstone_person("person-3")

    assert error.value.status_code == 503
    assert error.value.detail["status"] == "partial"
    assert error.value.detail["persistence"]["neo4j_tombstone"] == "complete"
    assert error.value.detail["persistence"]["neo4j_identity"] == "failed"
    assert error.value.detail["errors"] == [
        {"component": "neo4j_identity", "error_type": "RuntimeError"}
    ]


@pytest.mark.asyncio
async def test_compact_profile_does_not_release_cache_after_tombstone_race(monkeypatch):
    graph_results = [[{"is_tombstoned": False}], []]

    async def not_erased(_person_id):
        return None

    async def run_query(_query, _params):
        return graph_results.pop(0)

    async def cached(_person_id):
        return {"person_id": "deleted-person", "roles": [{"title": "Private"}]}

    async def identity_epoch(_person_id):
        return 0

    monkeypatch.setattr(neo4j_client, "run_query", run_query)
    monkeypatch.setattr(career_cache, "get_career_dna", cached)
    monkeypatch.setattr(main, "ensure_person_not_erased", not_erased)
    monkeypatch.setattr(
        main,
        "_active_identity_epoch",
        identity_epoch,
    )

    with pytest.raises(HTTPException) as error:
        await main.get_career_dna_profile("deleted-person")

    assert error.value.status_code == 404
    assert error.value.detail == "Person not found"
    assert graph_results == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "endpoint",
    [main.get_full_profile_endpoint, main.get_narrative],
)
async def test_full_profile_endpoints_return_404_for_tombstones(monkeypatch, endpoint):
    queries = []

    async def not_erased(_person_id):
        return None

    async def active_person(_query, _params):
        return [{"is_tombstoned": False}]

    async def run_query(query, _params):
        queries.append(query)
        return [{"current_resume_fingerprint": None, "is_active": False}]

    monkeypatch.setattr(main, "ensure_person_not_erased", not_erased)
    monkeypatch.setattr(neo4j_client, "run_query", active_person)
    monkeypatch.setattr(profile_queries, "run_query", run_query)

    with pytest.raises(HTTPException) as error:
        await endpoint("deleted-person")

    assert error.value.status_code == 404
    assert error.value.detail == "Person not found"
    assert len(queries) == 1


def _setting(name: str, default: str) -> str:
    if os.environ.get(name):
        return os.environ[name]
    env_path = Path(__file__).resolve().parents[1] / ".env"
    if env_path.exists():
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            if key.strip() == name:
                return value.split(" #", 1)[0].strip() or default
    return default


@pytest.mark.asyncio
async def test_live_deletion_erases_private_data_and_preserves_shared_data(monkeypatch):
    if (
        os.environ.get("RUN_NEO4J_INTEGRATION") != "1"
        or os.environ.get("RUN_POSTGRES_INTEGRATION") != "1"
    ):
        pytest.skip(
            "Set RUN_NEO4J_INTEGRATION=1 and RUN_POSTGRES_INTEGRATION=1 "
            "to run live deletion privacy tests"
        )

    asyncpg = pytest.importorskip("asyncpg")
    suffix = uuid.uuid4().hex
    person_id = f"deletion-person-{suffix}"
    other_person_id = f"deletion-other-{suffix}"
    custom_table = f"deletion_scope_{suffix}"
    private_schema = f"deletion_private_{suffix}"

    neo4j_uri = _setting("NEO4J_URI", "bolt://127.0.0.1:7687")
    if "neo4j:7687" in neo4j_uri:
        neo4j_uri = "bolt://127.0.0.1:7687"
    monkeypatch.setenv("NEO4J_URI", neo4j_uri)
    monkeypatch.setenv("NEO4J_USER", _setting("NEO4J_USER", "neo4j"))
    monkeypatch.setenv("NEO4J_PASSWORD", _setting("NEO4J_PASSWORD", "brainsecret"))
    await neo4j_client.close_driver()

    postgres_dsn = (
        f"postgresql://{_setting('POSTGRES_USER', 'brain')}:"
        f"{_setting('POSTGRES_PASSWORD', 'brainsecret')}@127.0.0.1:"
        f"{_setting('POSTGRES_HOST_PORT', '5435')}/"
        f"{_setting('POSTGRES_DB', 'brain')}"
    )
    monkeypatch.setattr(main, "_asyncpg_dsn", lambda: postgres_dsn)

    async def no_cached_profile(_person_id):
        return None

    async def no_cache_write(*_args):
        return None

    monkeypatch.setattr(career_cache, "get_career_dna", no_cached_profile)
    monkeypatch.setattr(career_cache, "set_career_dna", no_cache_write)
    monkeypatch.setattr(career_cache, "erase_person", no_cache_write)

    ids = {
        "person_id": person_id,
        "other_person_id": other_person_id,
        "private_role_id": f"private-role-{suffix}",
        "private_achievement_id": f"private-achievement-{suffix}",
        "shared_role_id": f"shared-role-{suffix}",
        "shared_achievement_id": f"shared-achievement-{suffix}",
        "skill_id": f"shared-skill-{suffix}",
        "employer_id": f"shared-employer-{suffix}",
        "certification_id": f"shared-certification-{suffix}",
        "source_id": f"resume-source-{suffix}",
        "application_id": f"application-{suffix}",
        "event_id": f"event-{suffix}",
        "proof_id": f"proof-{suffix}",
    }

    postgres = await asyncpg.connect(postgres_dsn)
    try:
        try:
            await neo4j_client.run_query("RETURN 1 AS ok")
            await postgres.fetchval("SELECT 1")
        except Exception as exc:
            pytest.skip(f"Live Neo4j/PostgreSQL services are not reachable: {exc}")

        await neo4j_client.run_write(
            """
            CREATE (p:Person {
              id: $person_id,
              name: 'Private Person',
              email: 'private@example.test',
              phone: '+91-secret',
              embedding: [0.1, 0.2]
            })
            CREATE (other:Person {id: $other_person_id, name: 'Other Person'})
            CREATE (employer:Employer {
              canonical_id: $employer_id,
              name_canonical: 'Shared Employer'
            })
            CREATE (skill:Skill {canonical_id: $skill_id, name: 'Shared Skill'})
            CREATE (cert:Certification {
              id: $certification_id,
              name: 'Shared Certification'
            })
            CREATE (privateRole:Role {
              id: $private_role_id,
              title_canonical: 'Private Role',
              source: 'resume'
            })
            CREATE (privateAchievement:Achievement {
              id: $private_achievement_id,
              description: 'Private achievement'
            })
            CREATE (sharedRole:Role {
              id: $shared_role_id,
              title_canonical: 'Shared Role'
            })
            CREATE (sharedAchievement:Achievement {
              id: $shared_achievement_id,
              description: 'Shared achievement'
            })
            CREATE (source:ResumeSource {
              id: $source_id,
              person_id: $person_id,
              resume_text: 'private resume text'
            })
            CREATE (app:Application {
              id: $application_id,
              person_id: $person_id,
              company: 'Private Application'
            })
            CREATE (event:OutcomeEvent {id: $event_id, notes: 'private notes'})
            CREATE (proof:ProofOfWork {
              id: $proof_id,
              person_id: $person_id,
              description: 'private proof'
            })
            CREATE (orphan:HiddenStrength {
              person_id: $person_id,
              description: 'private orphan'
            })
            CREATE (p)-[:HELD_ROLE {sequence: 1}]->(privateRole)
            CREATE (privateRole)-[:HAS_ACHIEVEMENT]->(privateAchievement)
            CREATE (privateRole)-[:AT_EMPLOYER]->(employer)
            CREATE (p)-[:HELD_ROLE {sequence: 2}]->(sharedRole)
            CREATE (other)-[:HELD_ROLE {sequence: 1}]->(sharedRole)
            CREATE (sharedRole)-[:HAS_ACHIEVEMENT]->(sharedAchievement)
            CREATE (sharedRole)-[:AT_EMPLOYER]->(employer)
            CREATE (p)-[:HAS_SKILL]->(skill)
            CREATE (other)-[:HAS_SKILL]->(skill)
            CREATE (p)-[:HAS_CERTIFICATION]->(cert)
            CREATE (other)-[:HAS_CERTIFICATION]->(cert)
            CREATE (p)-[:HAS_RESUME_SOURCE]->(source)
            CREATE (p)-[:HAS_APPLICATION]->(app)
            CREATE (app)-[:HAS_EVENT]->(event)
            CREATE (p)-[:HAS_PROOF_OF_WORK]->(proof)
            """,
            ids,
        )

        await postgres.execute(
            f'CREATE TABLE "{custom_table}" (person_id TEXT NOT NULL, payload TEXT)'
        )
        await postgres.execute(f'CREATE SCHEMA "{private_schema}"')
        await postgres.execute(
            f'CREATE TABLE "{private_schema}"."person_data" '
            "(person_id TEXT NOT NULL, payload TEXT)"
        )
        await postgres.execute(
            """
            INSERT INTO event_log
              (person_id, operation, target_type, target_id, source)
            VALUES ($1, 'property_update', 'Person', $1, 'privacy-test')
            """,
            person_id,
        )
        await postgres.execute(
            """
            INSERT INTO episodic_memory (person_id, turn_type, content)
            VALUES ($1, 'conversation_turn', '{}'::jsonb)
            """,
            person_id,
        )
        await postgres.execute(
            """
            INSERT INTO semantic_memory
              (person_id, fact_type, fact_key, fact_value)
            VALUES ($1, 'privacy', 'target', '"private"'::jsonb)
            """,
            person_id,
        )
        await postgres.execute(
            """
            INSERT INTO semantic_memory
              (person_id, fact_type, fact_key, fact_value)
            VALUES ($1, 'privacy', 'other', '"retained"'::jsonb)
            """,
            other_person_id,
        )
        await postgres.execute(
            """
            INSERT INTO behavioral_memory
              (person_id, attribute_key, attribute_value, confidence)
            VALUES ($1, 'privacy', '"private"'::jsonb, 1.0)
            """,
            person_id,
        )
        await postgres.execute(
            """
            INSERT INTO consent_records (person_id, purpose, granted)
            VALUES ($1, 'privacy-test', true)
            """,
            person_id,
        )
        await postgres.execute(
            """
            INSERT INTO discovered_jobs (person_id, job_key, title)
            VALUES ($1, $2, 'Private Job')
            """,
            person_id,
            f"job-{suffix}",
        )
        await postgres.execute(
            f'INSERT INTO "{custom_table}" (person_id, payload) VALUES ($1, $2)',
            person_id,
            "private",
        )
        await postgres.execute(
            f'INSERT INTO "{custom_table}" (person_id, payload) VALUES ($1, $2)',
            other_person_id,
            "retained",
        )
        await postgres.execute(
            f'INSERT INTO "{private_schema}"."person_data" '
            "(person_id, payload) VALUES ($1, $2)",
            person_id,
            "private-cross-schema",
        )
        await postgres.execute(
            f'INSERT INTO "{private_schema}"."person_data" '
            "(person_id, payload) VALUES ($1, $2)",
            other_person_id,
            "retained-cross-schema",
        )

        before = await main.get_career_dna_profile(person_id)
        assert before["person_id"] == person_id

        first = await main.tombstone_person(person_id)
        second = await main.tombstone_person(person_id)
        assert first["status"] == second["status"] == "deleted"

        with pytest.raises(HTTPException) as compact_error:
            await main.get_career_dna_profile(person_id)
        assert compact_error.value.status_code == 410

        with pytest.raises(HTTPException) as full_error:
            await main.get_full_profile_endpoint(person_id)
        assert full_error.value.status_code == 410

        person_count = await neo4j_client.run_query(
            "MATCH (p:Person {id: $person_id}) RETURN count(p) AS count",
            {"person_id": person_id},
        )
        assert person_count[0]["count"] == 0

        private_count = await neo4j_client.run_query(
            """
            MATCH (node)
            WHERE node.person_id = $person_id
               OR node.id IN $private_ids
            RETURN count(node) AS count
            """,
            {
                "person_id": person_id,
                "private_ids": [
                    ids["private_role_id"],
                    ids["private_achievement_id"],
                    ids["source_id"],
                    ids["application_id"],
                    ids["event_id"],
                    ids["proof_id"],
                ],
            },
        )
        assert private_count[0]["count"] == 0

        shared = await neo4j_client.run_query(
            """
            MATCH (other:Person {id: $other_person_id})-[:HELD_ROLE]->
                  (role:Role {id: $shared_role_id})-[:HAS_ACHIEVEMENT]->
                  (achievement:Achievement {id: $shared_achievement_id})
            MATCH (other)-[:HAS_SKILL]->(skill:Skill {canonical_id: $skill_id})
            MATCH (role)-[:AT_EMPLOYER]->
                  (employer:Employer {canonical_id: $employer_id})
            MATCH (other)-[:HAS_CERTIFICATION]->
                  (cert:Certification {id: $certification_id})
            RETURN count(*) AS count
            """,
            ids,
        )
        assert shared[0]["count"] == 1

        assert await postgres.fetchval(
            "SELECT count(*) FROM event_log WHERE person_id = $1",
            person_id,
        ) == 1

        for table in (
            "episodic_memory",
            "semantic_memory",
            "behavioral_memory",
            "consent_records",
            "discovered_jobs",
            custom_table,
        ):
            assert await postgres.fetchval(
                f'SELECT count(*) FROM "{table}" WHERE person_id = $1',
                person_id,
            ) == 0
        assert await postgres.fetchval(
            "SELECT count(*) FROM semantic_memory WHERE person_id = $1",
            other_person_id,
        ) == 1
        assert await postgres.fetchval(
            f'SELECT count(*) FROM "{custom_table}" WHERE person_id = $1',
            other_person_id,
        ) == 1
        assert await postgres.fetchval(
            f'SELECT count(*) FROM "{private_schema}"."person_data" '
            "WHERE person_id = $1",
            person_id,
        ) == 0
        assert await postgres.fetchval(
            f'SELECT count(*) FROM "{private_schema}"."person_data" '
            "WHERE person_id = $1",
            other_person_id,
        ) == 1
    finally:
        try:
            await neo4j_client.run_write(
                """
                MATCH (node)
                WHERE (node:Person AND node.id IN [$person_id, $other_person_id])
                   OR node.id IN $node_ids
                   OR node.canonical_id IN [$skill_id, $employer_id]
                   OR node.person_id IN [$person_id, $other_person_id]
                DETACH DELETE node
                """,
                {
                    **ids,
                    "node_ids": [
                        ids["private_role_id"],
                        ids["private_achievement_id"],
                        ids["shared_role_id"],
                        ids["shared_achievement_id"],
                        ids["certification_id"],
                        ids["source_id"],
                        ids["application_id"],
                        ids["event_id"],
                        ids["proof_id"],
                    ],
                },
            )
        finally:
            await neo4j_client.close_driver()
        for scoped_id in (person_id, other_person_id):
            for table in (
                "event_log",
                "episodic_memory",
                "semantic_memory",
                "behavioral_memory",
                "consent_records",
                "discovered_jobs",
            ):
                await postgres.execute(
                    f'DELETE FROM "{table}" WHERE person_id = $1',
                    scoped_id,
                )
        await postgres.execute(f'DROP TABLE IF EXISTS "{custom_table}"')
        await postgres.execute(f'DROP SCHEMA IF EXISTS "{private_schema}" CASCADE')
        await postgres.close()
