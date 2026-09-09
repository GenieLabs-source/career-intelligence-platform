from pathlib import Path

import pytest

import brain_api.main as brain_main
from brain_api.cache import redis_cache


ROOT = Path(__file__).resolve().parents[1]
CORE_MEMORY_TABLES = {
    "behavioral_memory",
    "consent_records",
    "episodic_memory",
    "event_log",
    "semantic_memory",
}
EPISODIC_COLUMNS = {
    "content",
    "id",
    "occurred_at",
    "person_id",
    "session_id",
    "source",
    "surface",
    "trace_id",
    "turn_type",
}


def test_readiness_requires_the_identity_epoch_migration():
    assert "privacy_identity_epochs" in brain_main._REQUIRED_POSTGRES_TABLES


def test_core_memory_tables_have_a_forward_only_production_migration():
    migration = (
        ROOT
        / "infra"
        / "postgres"
        / "migrations"
        / "013_core_memory_schema.sql"
    ).read_text(encoding="utf-8")
    init_schema = (ROOT / "infra" / "postgres" / "init.sql").read_text(
        encoding="utf-8"
    )

    for table in CORE_MEMORY_TABLES:
        statement = f"CREATE TABLE IF NOT EXISTS {table} ("
        assert statement in init_schema
        assert statement in migration

    for column in EPISODIC_COLUMNS:
        assert column in migration

    assert "CREATE INDEX IF NOT EXISTS episodic_person_idx" in migration
    assert "CREATE INDEX IF NOT EXISTS episodic_session_idx" in migration


class _ReadinessConnection:
    def __init__(self, *, schema_ready: bool):
        self.schema_ready = schema_ready
        self.closed = False
        self.schema_checks = 0

    async def fetchval(self, query, *args):
        if query == "SELECT 1":
            return 1
        self.schema_checks += 1
        assert "information_schema.tables" in query
        assert "information_schema.columns" in query
        assert "privacy_tombstone_reactivation_protocol" in query
        assert "require_privacy_reactivation_protocol" in query
        readiness_tables = CORE_MEMORY_TABLES | {"privacy_identity_epochs"}
        assert set(args[0]) == readiness_tables
        assert args[1] == len(readiness_tables)
        assert set(args[2]) == EPISODIC_COLUMNS
        assert args[3] == len(EPISODIC_COLUMNS)
        return self.schema_ready

    async def close(self):
        self.closed = True


class _ReadyRedis:
    async def ping(self):
        return True


@pytest.mark.asyncio
@pytest.mark.parametrize("schema_ready", [False, True])
async def test_runtime_readiness_reports_postgres_schema_separately(
    monkeypatch,
    schema_ready,
):
    connection = _ReadinessConnection(schema_ready=schema_ready)

    async def connect(_dsn):
        return connection

    monkeypatch.setattr(brain_main, "_asyncpg_dsn", lambda: "postgresql://test")
    monkeypatch.setattr(brain_main.asyncpg, "connect", connect)
    monkeypatch.setattr(redis_cache, "_get_redis", lambda: _ReadyRedis())

    result = await brain_main._runtime_dependency_readiness()

    assert result == {
        "postgres": True,
        "postgres_schema": schema_ready,
        "redis": True,
    }
    assert connection.schema_checks == 1
    assert connection.closed is True
