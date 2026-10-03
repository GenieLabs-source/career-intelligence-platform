from __future__ import annotations

import os
import uuid

import pytest

from memory import semantic


class _Transaction:
    def __init__(self, connection):
        self.connection = connection

    async def __aenter__(self):
        self.connection.events.append("begin")
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        self.connection.events.append("rollback" if exc_type else "commit")


class _Connection:
    def __init__(self, *, fail_batch: bool = False):
        self.events = []
        self.executed = []
        self.batch = []
        self.fail_batch = fail_batch

    def transaction(self):
        return _Transaction(self)

    async def execute(self, sql, *args):
        self.executed.append((sql, args))

    async def executemany(self, sql, records):
        self.batch = list(records)
        if self.fail_batch:
            raise RuntimeError("batch failed")

    async def close(self):
        self.events.append("close")


@pytest.mark.asyncio
async def test_ingestion_guard_rejects_a_superseded_identity_epoch(monkeypatch):
    connection = _Connection()
    values = iter((False, 4))

    async def fetchval(_sql, *_args):
        return next(values)

    connection.fetchval = fetchval

    async def connect():
        return connection

    monkeypatch.setattr(semantic, "_conn", connect)

    with pytest.raises(semantic.PersonIdentitySupersededError):
        async with semantic.person_ingestion_guard(
            "person-1",
            expected_identity_epoch=3,
        ):
            raise AssertionError("superseded operation must not enter the guard")

    assert connection.events == ["begin", "rollback", "close"]


@pytest.mark.asyncio
async def test_upsert_many_replaces_one_source_in_a_single_transaction(monkeypatch):
    connection = _Connection()

    async def connect():
        return connection

    monkeypatch.setattr(semantic, "_conn", connect)
    await semantic.upsert_many(
        "person-1",
        [
            {"fact_type": "skills", "fact_key": "python", "fact_value": "Python"},
            {
                "fact_type": "career_intent",
                "fact_key": "current_title",
                "fact_value": "Backend Engineer",
                "confidence": 0.95,
            },
        ],
        source="resume_pipeline",
        replace_source=True,
    )

    assert connection.events == ["begin", "commit", "close"]
    assert "DELETE FROM semantic_memory" in connection.executed[0][0]
    assert connection.executed[0][1] == ("person-1", "resume_pipeline")
    assert len(connection.batch) == 2
    assert connection.batch[0][0:3] == ("person-1", "skills", "python")
    assert "THEN EXCLUDED.source" in semantic._UPSERT_FACT_SQL
    assert "ELSE semantic_memory.source" in semantic._UPSERT_FACT_SQL


@pytest.mark.asyncio
async def test_upsert_many_rolls_back_the_source_replacement_on_batch_failure(monkeypatch):
    connection = _Connection(fail_batch=True)

    async def connect():
        return connection

    monkeypatch.setattr(semantic, "_conn", connect)
    with pytest.raises(RuntimeError, match="batch failed"):
        await semantic.upsert_many(
            "person-2",
            [{"fact_type": "skills", "fact_key": "go", "fact_value": "Go"}],
            source="resume_pipeline",
            replace_source=True,
        )

    assert connection.events == ["begin", "rollback", "close"]


@pytest.mark.asyncio
async def test_live_postgres_replaces_resume_facts_without_leaving_old_skills(monkeypatch):
    if os.environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("Set RUN_POSTGRES_INTEGRATION=1 to run live PostgreSQL memory tests")

    person_id = f"semantic-integration-{uuid.uuid4().hex}"
    host = os.environ.get("POSTGRES_HOST", "127.0.0.1")
    port = os.environ.get("POSTGRES_HOST_PORT", os.environ.get("POSTGRES_PORT", "5435"))
    user = os.environ.get("POSTGRES_USER", "brain")
    password = os.environ.get("POSTGRES_PASSWORD", "brainsecret")
    database = os.environ.get("POSTGRES_DB", "brain")
    monkeypatch.setattr(
        semantic,
        "_DSN",
        f"postgresql://{user}:{password}@{host}:{port}/{database}",
    )

    try:
        await semantic.upsert_many(
            person_id,
            [
                {"fact_type": "skills", "fact_key": "python", "fact_value": "Python"},
                {"fact_type": "skills", "fact_key": "redis", "fact_value": "Redis"},
            ],
            source="resume_pipeline",
            replace_source=True,
        )
        await semantic.upsert_many(
            person_id,
            [{"fact_type": "skills", "fact_key": "go", "fact_value": "Go"}],
            source="resume_pipeline",
            replace_source=True,
        )

        facts = await semantic.get_facts(person_id, "skills")
        assert [(fact["fact_key"], fact["fact_value"]) for fact in facts] == [("go", "Go")]
    finally:
        connection = await semantic._conn()
        try:
            await connection.execute(
                "DELETE FROM semantic_memory WHERE person_id = $1",
                person_id,
            )
        finally:
            await connection.close()


@pytest.mark.asyncio
async def test_the_fallback_schema_statements_run_once_per_process(monkeypatch):
    """The resume status poll opens a connection every few seconds per person
    waiting; each used to repeat two CREATE TABLE IF NOT EXISTS first."""
    executed: list[str] = []
    closed: list[str] = []
    fail_next = [True]

    class Connection:
        async def execute(self, sql, *_args):
            if fail_next[0]:
                fail_next[0] = False
                raise OSError("connection reset during schema check")
            executed.append(sql)

        async def close(self):
            closed.append("close")

    async def connect(_dsn):
        return Connection()

    monkeypatch.setattr(semantic.asyncpg, "connect", connect)
    monkeypatch.setattr(semantic, "_schema_ensured", False)

    with pytest.raises(OSError):
        await semantic._conn()
    assert closed == ["close"]  # a failed check closes its connection...
    await semantic._conn()  # ...and the next connection checks again
    await semantic._conn()
    await semantic._conn()

    assert executed == [
        semantic._CREATE_ERASURE_TOMBSTONES_SQL,
        semantic._CREATE_IDENTITY_EPOCHS_SQL,
    ]
