from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi import HTTPException

import brain_api.agents.behavioral_intelligence as behavioral_agent_module
import brain_api.main as brain_main
import career_dna_service.ingestion.behavioral_pipeline as behavioral_pipeline
import memory.behavioral as behavioral_memory
import memory.episodic as episodic_memory
import memory.semantic as semantic_memory
from brain_api.agents.behavioral_intelligence import BehavioralIntelligenceAgent
from brain_api.models.agent import (
    AgentBudget,
    AgentInput,
    MemoryHandle,
    TokenUsage,
)
from brain_api.models.audit import AuditReport
from career_dna_service.ingestion.resume_pipeline import _sync_resume_memory
from career_dna_service.privacy import mediator


ROOT = Path(__file__).resolve().parents[1]


def _agent_input(person_id: str = "consent-person") -> AgentInput:
    return AgentInput(
        goal="Build a behavioral profile",
        parameters={"career_dna_summary": "Backend engineering career history"},
        memory_handle=MemoryHandle(person_id=person_id),
        tools=[],
        budget=AgentBudget(
            max_cost_usd=0.05,
            max_latency_ms=5_000,
            model_tier="reasoning",
        ),
    )


def test_agent_uses_the_shared_consent_mediator():
    assert behavioral_agent_module.consent_check is mediator.consent_check
    assert behavioral_agent_module.ConsentDenied is mediator.ConsentDenied


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "message"),
    [
        pytest.param("absent", "No consent record", id="absent"),
        pytest.param("denied", "Consent explicitly denied", id="denied"),
        pytest.param("revoked", "Consent revoked", id="revoked"),
    ],
)
async def test_agent_denies_inactive_consent_before_memory_or_ai(
    monkeypatch,
    state,
    message,
):
    calls: list[str] = []

    async def deny_consent(person_id: str, purpose: str):
        calls.append(f"consent:{person_id}:{purpose}")
        raise mediator.ConsentDenied(f"{message}: {state}")

    async def forbidden_memory(self, person_id: str):
        calls.append("memory")
        pytest.fail("behavioral memory was read without consent")

    async def forbidden_llm(self, system: str, user: str, max_tokens: int):
        calls.append("ai")
        pytest.fail("AI was invoked without consent")

    monkeypatch.setattr(behavioral_agent_module, "consent_check", deny_consent)
    monkeypatch.setattr(
        BehavioralIntelligenceAgent,
        "_load_behavioral_memory",
        forbidden_memory,
    )
    monkeypatch.setattr(BehavioralIntelligenceAgent, "_llm", forbidden_llm)

    with pytest.raises(mediator.ConsentDenied, match=message):
        await BehavioralIntelligenceAgent().execute(_agent_input(), {})

    assert calls == ["consent:consent-person:behavioral_profile"]


@pytest.mark.asyncio
async def test_agent_stops_when_consent_is_revoked_after_memory_read(monkeypatch):
    calls: list[str] = []
    checks = 0

    async def consent_then_revoke(person_id: str, purpose: str):
        nonlocal checks
        checks += 1
        calls.append(f"consent:{checks}")
        if checks == 2:
            raise mediator.ConsentDenied("Consent revoked before inference")
        return True

    async def load_memory(self, person_id: str):
        calls.append("memory")
        return {"risk_tolerance": {"value": 0.4, "confidence": 0.8}}

    async def forbidden_llm(self, system: str, user: str, max_tokens: int):
        calls.append("ai")
        pytest.fail("AI was invoked after consent revocation")

    monkeypatch.setattr(
        behavioral_agent_module,
        "consent_check",
        consent_then_revoke,
    )
    monkeypatch.setattr(
        BehavioralIntelligenceAgent,
        "_load_behavioral_memory",
        load_memory,
    )
    monkeypatch.setattr(BehavioralIntelligenceAgent, "_llm", forbidden_llm)

    with pytest.raises(mediator.ConsentDenied, match="revoked before inference"):
        await BehavioralIntelligenceAgent().execute(_agent_input(), {})

    assert calls == ["consent:1", "memory", "consent:2"]


@pytest.mark.asyncio
async def test_agent_with_granted_consent_checks_read_ai_and_write_boundaries(
    monkeypatch,
):
    calls: list[str] = []

    async def grant_consent(person_id: str, purpose: str):
        calls.append("consent")
        return True

    async def load_memory(self, person_id: str):
        calls.append("memory")
        return {"risk_tolerance": {"value": 0.5, "confidence": 0.7}}

    async def run_llm(self, system: str, user: str, max_tokens: int):
        calls.append("ai")
        return json.dumps({
            "behavioral_profile": {
                "work_style": {"autonomy": 0.8, "collaboration": 0.6},
                "risk_tolerance": 0.7,
                "learning_agility": 0.9,
            },
            "key_observations": ["Changed domains successfully"],
            "confidence": 0.82,
            "data_basis": "Career history",
        }), TokenUsage(input=12, output=8)

    async def write_memory(
        self,
        person_id: str,
        profile: dict,
        *,
        confidence: float,
    ):
        assert confidence == pytest.approx(0.82)
        calls.append("write")
        return True

    monkeypatch.setattr(behavioral_agent_module, "consent_check", grant_consent)
    monkeypatch.setattr(
        BehavioralIntelligenceAgent,
        "_load_behavioral_memory",
        load_memory,
    )
    monkeypatch.setattr(BehavioralIntelligenceAgent, "_llm", run_llm)
    monkeypatch.setattr(
        BehavioralIntelligenceAgent,
        "_write_behavioral_memory",
        write_memory,
    )

    output = await BehavioralIntelligenceAgent().execute(_agent_input(), {})

    assert output.confidence == pytest.approx(0.82)
    assert output.result["behavioral_profile"]["learning_agility"] == 0.9
    assert output.warnings == []
    assert calls == ["consent", "memory", "consent", "ai", "consent", "write"]


@pytest.mark.asyncio
async def test_agent_reports_behavioral_memory_persistence_failure(monkeypatch):
    async def grant_consent(person_id: str, purpose: str):
        return True

    async def empty_memory(self, person_id: str):
        return {}

    async def run_llm(self, system: str, user: str, max_tokens: int):
        return json.dumps({
            "behavioral_profile": {"risk_tolerance": 0.7},
            "key_observations": ["Observable career transition"],
            "confidence": 0.8,
            "data_basis": "Career history",
        }), TokenUsage(input=8, output=5)

    async def failed_write(
        self,
        person_id: str,
        profile: dict,
        *,
        confidence: float,
    ):
        assert confidence == pytest.approx(0.8)
        return False

    monkeypatch.setattr(behavioral_agent_module, "consent_check", grant_consent)
    monkeypatch.setattr(
        BehavioralIntelligenceAgent,
        "_load_behavioral_memory",
        empty_memory,
    )
    monkeypatch.setattr(BehavioralIntelligenceAgent, "_llm", run_llm)
    monkeypatch.setattr(
        BehavioralIntelligenceAgent,
        "_write_behavioral_memory",
        failed_write,
    )

    output = await BehavioralIntelligenceAgent().execute(_agent_input(), {})

    assert output.result["behavioral_profile"]["risk_tolerance"] == 0.7
    assert output.warnings == [
        "Behavioral profile was generated but could not be persisted."
    ]


@pytest.mark.asyncio
async def test_agent_queries_checked_in_behavioral_memory_columns(monkeypatch):
    fetch_queries: list[str] = []
    consent_queries: list[str] = []
    execute_calls: list[tuple[str, tuple]] = []
    transaction_events: list[str] = []

    class Transaction:
        async def __aenter__(self):
            transaction_events.append("enter")

        async def __aexit__(self, exc_type, exc, traceback):
            transaction_events.append("exit")

    class Connection:
        async def fetch(self, query: str, *args):
            fetch_queries.append(query)
            return [{
                "attribute_key": "risk_tolerance",
                "attribute_value": "0.75",
                "confidence": 0.9,
            }]

        async def fetchrow(self, query: str, *args):
            consent_queries.append(query)
            return {
                "granted": True,
                "expires_at": None,
                "revoked_at": None,
                "scope": [],
            }

        async def execute(self, query: str, *args):
            execute_calls.append((query, args))

        def transaction(self):
            return Transaction()

        async def close(self):
            return None

    async def connect(dsn: str):
        assert "+asyncpg" not in dsn
        return Connection()

    monkeypatch.setattr(behavioral_agent_module.asyncpg, "connect", connect)
    agent = BehavioralIntelligenceAgent()

    profile = await agent._load_behavioral_memory("schema-person")
    await agent._write_behavioral_memory(
        "schema-person",
        {
            "risk_tolerance": 0.8,
            "learning_agility": 0.9,
            "work_style": {"autonomy": 0.7, "collaboration": 0.6},
        },
        confidence=0.85,
    )

    schema = (ROOT / "infra" / "postgres" / "init.sql").read_text()
    read_sql = " ".join(fetch_queries[0].split())
    write_sql = " ".join(execute_calls[0][0].split())
    assert profile["risk_tolerance"] == {"value": 0.75, "confidence": 0.9}
    assert "attribute_key" in read_sql and "attribute_value" in read_sql
    assert "attribute_key" in write_sql and "attribute_value" in write_sql
    assert "consent_granted" not in read_sql + write_sql
    assert "WHERE EXCLUDED.confidence >= behavioral_memory.confidence" in write_sql
    assert "GREATEST" not in write_sql
    assert "attribute_key" in schema and "attribute_value" in schema
    assert "consent_granted" not in schema
    assert "FOR UPDATE" in " ".join(consent_queries[0].split())
    assert execute_calls[0][1][3] == pytest.approx(0.85)
    assert len(execute_calls) == 4
    assert transaction_events == ["enter", "exit"]


@pytest.mark.asyncio
async def test_shared_and_brain_fallback_consent_checks_agree_on_revocation():
    messages: list[str] = []
    queries: list[str] = []

    class Connection:
        closed = False

        async def fetchrow(self, query: str, *args):
            queries.append(" ".join(query.split()))
            return {
                "granted": True,
                "expires_at": None,
                "revoked_at": datetime.now(timezone.utc),
                "scope": ["work_style"],
            }

        async def close(self):
            self.closed = True

    for check in (mediator.consent_check, behavioral_agent_module._fallback_consent_check):
        connection = Connection()
        with pytest.raises(mediator.ConsentDenied) as error:
            await check(
                "revoked-person",
                purpose="behavioral_profile",
                connection=connection,
                lock=True,
            )
        messages.append(str(error.value))
        assert connection.closed is False

    assert messages == [
        "Consent revoked for person=revoked-person purpose=behavioral_profile.",
        "Consent revoked for person=revoked-person purpose=behavioral_profile.",
    ]
    assert len(queries) == 2
    assert all("FOR UPDATE" in query for query in queries)


@pytest.mark.asyncio
async def test_regrant_clears_revocation_in_shared_and_fallback_paths(monkeypatch):
    shared_execute: list[tuple[str, tuple]] = []
    fallback_execute: list[tuple[str, tuple]] = []
    monkeypatch.setenv("POSTGRES_DSN", "postgresql://test:test@localhost/test")

    class Connection:
        def __init__(self, calls: list[tuple[str, tuple]]):
            self.calls = calls

        async def execute(self, query: str, *args):
            self.calls.append((" ".join(query.split()), args))

        async def close(self):
            return None

    async def connect(dsn: str):
        return Connection(shared_execute)

    async def fallback_conn():
        return Connection(fallback_execute)

    monkeypatch.setattr(mediator.asyncpg, "connect", connect)
    result = await mediator.grant_consent(
        "regrant-person",
        "behavioral_profile",
        ["work_style"],
    )

    monkeypatch.setattr(behavioral_memory, "_conn", fallback_conn)
    await behavioral_memory.grant_consent("regrant-person", source="settings")

    assert result["status"] == "consent_granted"
    assert "revoked_at=NULL" in shared_execute[0][0]
    assert "revoked_at = NULL" in fallback_execute[0][0]
    assert "expires_at = NULL" in fallback_execute[0][0]


@pytest.mark.asyncio
async def test_pipeline_revocation_after_precheck_blocks_transactional_write(monkeypatch):
    events: list[str] = []
    monkeypatch.setenv("POSTGRES_DSN", "postgresql://test:test@localhost/test")

    class Transaction:
        async def __aenter__(self):
            events.append("transaction:enter")

        async def __aexit__(self, exc_type, exc, traceback):
            events.append(f"transaction:exit:{exc_type.__name__}")

    class Connection:
        in_transaction = False

        def transaction(self):
            connection = self

            class ActiveTransaction(Transaction):
                async def __aenter__(self):
                    connection.in_transaction = True
                    await super().__aenter__()

                async def __aexit__(self, exc_type, exc, traceback):
                    await super().__aexit__(exc_type, exc, traceback)
                    connection.in_transaction = False

            return ActiveTransaction()

        async def execute(self, query: str, *args):
            pytest.fail("behavioral data was written after consent revocation")

        async def close(self):
            events.append("connection:close")

    connection = Connection()

    async def check_consent(
        person_id: str,
        purpose: str,
        *,
        connection=None,
        lock: bool = False,
    ):
        if connection is None:
            events.append("consent:precheck")
            return True
        assert connection.in_transaction is True
        assert lock is True
        events.append("consent:locked-recheck")
        raise mediator.ConsentDenied("Consent revoked during inference")

    async def infer(signal_type: str, signal_data: dict, person_id: str):
        events.append("inference")
        return {"risk_tolerance": {"value": "moderate", "confidence": 0.9}}

    async def connect(dsn: str):
        return connection

    monkeypatch.setattr(behavioral_pipeline, "consent_check", check_consent)
    monkeypatch.setattr(behavioral_pipeline, "_infer_attributes", infer)
    monkeypatch.setattr(behavioral_pipeline.asyncpg, "connect", connect)

    with pytest.raises(mediator.ConsentDenied, match="revoked during inference"):
        await behavioral_pipeline.ingest_behavioral_signal(
            "racing-person",
            "career_history",
            {"role_changes": 3},
        )

    assert events == [
        "consent:precheck",
        "inference",
        "transaction:enter",
        "consent:locked-recheck",
        "transaction:exit:ConsentDenied",
        "connection:close",
    ]


@pytest.mark.asyncio
async def test_agent_transactional_recheck_propagates_revocation(monkeypatch):
    events: list[str] = []

    class Transaction:
        async def __aenter__(self):
            events.append("transaction:enter")

        async def __aexit__(self, exc_type, exc, traceback):
            events.append(f"transaction:exit:{exc_type.__name__}")

    class Connection:
        def transaction(self):
            return Transaction()

        async def execute(self, query: str, *args):
            pytest.fail("agent persisted behavioral data after revocation")

        async def close(self):
            events.append("connection:close")

    connection = Connection()

    async def connect(dsn: str):
        return connection

    async def revoked_consent(
        person_id: str,
        purpose: str,
        *,
        connection=None,
        lock: bool = False,
    ):
        assert connection is not None
        assert lock is True
        events.append("consent:locked-recheck")
        raise mediator.ConsentDenied("Consent revoked before persistence")

    monkeypatch.setattr(behavioral_agent_module.asyncpg, "connect", connect)
    monkeypatch.setattr(behavioral_agent_module, "consent_check", revoked_consent)

    with pytest.raises(mediator.ConsentDenied, match="revoked before persistence"):
        await BehavioralIntelligenceAgent()._write_behavioral_memory(
            "racing-agent-person",
            {"risk_tolerance": 0.8},
            confidence=0.9,
        )

    assert events == [
        "transaction:enter",
        "consent:locked-recheck",
        "transaction:exit:ConsentDenied",
        "connection:close",
    ]


@pytest.mark.asyncio
async def test_lower_confidence_agent_inference_cannot_partially_replace_value(
    monkeypatch,
):
    stored = {
        "value": 0.9,
        "confidence": 0.95,
        "source": "strong_observation",
    }

    class Transaction:
        async def __aenter__(self):
            return None

        async def __aexit__(self, exc_type, exc, traceback):
            return None

    class Connection:
        def transaction(self):
            return Transaction()

        async def execute(self, query: str, *args):
            new_value = json.loads(args[2])
            new_confidence = args[3]
            guarded = (
                "WHERE EXCLUDED.confidence >= behavioral_memory.confidence"
                in " ".join(query.split())
            )
            if not guarded:
                # Emulate the former partial update: new value, old confidence.
                stored["value"] = new_value
                stored["confidence"] = max(stored["confidence"], new_confidence)
                stored["source"] = "behavioral_agent"
            elif new_confidence >= stored["confidence"]:
                stored.update({
                    "value": new_value,
                    "confidence": new_confidence,
                    "source": "behavioral_agent",
                })

        async def close(self):
            return None

    async def connect(dsn: str):
        return Connection()

    async def active_consent(
        person_id: str,
        purpose: str,
        *,
        connection=None,
        lock: bool = False,
    ):
        assert connection is not None
        assert lock is True
        return True

    monkeypatch.setattr(behavioral_agent_module.asyncpg, "connect", connect)
    monkeypatch.setattr(behavioral_agent_module, "consent_check", active_consent)

    persisted = await BehavioralIntelligenceAgent()._write_behavioral_memory(
        "confidence-race-person",
        {"risk_tolerance": 0.2},
        confidence=0.7,
    )

    assert persisted is True
    assert stored == {
        "value": 0.9,
        "confidence": 0.95,
        "source": "strong_observation",
    }


@pytest.mark.asyncio
async def test_memory_upsert_locks_consent_and_uses_atomic_confidence_guard(monkeypatch):
    consent_queries: list[str] = []
    writes: list[tuple[str, tuple]] = []
    events: list[str] = []

    class Transaction:
        async def __aenter__(self):
            events.append("transaction:enter")

        async def __aexit__(self, exc_type, exc, traceback):
            events.append("transaction:exit")

    class Connection:
        def transaction(self):
            return Transaction()

        async def fetchrow(self, query: str, *args):
            consent_queries.append(" ".join(query.split()))
            return {"granted": True, "expires_at": None, "revoked_at": None}

        async def execute(self, query: str, *args):
            writes.append((" ".join(query.split()), args))

        async def close(self):
            events.append("connection:close")

    connection = Connection()

    async def connect():
        return connection

    monkeypatch.setattr(behavioral_memory, "_conn", connect)

    await behavioral_memory.upsert_attribute(
        "confidence-person",
        "risk_tolerance",
        value=0.2,
        confidence=0.4,
        source="weak_inference",
    )

    write_sql, write_args = writes[0]
    assert "FOR UPDATE" in consent_queries[0]
    assert "WHERE EXCLUDED.confidence >= behavioral_memory.confidence" in write_sql
    assert "GREATEST" not in write_sql
    assert "CASE" not in write_sql
    assert write_args[3] == pytest.approx(0.4)
    assert events == ["transaction:enter", "transaction:exit", "connection:close"]


@pytest.mark.asyncio
async def test_memory_upsert_rejects_revocation_before_any_write(monkeypatch):
    events: list[str] = []

    class Transaction:
        async def __aenter__(self):
            events.append("transaction:enter")

        async def __aexit__(self, exc_type, exc, traceback):
            events.append(f"transaction:exit:{exc_type.__name__}")

    class Connection:
        def transaction(self):
            return Transaction()

        async def fetchrow(self, query: str, *args):
            assert "FOR UPDATE" in query
            events.append("consent:locked-recheck")
            return {
                "granted": True,
                "expires_at": None,
                "revoked_at": datetime.now(timezone.utc),
            }

        async def execute(self, query: str, *args):
            pytest.fail("standalone memory wrote behavioral data after revocation")

        async def close(self):
            events.append("connection:close")

    async def connect():
        return Connection()

    monkeypatch.setattr(behavioral_memory, "_conn", connect)

    with pytest.raises(PermissionError, match="consent not granted"):
        await behavioral_memory.upsert_attribute(
            "revoked-memory-person",
            "risk_tolerance",
            value=0.8,
            confidence=0.9,
            source="late_inference",
        )

    assert events == [
        "transaction:enter",
        "consent:locked-recheck",
        "transaction:exit:PermissionError",
        "connection:close",
    ]


@pytest.mark.asyncio
async def test_resume_memory_sync_does_not_grant_behavioral_consent(monkeypatch):
    semantic_calls: list[dict] = []
    episodic_calls: list[dict] = []

    async def upsert_many(person_id, facts, **kwargs):
        semantic_calls.append({"person_id": person_id, "facts": facts, **kwargs})

    async def write_event(**kwargs):
        episodic_calls.append(kwargs)

    async def forbidden_grant(*args, **kwargs):
        pytest.fail("resume ingestion silently granted behavioral consent")

    monkeypatch.setattr(semantic_memory, "upsert_many", upsert_many)
    monkeypatch.setattr(episodic_memory, "write_event", write_event)
    monkeypatch.setattr(behavioral_memory, "grant_consent", forbidden_grant)

    await _sync_resume_memory(
        "resume-person",
        {
            "work_history": [{
                "title_canonical": "Senior Engineer",
                "start_date": "2020",
                "end_date": "2024",
                "is_current": False,
            }],
            "skills": [{"skill_raw": "Python"}],
        },
        resume_event_id="resume-fingerprint-1",
    )

    assert semantic_calls[0]["person_id"] == "resume-person"
    assert semantic_calls[0]["replace_source"] is True
    assert episodic_calls[0]["turn_type"] == "resume_uploaded"
    assert episodic_calls[0]["content"]["skills_count"] == 1
    assert episodic_calls[0]["idempotency_key"] == (
        "resume_uploaded:resume-fingerprint-1"
    )


def _prepare_archetype_route(monkeypatch):
    async def career_context(person_id: str):
        return {"career_dna_summary": "Backend engineering career history"}

    async def passing_audit(**kwargs):
        return AuditReport.passing("behavioral-consent-route-audit")

    monkeypatch.setattr(
        brain_main.agent_coordinator,
        "_fetch_career_dna_context",
        career_context,
    )
    monkeypatch.setattr(brain_main.auditor, "check", passing_audit)
    monkeypatch.setattr(
        brain_main,
        "_write_episodic_turn_bg",
        lambda *args, **kwargs: None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state",
    [
        pytest.param("absent", id="absent"),
        pytest.param("denied", id="denied"),
        pytest.param("revoked", id="revoked"),
    ],
)
async def test_archetype_route_denies_without_active_consent(monkeypatch, state):
    ai_calls: list[str] = []

    async def deny_consent(person_id: str, purpose: str):
        raise mediator.ConsentDenied(f"behavioral consent {state}")

    async def forbidden_llm(self, system: str, user: str, max_tokens: int):
        ai_calls.append("ai")
        pytest.fail("behavioral AI was invoked without consent")

    _prepare_archetype_route(monkeypatch)
    monkeypatch.setattr(behavioral_agent_module, "consent_check", deny_consent)
    monkeypatch.setattr(BehavioralIntelligenceAgent, "_llm", forbidden_llm)

    with pytest.raises(HTTPException) as error:
        await brain_main.get_archetype(f"route-{state}-person")

    assert error.value.status_code == 403
    assert error.value.detail["error"] == "behavioral_consent_denied"
    assert state in str(error.value.detail)
    assert ai_calls == []


@pytest.mark.asyncio
async def test_archetype_route_allows_granted_consent(monkeypatch):
    calls: list[str] = []

    async def grant_consent(person_id: str, purpose: str):
        calls.append("consent")
        return True

    async def empty_memory(self, person_id: str):
        calls.append("memory")
        return {}

    async def run_llm(self, system: str, user: str, max_tokens: int):
        calls.append("ai")
        return json.dumps({
            "archetype": "Systems Pathfinder",
            "archetype_description": "Builds reliable paths through ambiguity.",
            "dominant_traits": ["systems thinking"],
            "behavioral_profile": {"risk_tolerance": 0.6},
            "key_observations": ["Grounded in career history"],
            "confidence": 0.8,
            "data_basis": "Career history",
        }), TokenUsage(input=10, output=5)

    async def write_memory(
        self,
        person_id: str,
        profile: dict,
        *,
        confidence: float,
    ):
        assert confidence == pytest.approx(0.8)
        calls.append("write")
        return True

    _prepare_archetype_route(monkeypatch)
    monkeypatch.setattr(behavioral_agent_module, "consent_check", grant_consent)
    monkeypatch.setattr(
        BehavioralIntelligenceAgent,
        "_load_behavioral_memory",
        empty_memory,
    )
    monkeypatch.setattr(BehavioralIntelligenceAgent, "_llm", run_llm)
    monkeypatch.setattr(
        BehavioralIntelligenceAgent,
        "_write_behavioral_memory",
        write_memory,
    )

    result = await brain_main.get_archetype("route-granted-person")

    assert result["archetype"] == "Systems Pathfinder"
    assert result["dominant_traits"] == ["systems thinking"]
    assert calls == ["consent", "memory", "consent", "ai", "consent", "write"]
