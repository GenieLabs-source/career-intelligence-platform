from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from ai_gateway import EmbeddingBatchResult, EmbeddingResult
import career_dna_service.embeddings as embeddings
import career_dna_service.main as career_main


@pytest.mark.asyncio
async def test_embedding_wrapper_logs_provider_usage_and_cost(monkeypatch, caplog):
    observed = {}

    monkeypatch.setattr(
        embeddings._embedding_gateway,
        "is_configured",
        lambda: True,
    )

    async def fake_embed(text: str):
        observed["text"] = text
        return EmbeddingResult(
            vector=[0.1, 0.2],
            provider="openai_compatible",
            model="portable-embedding",
            input_tokens=42,
            cost_usd=0.000168,
            metadata={"retry_count": 1, "usage_source": "provider"},
        )

    monkeypatch.setattr(
        embeddings._embedding_gateway,
        "embed_with_metadata",
        fake_embed,
    )
    late_evidence = "x" * 9000 + "late-misc-evidence"

    with caplog.at_level(logging.INFO, logger="career_dna.embeddings"):
        vector = await embeddings.embed_text(late_evidence)

    assert vector == [0.1, 0.2]
    assert observed["text"].endswith("late-misc-evidence")
    assert "provider=openai_compatible" in caplog.text
    assert "model=portable-embedding" in caplog.text
    assert "input_tokens=42" in caplog.text
    assert "cost_usd=0.00016800" in caplog.text
    assert "retry_count=1" in caplog.text


@pytest.mark.asyncio
async def test_embedding_wrapper_logs_failure_without_fabricating_vector(
    monkeypatch,
    caplog,
):
    monkeypatch.setattr(
        embeddings._embedding_gateway,
        "is_configured",
        lambda: True,
    )

    async def fail(_text: str):
        raise RuntimeError("provider unavailable")

    monkeypatch.setattr(
        embeddings._embedding_gateway,
        "embed_with_metadata",
        fail,
    )

    with caplog.at_level(logging.WARNING, logger="career_dna.embeddings"):
        assert await embeddings.embed_text("career") is None

    assert "provider unavailable" in caplog.text


def test_resume_usage_total_includes_embedding_tokens_and_cost():
    result = career_main._include_embedding_usage(
        {
            "tokens_used": 30,
            "estimated_cost_usd": 0.0003,
            "ai_usage": {
                "total": {
                    "input_tokens": 20,
                    "output_tokens": 10,
                    "total_tokens": 30,
                    "estimated_cost_usd": 0.0003,
                }
            },
        },
        {
            "status": "ok",
            "input_tokens": 40,
            "cost_usd": 0.0002,
            "usage_source": "provider",
        },
    )

    assert result["tokens_used"] == 70
    assert result["estimated_cost_usd"] == pytest.approx(0.0005)
    assert result["ai_usage"]["generation_total"]["total_tokens"] == 30
    assert result["ai_usage"]["total"] == {
        "input_tokens": 60,
        "output_tokens": 10,
        "total_tokens": 70,
        "estimated_cost_usd": 0.0005,
        "cost_complete": True,
    }


def test_resume_usage_never_underreports_unknown_embedding_spend():
    result = career_main._include_embedding_usage(
        {
            "tokens_used": 30,
            "estimated_cost_usd": 0.0003,
            "ai_usage": {
                "total": {
                    "input_tokens": 20,
                    "output_tokens": 10,
                    "total_tokens": 30,
                    "estimated_cost_usd": 0.0003,
                }
            },
        },
        {
            "status": "failed",
            "input_tokens": None,
            "cost_usd": None,
            "usage_source": "unavailable",
        },
    )

    assert result["tokens_used"] is None
    assert result["estimated_cost_usd"] is None
    assert result["ai_usage"]["total"]["cost_complete"] is False
    assert result["ai_usage"]["generation_total"]["estimated_cost_usd"] == 0.0003


class _RecordingBatchGateway:
    def __init__(self, result: EmbeddingBatchResult | None):
        self.config = SimpleNamespace(
            embedding_provider="recording",
            embedding_model="batch-model",
        )
        self.result = result
        self.calls: list[list[str]] = []

    def is_configured(self) -> bool:
        return self.result is not None

    async def embed_batch_with_metadata(
        self,
        texts: list[str],
    ) -> EmbeddingBatchResult:
        self.calls.append(texts)
        assert self.result is not None
        return self.result


@pytest.mark.asyncio
async def test_profile_embedding_batch_aggregates_one_call_and_all_items(monkeypatch):
    gateway = _RecordingBatchGateway(EmbeddingBatchResult(
        vectors=[[0.1, 0.2], [0.2, 0.3], [0.3, 0.4], [0.4, 0.5]],
        provider="metered",
        model="batch-model",
        input_tokens=125,
        cost_usd=0.0005,
        metadata={"usage_source": "provider", "call_count": 1},
    ))
    writes: list[tuple[str, dict]] = []

    async def fake_write(query: str, parameters: dict):
        writes.append((query, parameters))
        return [{"id": parameters["id"]}]

    monkeypatch.setattr(embeddings, "_embedding_gateway", gateway)
    monkeypatch.setattr(embeddings, "run_write", fake_write)

    result = await embeddings.embed_profile_batch(
        "person-1",
        "Career summary",
        [
            {"id": "role-1", "canonical": "Platform Engineer"},
            {"id": "role-2", "title": "Software Engineer"},
        ],
        [{"id": "skill-1", "name": "Python"}],
    )

    assert gateway.calls == [[
        "Career summary",
        "Platform Engineer",
        "Software Engineer",
        "Python",
    ]]
    assert len(writes) == 4
    assert result == {
        "status": "ok",
        "provider": "metered",
        "model": "batch-model",
        "input_tokens": 125,
        "cost_usd": 0.0005,
        "usage_source": "provider",
        "call_count": 1,
        "item_count": 4,
        "success_count": 4,
        "failure_count": 0,
        "items": [
            {
                "item_type": "person",
                "item_id": "person-1",
                "success": True,
                "failure": None,
            },
            {
                "item_type": "role",
                "item_id": "role-1",
                "success": True,
                "failure": None,
            },
            {
                "item_type": "role",
                "item_id": "role-2",
                "success": True,
                "failure": None,
            },
            {
                "item_type": "skill",
                "item_id": "skill-1",
                "success": True,
                "failure": None,
            },
        ],
    }
    json.dumps(result)


@pytest.mark.asyncio
async def test_older_embedding_batch_cannot_overwrite_newer_resume_snapshot(
    monkeypatch,
):
    state = {"resume_fingerprint": "old-fingerprint", "upload_order": 1}
    stored_vector: list[float] | None = None
    old_provider_started = asyncio.Event()
    release_old_provider = asyncio.Event()

    class BarrierGateway:
        config = SimpleNamespace(
            embedding_provider="recording",
            embedding_model="barrier-model",
        )

        def is_configured(self) -> bool:
            return True

        async def embed_batch_with_metadata(
            self,
            texts: list[str],
        ) -> EmbeddingBatchResult:
            if texts == ["Old career summary"]:
                old_provider_started.set()
                await release_old_provider.wait()
                vector = [1.0, 1.0]
            else:
                assert texts == ["New career summary"]
                vector = [2.0, 2.0]
            return EmbeddingBatchResult(
                vectors=[vector],
                provider="recording",
                model="barrier-model",
                input_tokens=10,
                cost_usd=0.0001,
                metadata={"usage_source": "provider", "call_count": 1},
            )

    def matches_current_snapshot(parameters: dict) -> bool:
        return (
            parameters["resume_fingerprint"] == state["resume_fingerprint"]
            and parameters["upload_order"] == state["upload_order"]
        )

    async def fake_query(_query: str, parameters: dict):
        return [{"is_current": True}] if matches_current_snapshot(parameters) else []

    async def fake_write(_query: str, parameters: dict):
        nonlocal stored_vector
        if not matches_current_snapshot(parameters):
            return []
        stored_vector = parameters["vec"]
        return [{"id": parameters["id"]}]

    guard_lock = asyncio.Lock()

    @asynccontextmanager
    async def fake_person_guard(_person_id: str):
        async with guard_lock:
            yield

    monkeypatch.setattr(embeddings, "_embedding_gateway", BarrierGateway())
    monkeypatch.setattr(embeddings, "run_query", fake_query)
    monkeypatch.setattr(embeddings, "run_write", fake_write)
    monkeypatch.setattr(
        embeddings.semantic_memory,
        "person_ingestion_guard",
        fake_person_guard,
    )

    old_task = asyncio.create_task(embeddings.embed_profile_batch(
        "person-1",
        "Old career summary",
        [],
        [],
        expected_resume_fingerprint="old-fingerprint",
        expected_upload_order=1,
    ))
    await asyncio.wait_for(old_provider_started.wait(), timeout=1)

    state.update(resume_fingerprint="new-fingerprint", upload_order=2)
    new_result = await embeddings.embed_profile_batch(
        "person-1",
        "New career summary",
        [],
        [],
        expected_resume_fingerprint="new-fingerprint",
        expected_upload_order=2,
    )
    release_old_provider.set()
    old_result = await old_task

    assert new_result["status"] == "ok"
    assert stored_vector == [2.0, 2.0]
    assert old_result["status"] == "failed"
    assert old_result["items"][0]["failure"] == {
        "stage": "snapshot",
        "code": "snapshot_superseded",
    }


@pytest.mark.asyncio
async def test_embedding_batch_rejects_same_snapshot_from_old_identity_epoch(
    monkeypatch,
):
    """Fingerprint/order reuse after reactivation must not admit an old worker."""
    current_epoch = 7
    writes: list[dict] = []

    class ReactivatingGateway:
        config = SimpleNamespace(
            embedding_provider="recording",
            embedding_model="epoch-model",
        )

        def is_configured(self) -> bool:
            return True

        async def embed_batch_with_metadata(
            self,
            _texts: list[str],
        ) -> EmbeddingBatchResult:
            nonlocal current_epoch
            # Delete and fresh-login reactivation happened while the old
            # provider request was in flight. The new graph happens to reuse
            # the same first-upload fingerprint/order tuple.
            current_epoch = 8
            return EmbeddingBatchResult(
                vectors=[[1.0, 1.0]],
                provider="recording",
                model="epoch-model",
                input_tokens=10,
                cost_usd=0.0001,
                metadata={"usage_source": "provider", "call_count": 1},
            )

    @asynccontextmanager
    async def identity_guard(_person_id, *, expected_identity_epoch=None):
        if expected_identity_epoch != current_epoch:
            raise embeddings.semantic_memory.PersonIdentitySupersededError(
                "identity epoch advanced"
            )
        yield current_epoch

    async def same_snapshot(_query: str, _parameters: dict):
        return [{"is_current": True}]

    async def record_write(_query: str, parameters: dict):
        writes.append(parameters)
        return [{"id": parameters["id"]}]

    monkeypatch.setattr(embeddings, "_embedding_gateway", ReactivatingGateway())
    monkeypatch.setattr(embeddings, "run_query", same_snapshot)
    monkeypatch.setattr(embeddings, "run_write", record_write)
    monkeypatch.setattr(
        embeddings.semantic_memory,
        "person_ingestion_guard",
        identity_guard,
    )

    result = await embeddings.embed_profile_batch(
        "person-1",
        "Old career summary",
        [],
        [],
        expected_resume_fingerprint="same-fingerprint",
        expected_upload_order=1,
        expected_identity_epoch=7,
    )

    assert writes == []
    assert result["status"] == "failed"
    assert result["items"][0]["failure"] == {
        "stage": "snapshot",
        "code": "snapshot_superseded",
    }


@pytest.mark.asyncio
async def test_live_old_role_embedding_cannot_cross_replacement_commit(monkeypatch):
    if os.environ.get("RUN_NEO4J_INTEGRATION_TESTS") != "1":
        pytest.skip("Set RUN_NEO4J_INTEGRATION_TESTS=1 to run the live lock test")

    from neo4j import AsyncGraphDatabase

    from career_dna_service.graph.neo4j_client import close_driver

    person_id = f"embedding-race-{uuid.uuid4().hex}"
    role_id = f"embedding-role-{uuid.uuid4().hex}"
    provider_completed = asyncio.Event()
    embedding_guard_attempted = asyncio.Event()
    replacement_holds_role_lock = asyncio.Event()
    finish_replacement = asyncio.Event()
    replacement_task = None
    embedding_task = None
    driver = AsyncGraphDatabase.driver(
        os.environ["NEO4J_URI"],
        auth=(os.environ["NEO4J_USER"], os.environ["NEO4J_PASSWORD"]),
    )
    original_person_guard = embeddings.semantic_memory.person_ingestion_guard
    guard_calls = 0

    @asynccontextmanager
    async def observed_person_guard(guarded_person_id: str):
        nonlocal guard_calls
        guard_calls += 1
        if guard_calls == 2:
            embedding_guard_attempted.set()
        async with original_person_guard(guarded_person_id):
            yield

    class LiveGateway:
        config = SimpleNamespace(
            embedding_provider="recording",
            embedding_model="live-lock-model",
        )

        def is_configured(self) -> bool:
            return True

        async def embed_batch_with_metadata(
            self,
            texts: list[str],
        ) -> EmbeddingBatchResult:
            assert texts == ["Old Role"]
            provider_completed.set()
            return EmbeddingBatchResult(
                vectors=[[1.0]],
                provider="recording",
                model="live-lock-model",
                input_tokens=2,
                cost_usd=0.0001,
                metadata={"usage_source": "provider", "call_count": 1},
            )

    async def replace_snapshot_while_holding_role_lock():
        async with embeddings.semantic_memory.person_ingestion_guard(person_id):
            async with driver.session() as session:
                transaction = await session.begin_transaction()
                try:
                    result = await transaction.run(
                        """
                        MATCH (r:Role {id: $role_id})
                        SET r.title_embedding = null
                        RETURN r.id AS id
                        """,
                        {"role_id": role_id},
                    )
                    await result.consume()
                    replacement_holds_role_lock.set()
                    await finish_replacement.wait()
                    result = await transaction.run(
                        """
                        MATCH (p:Person {id: $person_id})
                        SET p.current_resume_fingerprint = 'new-fingerprint',
                            p.current_resume_upload_order = 2,
                            p.embedding = null
                        RETURN p.id AS id
                        """,
                        {"person_id": person_id},
                    )
                    await result.consume()
                    await transaction.commit()
                except BaseException:
                    await transaction.rollback()
                    raise

    monkeypatch.setattr(embeddings, "_embedding_gateway", LiveGateway())
    monkeypatch.setattr(
        embeddings.semantic_memory,
        "person_ingestion_guard",
        observed_person_guard,
    )
    try:
        async with driver.session() as session:
            result = await session.run(
                """
                CREATE (p:Person {
                  id: $person_id,
                  current_resume_fingerprint: 'old-fingerprint',
                  current_resume_upload_order: 1
                })
                CREATE (r:Role {id: $role_id, title_embedding: [0.0]})
                CREATE (p)-[:HELD_ROLE]->(r)
                """,
                {"person_id": person_id, "role_id": role_id},
            )
            await result.consume()

        replacement_task = asyncio.create_task(
            replace_snapshot_while_holding_role_lock()
        )
        await asyncio.wait_for(replacement_holds_role_lock.wait(), timeout=5)
        embedding_task = asyncio.create_task(embeddings.embed_profile_batch(
            person_id,
            None,
            [{"id": role_id, "title": "Old Role"}],
            [],
            expected_resume_fingerprint="old-fingerprint",
            expected_upload_order=1,
        ))
        await asyncio.wait_for(provider_completed.wait(), timeout=5)
        await asyncio.wait_for(embedding_guard_attempted.wait(), timeout=5)
        assert not embedding_task.done()

        finish_replacement.set()
        await asyncio.wait_for(replacement_task, timeout=5)
        old_result = await asyncio.wait_for(embedding_task, timeout=5)

        async with driver.session() as session:
            rows = await (
                await session.run(
                    """
                    MATCH (p:Person {id: $person_id})
                          -[:HELD_ROLE]->(r:Role {id: $role_id})
                    RETURN p.current_resume_fingerprint AS fingerprint,
                           p.current_resume_upload_order AS upload_order,
                           r.title_embedding AS embedding
                    """,
                    {"person_id": person_id, "role_id": role_id},
                )
            ).data()

        assert old_result["status"] == "failed"
        assert old_result["items"][0]["failure"] == {
            "stage": "snapshot",
            "code": "snapshot_superseded",
        }
        assert rows == [{
            "fingerprint": "new-fingerprint",
            "upload_order": 2,
            "embedding": None,
        }]
    finally:
        finish_replacement.set()
        pending = [
            task
            for task in (replacement_task, embedding_task)
            if task is not None and not task.done()
        ]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        async with driver.session() as session:
            result = await session.run(
                """
                MATCH (p:Person {id: $person_id})
                OPTIONAL MATCH (p)-[:HELD_ROLE]->(r:Role {id: $role_id})
                DETACH DELETE p, r
                """,
                {"person_id": person_id, "role_id": role_id},
            )
            await result.consume()
        await driver.close()
        await close_driver()


@pytest.mark.asyncio
async def test_profile_embedding_batch_reports_partial_storage_failures(monkeypatch):
    gateway = _RecordingBatchGateway(EmbeddingBatchResult(
        vectors=[[0.1, 0.2], [0.2, 0.3], [0.3, 0.4]],
        provider="metered",
        model="batch-model",
        input_tokens=75,
        cost_usd=0.0003,
        metadata={"usage_source": "provider", "call_count": 1},
    ))
    attempted_ids: list[str] = []

    async def fake_write(_query: str, parameters: dict):
        attempted_ids.append(parameters["id"])
        if parameters["id"] == "role-1":
            raise RuntimeError("database unavailable for role")
        return [{"id": parameters["id"]}]

    monkeypatch.setattr(embeddings, "_embedding_gateway", gateway)
    monkeypatch.setattr(embeddings, "run_write", fake_write)

    result = await embeddings.embed_profile_batch(
        "person-1",
        "Career summary",
        [{"id": "role-1", "title": "Engineer"}],
        [{"id": "skill-1", "name": "Python"}],
    )

    assert gateway.calls == [["Career summary", "Engineer", "Python"]]
    assert attempted_ids == ["person-1", "role-1", "skill-1"]
    assert result["status"] == "partial"
    assert result["success_count"] == 2
    assert result["failure_count"] == 1
    assert result["items"][1]["failure"] == {
        "stage": "storage",
        "code": "storage_failed",
        "error_type": "RuntimeError",
    }


@pytest.mark.asyncio
async def test_profile_embedding_batch_reports_provider_unavailable(monkeypatch):
    gateway = _RecordingBatchGateway(None)
    monkeypatch.setattr(embeddings, "_embedding_gateway", gateway)

    result = await embeddings.embed_profile_batch(
        "person-1",
        "Career summary",
        [{"id": "role-1", "title": "Engineer"}],
        [],
    )

    assert gateway.calls == []
    assert result["status"] == "failed"
    assert result["input_tokens"] == 0
    assert result["cost_usd"] == 0.0
    assert result["usage_source"] == "unavailable"
    assert result["call_count"] == 0
    assert result["item_count"] == 2
    assert result["success_count"] == 0
    assert result["failure_count"] == 2
    assert all(
        item["failure"] == {
            "stage": "provider",
            "code": "provider_unavailable",
        }
        for item in result["items"]
    )
    json.dumps(result)
