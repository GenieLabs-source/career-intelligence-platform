from __future__ import annotations

import os
from pathlib import Path

import pytest
import yaml

import career_dna_service.graph.neo4j_client as neo4j_client


ROOT = Path(__file__).resolve().parents[1]


def _schema_names(statements: list[str], object_type: str) -> set[str]:
    names = set()
    for statement in statements:
        if object_type not in statement.upper():
            continue
        match = neo4j_client._SCHEMA_NAME_PATTERN.search(statement)
        assert match is not None
        names.add(match.group(1))
    return names


def test_checked_in_schema_covers_resume_owned_nodes_and_is_idempotent():
    statements = neo4j_client.load_schema_statements(
        ROOT / "infra" / "neo4j" / "init.cypher"
    )
    constraints = _schema_names(statements, "CONSTRAINT")

    assert {
        "person_id",
        "role_id",
        "degree_id",
        "achievement_id",
        "certification_id",
        "additional_evidence_id",
        "resume_source_id",
        "institution_canonical_id",
    }.issubset(constraints)
    assert all("IF NOT EXISTS" in statement.upper() for statement in statements)


def test_schema_uses_configured_vector_dimensions(monkeypatch):
    monkeypatch.setenv("NEO4J_VECTOR_DIMENSIONS", "3072")

    statements = neo4j_client.load_schema_statements(
        ROOT / "infra" / "neo4j" / "init.cypher"
    )
    vector_statements = [
        statement for statement in statements if "CREATE VECTOR INDEX" in statement
    ]

    assert len(vector_statements) == 3
    assert all("`vector.dimensions`: 3072" in item for item in vector_statements)
    assert all("{{" not in item for item in statements)


@pytest.mark.asyncio
async def test_initialize_schema_applies_and_verifies_every_statement(monkeypatch):
    statements = neo4j_client.load_schema_statements(
        ROOT / "infra" / "neo4j" / "init.cypher"
    )
    constraints = _schema_names(statements, "CONSTRAINT")
    indexes = _schema_names(statements, "INDEX")
    applied = []

    async def fake_apply(statement: str) -> None:
        applied.append(statement)

    async def fake_query(query: str, parameters=None):
        names = constraints if "SHOW CONSTRAINTS" in query else indexes
        return [{"name": name, "state": "ONLINE"} for name in names]

    monkeypatch.setattr(neo4j_client, "_run_schema_statement", fake_apply)
    monkeypatch.setattr(neo4j_client, "run_query", fake_query)

    first = await neo4j_client.initialize_schema(
        ROOT / "infra" / "neo4j" / "init.cypher"
    )
    second = await neo4j_client.initialize_schema(
        ROOT / "infra" / "neo4j" / "init.cypher"
    )

    assert len(applied) == (len(statements) + 1) * 2
    assert applied[len(statements)] == "CALL db.awaitIndexes(60)"
    assert applied[-1] == "CALL db.awaitIndexes(60)"
    assert first == second == {
        "constraints": sorted(constraints),
        "indexes": sorted(indexes),
    }


@pytest.mark.asyncio
async def test_initialize_schema_fails_when_verification_is_incomplete(monkeypatch):
    async def fake_apply(statement: str) -> None:
        return None

    async def no_schema(query: str, parameters=None):
        return []

    monkeypatch.setattr(neo4j_client, "_run_schema_statement", fake_apply)
    monkeypatch.setattr(neo4j_client, "run_query", no_schema)

    with pytest.raises(RuntimeError, match="schema verification failed"):
        await neo4j_client.initialize_schema(
            ROOT / "infra" / "neo4j" / "init.cypher"
        )


@pytest.mark.asyncio
async def test_initialize_schema_recreates_incompatible_vector_indexes(monkeypatch):
    applied = []

    async def fake_apply(statement: str) -> None:
        applied.append(statement)

    async def fake_query(query: str, parameters=None):
        if "WHERE name = $name" in query:
            return [{
                "name": parameters["name"],
                "type": "VECTOR",
                "options": {"indexConfig": {"vector.dimensions": 1536}},
            }]
        if "SHOW CONSTRAINTS" in query:
            statements = neo4j_client.load_schema_statements(
                ROOT / "infra" / "neo4j" / "init.cypher",
                vector_dimensions=3072,
            )
            return [
                {"name": name, "state": "ONLINE"}
                for name in _schema_names(statements, "CONSTRAINT")
            ]
        statements = neo4j_client.load_schema_statements(
            ROOT / "infra" / "neo4j" / "init.cypher",
            vector_dimensions=3072,
        )
        return [
            {"name": name, "state": "ONLINE"}
            for name in _schema_names(statements, "INDEX")
        ]

    monkeypatch.setenv("NEO4J_VECTOR_DIMENSIONS", "3072")
    monkeypatch.setattr(neo4j_client, "_run_schema_statement", fake_apply)
    monkeypatch.setattr(neo4j_client, "run_query", fake_query)

    await neo4j_client.initialize_schema(
        ROOT / "infra" / "neo4j" / "init.cypher"
    )

    drops = [statement for statement in applied if statement.startswith("DROP INDEX")]
    assert drops == [
        "DROP INDEX person_embedding IF EXISTS",
        "DROP INDEX role_embedding IF EXISTS",
        "DROP INDEX skill_embedding IF EXISTS",
    ]
    creates = [
        statement for statement in applied if "CREATE VECTOR INDEX" in statement
    ]
    assert all("`vector.dimensions`: 3072" in item for item in creates)


def test_career_image_bundles_schema_for_service_startup():
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    neo4j_volumes = compose["services"]["neo4j"]["volumes"]
    career_service = compose["services"]["career_dna_service"]
    dockerfile = (ROOT / "career_dna_service/Dockerfile").read_text(encoding="utf-8")

    assert "./infra/neo4j:/docker-entrypoint-initdb.d" not in neo4j_volumes
    assert "volumes" not in career_service
    assert "COPY infra/neo4j/init.cypher infra/neo4j/init.cypher" in dockerfile
    assert career_service["environment"]["NEO4J_SCHEMA_PATH"] == (
        "/app/infra/neo4j/init.cypher"
    )


@pytest.mark.asyncio
async def test_career_service_startup_applies_schema_before_optional_services(monkeypatch):
    pytest.importorskip("apscheduler")
    import career_dna_service.main as main

    calls = []

    def fake_get_driver():
        calls.append("driver")

    async def fake_initialize_schema():
        calls.append("schema")

    async def fake_init_job_tables():
        calls.append("postgres")

    async def fake_reconcile_erasure():
        calls.append("erasure_reconciliation")

    def fake_start_scheduler():
        calls.append("scheduler")

    monkeypatch.setattr(main, "get_driver", fake_get_driver)
    monkeypatch.setattr(main, "initialize_schema", fake_initialize_schema)
    monkeypatch.setattr(main, "init_job_tables", fake_init_job_tables)
    monkeypatch.setattr(
        main,
        "_ensure_legacy_erasure_reconciliation",
        fake_reconcile_erasure,
    )
    monkeypatch.setattr(main, "start_scheduler", fake_start_scheduler)

    await main._startup()

    assert calls == [
        "driver",
        "schema",
        "postgres",
        "erasure_reconciliation",
        "scheduler",
    ]


@pytest.mark.asyncio
async def test_schema_initialization_against_live_neo4j_is_repeatable():
    if os.environ.get("RUN_NEO4J_INTEGRATION_TESTS") != "1":
        pytest.skip("Set RUN_NEO4J_INTEGRATION_TESTS=1 to verify live Neo4j schema")

    try:
        first = await neo4j_client.initialize_schema()
        second = await neo4j_client.initialize_schema()
        constraint_rows = await neo4j_client.run_query(
            "SHOW CONSTRAINTS YIELD name RETURN name"
        )
        index_rows = await neo4j_client.run_query("SHOW INDEXES YIELD name RETURN name")
    finally:
        await neo4j_client.close_driver()

    assert first == second
    assert set(first["constraints"]).issubset(
        {row["name"] for row in constraint_rows}
    )
    assert set(first["indexes"]).issubset({row["name"] for row in index_rows})
