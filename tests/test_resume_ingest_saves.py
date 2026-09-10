"""A resume that clears the gates must actually be written to the graph.

Every other test in this area stops at validation. None of them proved the
extracted model reaches storage, so the pipeline could pass all its gates and
still persist nothing. These drive the real `ingest_resume` with the graph
captured rather than stubbed away, and assert on what it tried to write.

They also pin the quarantine behaviour: a record the model could not ground is
dropped and the rest of the resume is still saved, and nothing ungrounded is
written.
"""

from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager

import pytest

import career_dna_service.ingestion.resume_pipeline as resume_pipeline
from ai_gateway import AIResponse
from tests.test_resume_upload_acceptance import RESUME, _extraction


@pytest.fixture
def graph(monkeypatch):
    """Capture every write instead of reaching Neo4j."""
    written: list[tuple[str, dict]] = []

    async def no_query(*_args, **_kwargs):
        return []

    async def capture_batch(statements):
        written.extend(statements)
        return {"captured": len(statements)}

    async def capture_write(query, params=None):
        written.append((query, params))
        return []

    monkeypatch.setattr(resume_pipeline, "run_query", no_query)
    monkeypatch.setattr(resume_pipeline, "run_write_batch", capture_batch)
    monkeypatch.setattr(resume_pipeline, "run_write", capture_write)

    if os.environ.get("RUN_NEO4J_INTEGRATION_TESTS") != "1":
        @asynccontextmanager
        async def allow(_person_id):
            yield

        monkeypatch.setattr(
            resume_pipeline.semantic_memory, "person_ingestion_guard", allow
        )

    async def no_upsert(*_args, **_kwargs):
        return None

    monkeypatch.setattr(resume_pipeline.semantic_memory, "upsert_many", no_upsert)
    return written


def _gateway_returning(extraction: dict):
    class StubGateway:
        config = resume_pipeline.gateway.config

        def is_configured(self):
            return True

        async def generate(self, **_kwargs):
            return AIResponse(
                text=json.dumps(extraction),
                provider="openrouter",
                model="anthropic/claude-haiku-4.5",
                input_tokens=2163,
                output_tokens=9000,
                metadata={
                    "estimated_cost_usd": 0.05,
                    "finish_reason": "stop",
                },
            )

    return StubGateway()


def _queries(written) -> str:
    return "\n".join(q for q, _ in written if isinstance(q, str))


@pytest.mark.asyncio
async def test_a_clean_resume_is_written_to_the_graph(monkeypatch, graph):
    monkeypatch.setattr(
        resume_pipeline, "gateway", _gateway_returning(_extraction())
    )

    result = await resume_pipeline.ingest_resume("save-person", RESUME)

    assert result["status"] in {"ok", "partial"}, result.get("reason")
    assert result.get("graph_status") != "not_written"
    assert graph, "a passing resume wrote nothing to the graph"

    queries = _queries(graph)
    for label in ("Person", "Role", "Skill", "Degree", "Certification"):
        assert label in queries, f"{label} was never written"


@pytest.mark.asyncio
async def test_the_saved_model_carries_the_resume_identity(monkeypatch, graph):
    monkeypatch.setattr(
        resume_pipeline, "gateway", _gateway_returning(_extraction())
    )

    result = await resume_pipeline.ingest_resume("save-person", RESUME)

    # Every written record is stamped with the fingerprint of the resume it came
    # from; that is what lets a later upload supersede exactly this one.
    assert result["resume_fingerprint"]
    payload = json.dumps([params for _query, params in graph if params], default=str)
    assert result["resume_fingerprint"] in payload
    assert "Infotech Solutions Pvt. Ltd." in payload
    assert "Senior QA Engineer" in payload


@pytest.mark.asyncio
async def test_one_ungrounded_record_is_dropped_and_the_rest_still_saves(
    monkeypatch, graph
):
    """The whole point of quarantine: one bad record must not cost the resume."""
    extraction = _extraction()
    extraction["achievements"].append({
        "description": "Led a team of 400 engineers at Google",
        "in_role_sequence": 1,
        "source_evidence": ["Led a team of 400 engineers at Google"],
    })
    monkeypatch.setattr(resume_pipeline, "gateway", _gateway_returning(extraction))

    result = await resume_pipeline.ingest_resume("save-person", RESUME)

    assert result["status"] in {"ok", "partial"}, result.get("reason")
    payload = json.dumps([params for _query, params in graph if params], default=str)
    # The fabricated claim never reaches storage...
    assert "400 engineers" not in payload
    assert "Google" not in payload
    # ...while the real content still does.
    assert "Senior QA Engineer" in payload


@pytest.mark.asyncio
async def test_nothing_is_written_when_the_provider_fails(monkeypatch, graph):
    class FailingGateway:
        config = resume_pipeline.gateway.config

        def is_configured(self):
            return True

        async def generate(self, **_kwargs):
            raise resume_pipeline.ProviderResponseError(
                "AI provider request failed with HTTP 402", status_code=402
            )

    monkeypatch.setattr(resume_pipeline, "gateway", FailingGateway())

    result = await resume_pipeline.ingest_resume("save-person", RESUME)

    assert result["status"] == "error"
    assert result["reason"] == "ai_provider_credentials_rejected"
    assert not graph, "a failed extraction must not write to the graph"


@pytest.mark.asyncio
async def test_a_thin_reading_keeps_the_resume_rather_than_refusing_it(monkeypatch, graph):
    """A shortfall is answered by preserving the text, not by refusing the file.

    Everything kept here is grounded - the extraction is simply too thin to
    represent the resume - which isolates the completeness gate from the
    provenance one. Refusing on that told the candidate to fix a document that
    was correct, and threw away the records the reading did get right.

    Nothing is invented to make it pass: the lines the reading missed are
    copied out of the resume verbatim and kept as evidence, so the profile
    holds the whole document even where the model failed to structure it.
    """
    extraction = _extraction()
    extraction["work_history"] = extraction["work_history"][:1]
    extraction["education"] = []
    extraction["skills"] = []
    extraction["achievements"] = []
    extraction["certifications"] = []
    extraction["additional_evidence"] = []
    monkeypatch.setattr(resume_pipeline, "gateway", _gateway_returning(extraction))

    result = await resume_pipeline.ingest_resume("save-person", RESUME)

    assert result["status"] != "error"
    # The one role the reading did get is kept, and what it missed is preserved.
    assert result["work_history_entries"] == 1
    assert result["preserved_source_lines"] > 0
    assert graph


# -- Reading the same resume again must not duplicate what it corrects ---------


def _prune_sql(**kwargs):
    from career_dna_service.ingestion.resume_pipeline import (
        _resume_graph_prune_statements,
    )

    statements = _resume_graph_prune_statements(
        person_id="p1", resume_fingerprint="fp", source_id="s1", **kwargs
    )
    return [sql for sql, _ in statements]


def test_a_corrected_record_replaces_the_one_it_corrects():
    """Role identity covers employer, so fixing an employer mints a new node.

    Without this the old one stays: one resume produced ten roles for eight
    entries, and four certifications for two.
    """
    sql = " ".join(_prune_sql(
        written_role_ids=["role-a"], written_certification_ids=["cert-a"],
    ))

    assert "NOT role.id IN $written_role_ids" in sql
    assert "NOT certification.id IN $written_certification_ids" in sql
    assert "= $resume_fingerprint" in sql


def test_a_restated_achievement_replaces_the_one_it_restates():
    """Keyed on role and description, so a trailing full stop writes a second.

    Its role is unchanged, so the role prune never reaches it.
    """
    sql = " ".join(_prune_sql(written_achievement_ids=["ach-a"]))

    assert "NOT achievement.id IN $written_achievement_ids" in sql


def test_no_structured_records_does_not_prune_structured_history():
    """No roles written is not a finding that the person holds none."""
    sql = " ".join(_prune_sql(
        written_role_ids=[], written_certification_ids=[],
        written_achievement_ids=[],
    ))

    assert "written_role_ids" not in sql
    assert "written_certification_ids" not in sql
    assert "written_achievement_ids" not in sql


def test_same_resume_evidence_is_authoritatively_pruned_even_when_empty():
    from career_dna_service.ingestion.resume_pipeline import (
        _resume_graph_prune_statements,
    )

    statements = _resume_graph_prune_statements(
        person_id="p1",
        resume_fingerprint="fp",
        source_id="s1",
        written_evidence_ids=[],
    )
    matching = [
        (query, params)
        for query, params in statements
        if "NOT evidence.id IN $written_evidence_ids" in query
    ]

    assert len(matching) == 1
    query, params = matching[0]
    assert "= $resume_fingerprint" in query
    assert params["written_evidence_ids"] == []


def test_the_fingerprint_prune_still_covers_a_replaced_resume():
    """The same-resume prune is an addition, not a substitution."""
    sql = " ".join(_prune_sql(written_role_ids=["role-a"]))

    assert "<> $resume_fingerprint" in sql
