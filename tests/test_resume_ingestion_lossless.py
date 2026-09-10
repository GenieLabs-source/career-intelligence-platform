from __future__ import annotations

import asyncio
import copy
import json
import os
import uuid
from contextlib import asynccontextmanager

import pytest

from ai_gateway import AIResponse, ProviderResponseError
import career_dna_service.ingestion.canonicalizer as canonicalizer
import career_dna_service.ingestion.resume_pipeline as resume_pipeline
from memory import behavioral, episodic, semantic


_TEST_DERIVED_FIELDS = {
    "work_history": {
        "title_canonical",
        "title_confidence",
        "employer_canonical",
        "employer_confidence",
    },
    "education": {"institution_canonical"},
    "skills": {
        "canonical_confidence",
        "proficiency_inferred",
        "proficiency_confidence",
    },
    "achievements": {"metric_type", "in_role_sequence"},
    "additional_evidence": {"category"},
}


def _exact_evidence_values(value):
    if value is None or value in ("", [], {}):
        return []
    if isinstance(value, dict):
        return [
            nested
            for item in value.values()
            for nested in _exact_evidence_values(item)
        ]
    if isinstance(value, list):
        return [
            nested
            for item in value
            for nested in _exact_evidence_values(item)
        ]
    return [str(value)]


def _v2_with_exact_evidence(extraction, *, fallback_resume="Resume contains no facts"):
    extraction = copy.deepcopy(extraction)
    extraction["contract_version"] = resume_pipeline.RUNTIME_EXTRACTION_CONTRACT
    sections = (
        "work_history",
        "education",
        "skills",
        "achievements",
        "certifications",
        "additional_evidence",
    )
    for section in sections:
        extraction.setdefault(section, [])

    evidence_lines = []
    for section in sections:
        for item in extraction[section]:
            values = []
            for field, value in item.items():
                if field == "source_evidence" or field in _TEST_DERIVED_FIELDS.get(
                    section, set()
                ):
                    continue
                if section == "work_history" and field == "is_current":
                    values.append("current" if value else "former")
                    continue
                values.extend(_exact_evidence_values(value))
            evidence = " | ".join(values) or fallback_resume
            item["source_evidence"] = [evidence]
            evidence_lines.append(evidence)

    known_fields = {"contract_version", *sections}
    for field, value in extraction.items():
        if field in known_fields or not isinstance(value, list):
            continue
        for item in value:
            if not isinstance(item, dict):
                continue
            values = [
                nested
                for key, nested_value in item.items()
                if key != "source_evidence"
                for nested in _exact_evidence_values(nested_value)
            ]
            evidence = " | ".join(values) or fallback_resume
            item["source_evidence"] = [evidence]
            evidence_lines.append(evidence)

    return extraction, "\n".join(evidence_lines) or fallback_resume


@pytest.fixture(autouse=True)
def _no_existing_resume_snapshot(monkeypatch):
    async def no_snapshot(*args, **kwargs):
        return []

    monkeypatch.setattr(resume_pipeline, "run_query", no_snapshot)
    if os.environ.get("RUN_NEO4J_INTEGRATION_TESTS") != "1":
        @asynccontextmanager
        async def allow_ingestion(_person_id):
            yield

        monkeypatch.setattr(
            resume_pipeline.semantic_memory,
            "person_ingestion_guard",
            allow_ingestion,
        )


@pytest.mark.asyncio
async def test_resume_ingestion_preserves_unmapped_and_low_confidence_evidence(monkeypatch):
    extraction = {
        "work_history": [
                {
                    "title_raw": "Backend Fellow",
                    "title_canonical": "Backend Fellow",
                "title_confidence": 0.92,
                "employer_raw": "FinGrid",
                "employer_canonical": "FinGrid",
                "employer_confidence": 0.95,
                "start_date": "2021",
                "end_date": "present",
                "is_current": True,
                "employment_type": "full_time",
                "description": "Built APIs.",
            },
            {
                "title_raw": "Ambiguous Builder",
                "title_confidence": 0.31,
                "description": "Side project work that does not map cleanly.",
            },
        ],
        "education": [],
        "skills": [
            {
                "skill_raw": "COBOL++",
                "canonical_confidence": 0.44,
                "proficiency_inferred": 0.6,
                "proficiency_confidence": 0.6,
                "years_mentioned": None,
                "context_snippets": ["Built a legacy-adjacent parser in COBOL++."],
            }
        ],
        "achievements": [
            {
                "description": "Reduced batch processing time by 12 hours.",
                "metric_type": "time",
                "metric_value": 12,
                "metric_unit": "hours",
                "context": "Claim belonged to skipped ambiguous role.",
                "in_role_sequence": 2,
            }
        ],
        "certifications": [],
        "additional_evidence": [
            {
                "category": "project",
                "text": "Maintained the Latency Lab open-source benchmark.",
                "details": {"url": "https://example.test/latency-lab"},
            }
        ],
        "portfolio_projects": [
            {
                "name": "Latency Lab",
                "detail": "Open-source benchmark project not represented by canonical fields.",
            }
        ],
    }
    extraction, resume_text = _v2_with_exact_evidence(extraction)

    class FakeGateway:
        config = resume_pipeline.gateway.config

        def is_configured(self):
            return True

        async def generate(self, **kwargs):
            assert kwargs["task"] == "extraction"
            assert "extract every substantive fact" in kwargs["system"]
            assert "additional_evidence" in kwargs["system"]
            return AIResponse(
                text=json.dumps(extraction),
                provider="test",
                model="test-extraction-model",
                input_tokens=10,
                output_tokens=20,
                metadata={"estimated_cost_usd": 0.0012, "usage_source": "provider"},
            )

    writes: list[tuple[str, dict]] = []

    async def fake_run_write_batch(statements):
        writes.extend((query, params or {}) for query, params in statements)

    async def fake_canonicalize_batch(raw_skills: list[str]):
        assert raw_skills == ["COBOL++"]
        return [(None, 0.42)]

    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(resume_pipeline, "gateway", FakeGateway())
    monkeypatch.setattr(resume_pipeline, "run_write_batch", fake_run_write_batch)
    monkeypatch.setattr(resume_pipeline, "canonicalize_batch", fake_canonicalize_batch)
    monkeypatch.setattr(semantic, "upsert_many", noop)
    monkeypatch.setattr(behavioral, "grant_consent", noop)
    monkeypatch.setattr(episodic, "write_event", noop)

    result = await resume_pipeline.ingest_resume(
        "lossless-person",
        resume_text,
    )

    assert result["status"] == "ok"
    assert result["skipped"] == 1
    assert result["review_queue_size"] == 2
    # COBOL++ is no longer among these. A skill the taxonomy cannot map is now
    # stored as a skill, which is a stronger preservation guarantee than an
    # evidence row: it reaches Core Competencies instead of a leftovers list.
    #
    # Four from the extraction, plus any line of the resume that no record
    # covered: coverage is answered whenever there is something to answer, so
    # what the reading missed is kept as text rather than dropped in silence.
    assert result["additional_evidence"] == 4 + result["preserved_source_lines"]
    assert result["additional_evidence"] >= 4
    assert result["tokens_used"] == 30
    assert result["estimated_cost_usd"] == 0.0012
    assert result["ai_usage"]["extraction"]["model"] == "test-extraction-model"
    assert result["ai_usage"]["canonicalization"]["included"] is False

    evidence_params = [
        params for query, params in writes
        if "MERGE (ae:AdditionalEvidence" in query
    ]
    reasons = {params["reason"] for params in evidence_params}
    data = [json.loads(params["data_json"]) for params in evidence_params]

    assert reasons == {
        "field_not_in_canonical_model:portfolio_projects",
        "achievement_without_written_role",
        "low_title_confidence",
        "model_identified_miscellaneous_evidence",
    }

    # The unmappable skill is written as a Skill node, keyed on what the
    # candidate wrote, with the taxonomy link left absent rather than the whole
    # skill discarded.
    skill_params = [
        params for query, params in writes if "MERGE (s:Skill" in query
    ]
    cobol = next(
        params for params in skill_params if params["skill_name"] == "COBOL++"
    )
    assert cobol["skill_id"] == resume_pipeline._skill_node_id("COBOL++")
    assert cobol["canonical_id"] is None
    assert not any(item.get("skill_raw") == "COBOL++" for item in data)
    assert any(item.get("title_raw") == "Ambiguous Builder" for item in data)
    assert any("portfolio_projects" in item for item in data)
    assert any(item.get("url") == "https://example.test/latency-lab" for item in data)
    assert any(item.get("description") == "Reduced batch processing time by 12 hours." for item in data)
    source_params = next(
        params for query, params in writes if "MERGE (source:ResumeSource" in query
    )
    assert source_params["resume_text"] == resume_text
    assert source_params["resume_fingerprint"] == resume_pipeline._resume_fingerprint(
        source_params["resume_text"]
    )
    assert json.loads(source_params["extraction_json"])["portfolio_projects"]
    assert "resume_text" not in result


@pytest.mark.asyncio
async def test_resume_ingestion_preserves_declared_fields_and_is_idempotent(monkeypatch):
    long_text_a = "A" * 900
    long_text_b = "B" * 900
    extraction = {
        "work_history": [
            {
                "title_raw": "Sr. Data Eng",
                "title_canonical": "Senior Data Engineer",
                "title_confidence": 0.94,
                "employer_raw": "Acme Labs Pvt. Ltd.",
                "employer_canonical": "Acme Labs",
                "employer_confidence": 0.88,
                "start_date": "2020-03",
                "end_date": "2023-11",
                "is_current": False,
                "employment_type": "contract",
                "location_raw": "Pune, India",
                "description": "Built the data platform.",
            },
            {
                "title_raw": "Independent Researcher",
                "title_canonical": "Researcher",
                "title_confidence": 0.91,
                "start_date": "2024",
                "end_date": "present",
                "is_current": True,
                "employment_type": "freelance",
                "location_raw": "Remote",
                "description": "Conducted independent research.",
            },
        ],
        "education": [
                {
                    "institution_raw": "N.I.T. Example",
                    "institution_canonical": "NIT Example",
                "degree_type": "master",
                "field": "Computer Science",
                "start_year": 2017,
                "end_year": 2019,
                "gpa": 9.1,
                "honors": "Gold Medal",
            }
        ],
        "skills": [
            {
                "skill_raw": "Apache Spark",
                "canonical_confidence": 0.93,
                "proficiency_inferred": 0.87,
                "proficiency_confidence": 0.81,
                "years_mentioned": 5.5,
                "context_snippets": ["Scaled Spark jobs to 10 TB/day."],
            }
        ],
        "achievements": [
            {
                "description": "Reduced compute cost by 35%.",
                "metric_type": "percentage",
                "metric_value": 35,
                "metric_unit": "%",
                "context": "Acme platform migration",
                "in_role_sequence": 1,
            }
        ],
        "certifications": [
            {"name": "Cloud Architect", "issuer": "Example Cloud", "year": 2022}
        ],
        "additional_evidence": [
            {"category": "publication", "text": long_text_a, "details": {"doi": "same"}},
            {"category": "publication", "text": long_text_b, "details": {"doi": "same"}},
        ],
    }
    extraction, resume_text = _v2_with_exact_evidence(extraction)

    class FakeGateway:
        config = resume_pipeline.gateway.config
        calls = 0

        def is_configured(self):
            return True

        async def generate(self, **kwargs):
            self.calls += 1
            return AIResponse(
                text=json.dumps(extraction),
                provider="test-provider",
                model="extract-v2",
                input_tokens=101,
                output_tokens=202,
                metadata={"estimated_cost_usd": 0.0042, "usage_source": "provider"},
            )

    writes: list[tuple[str, dict]] = []
    stored_snapshot: dict | None = None

    async def fake_run_write_batch(statements):
        nonlocal stored_snapshot
        writes.extend((query, params or {}) for query, params in statements)
        for query, params in statements:
            params = params or {}
            if "MERGE (source:ResumeSource" in query:
                stored_snapshot = {
                    "current_resume_fingerprint": params["resume_fingerprint"],
                    "source_id": params["source_id"],
                    "resume_text": params["resume_text"],
                    "content_sha256": params["resume_fingerprint"],
                    "extraction_json": params["extraction_json"],
                    "ingestion_summary_json": params["ingestion_summary_json"],
                    "memory_sync_status": "pending",
                }
            if "source.memory_sync_status = $status" in query and stored_snapshot:
                stored_snapshot["memory_sync_status"] = params["status"]

    async def fake_run_query(*args, **kwargs):
        return [dict(stored_snapshot)] if stored_snapshot else []

    async def fake_canonicalize_batch(raw_skills: list[str]):
        return [("skill:apache-spark", 0.97)]

    async def noop(*args, **kwargs):
        return None

    fake_gateway = FakeGateway()
    monkeypatch.setattr(resume_pipeline, "gateway", fake_gateway)
    monkeypatch.setattr(resume_pipeline, "run_query", fake_run_query)
    monkeypatch.setattr(resume_pipeline, "run_write_batch", fake_run_write_batch)
    monkeypatch.setattr(resume_pipeline, "canonicalize_batch", fake_canonicalize_batch)
    monkeypatch.setattr(semantic, "upsert_many", noop)
    monkeypatch.setattr(behavioral, "grant_consent", noop)
    monkeypatch.setattr(episodic, "write_event", noop)

    first = await resume_pipeline.ingest_resume("person-idempotent", resume_text)
    first_writes = list(writes)
    writes.clear()
    second = await resume_pipeline.ingest_resume("person-idempotent", resume_text)
    second_writes = list(writes)

    assert first["status"] == second["status"] == "ok"
    assert fake_gateway.calls == 1
    assert first["reused_snapshot"] is False
    assert second["reused_snapshot"] is True
    assert second["graph_status"] == "unchanged"
    assert second["nodes_created"] == 0
    assert second["edges_created"] == 0
    assert second["tokens_used"] == 0
    assert second["estimated_cost_usd"] == 0.0
    assert len(second_writes) == 11
    assert any(
        "NOT evidence.id IN $written_evidence_ids" in query
        for query, _params in first_writes
    )
    assert not any(
        "NOT evidence.id IN $written_evidence_ids" in query
        for query, _params in second_writes
    )
    assert all(
        "MERGE (" not in query and "CREATE (" not in query
        for query, _ in second_writes
    )
    assert all(
        params["resume_fingerprint"] == first["resume_fingerprint"]
        for _, params in second_writes
    )
    assert first["tokens_used"] == 303
    assert first["estimated_cost_usd"] == 0.0042

    def params_for(records, marker):
        return [params for query, params in records if marker in query]

    first_roles = params_for(first_writes, "MERGE (r:Role")
    assert len(first_roles) == 2
    assert first_roles[0]["end_date_raw"] == "2023-11"
    assert first_roles[0]["end_date"] == "2023-11-01"
    assert first_roles[0]["location_raw"] == "Pune, India"
    assert first_roles[0]["title_confidence"] == 0.94
    assert first_roles[0]["employer_confidence"] == 0.88
    assert first_roles[1]["employer_id"] is None
    assert all(row["employer_id"] != "employer:unknown" for row in first_roles)

    first_degrees = params_for(first_writes, "MERGE (d:Degree")
    assert len(first_degrees) == 1
    assert first_degrees[0]["institution_raw"] == "N.I.T. Example"
    assert first_degrees[0]["institution_canonical"] == "NIT Example"
    assert first_degrees[0]["gpa"] == 9.1

    first_achievements = params_for(first_writes, "MERGE (a:Achievement")
    assert len(first_achievements) == 1
    assert first_achievements[0]["in_role_sequence"] == 1
    assert first_achievements[0]["context"] == "Acme platform migration"

    skill = params_for(first_writes, "MERGE (s:Skill")[0]
    assert skill["extraction_canon_conf"] == 0.93
    assert skill["canon_conf"] == 0.97
    assert skill["proficiency"] == 0.87
    assert skill["confidence"] == 0.81
    assert skill["years"] == 5.5
    assert json.loads(skill["context_snippets_json"]) == ["Scaled Spark jobs to 10 TB/day."]

    cert = params_for(first_writes, "MERGE (c:Certification")[0]
    assert cert["year"] == 2022
    assert cert["cert_id"].startswith("certification:")

    evidence = params_for(first_writes, "MERGE (ae:AdditionalEvidence")
    assert [row["text"] for row in evidence] == [long_text_a, long_text_b]
    assert len({row["data_hash"] for row in evidence}) == 2
    assert len({row["evidence_id"] for row in evidence}) == 2
    assert stored_snapshot is not None
    assert stored_snapshot["resume_text"] == resume_text
    assert resume_pipeline._resume_fingerprint(stored_snapshot["resume_text"]) == first[
        "resume_fingerprint"
    ]

    retry_safe_queries = "\n".join(query for query, _ in first_writes)
    assert "CREATE (r:Role" not in retry_safe_queries
    assert "CREATE (d:Degree" not in retry_safe_queries
    assert "CREATE (a:Achievement" not in retry_safe_queries
    pointer_writes = params_for(first_writes, "current_resume_fingerprint")
    assert pointer_writes[-1]["resume_fingerprint"] == first["resume_fingerprint"]
    assert "HAS_SKILL {source: 'resume'}" in retry_safe_queries
    assert "HAS_CERTIFICATION {source: 'resume'}" in retry_safe_queries


@pytest.mark.asyncio
async def test_snapshot_is_reloaded_after_person_guard_before_reuse(monkeypatch):
    extraction, resume_text = _v2_with_exact_evidence({
        "work_history": [
            {
                "title_raw": "Platform Engineer",
                "title_canonical": "Platform Engineer",
                "title_confidence": 0.95,
                "employer_raw": "Acme",
                "employer_canonical": "Acme",
                "employer_confidence": 0.95,
                "start_date": "2021",
                "end_date": "present",
                "is_current": True,
                "description": "Built platform services.",
            }
        ],
    })
    fingerprint = resume_pipeline._resume_fingerprint(resume_text)
    stale_snapshot = {
        "current_resume_fingerprint": fingerprint,
        "source_id": resume_pipeline._stable_id("resume-source", "concurrent-person"),
        "resume_text": resume_text,
        "content_sha256": fingerprint,
        "extraction_json": json.dumps(extraction),
        "ingestion_summary_json": json.dumps({"nodes_created": 1, "edges_created": 1}),
        "memory_sync_status": "synced",
    }
    state = {"guard_entered": False, "write_batches": 0}

    @asynccontextmanager
    async def graph_changed_before_guard(_person_id):
        state["guard_entered"] = True
        yield

    async def fake_run_query(cypher, parameters=None):
        if "deleted_at" in cypher:
            return []
        if "HAS_RESUME_SOURCE" in cypher and not state["guard_entered"]:
            return [dict(stale_snapshot)]
        return []

    async def fake_run_write_batch(_statements):
        state["write_batches"] += 1

    class GenerationStarted(RuntimeError):
        pass

    class FakeGateway:
        config = resume_pipeline.gateway.config

        def is_configured(self):
            return True

        async def generate(self, **_kwargs):
            raise GenerationStarted

    monkeypatch.setattr(
        resume_pipeline.semantic_memory,
        "person_ingestion_guard",
        graph_changed_before_guard,
    )
    monkeypatch.setattr(resume_pipeline, "run_query", fake_run_query)
    monkeypatch.setattr(resume_pipeline, "run_write_batch", fake_run_write_batch)
    monkeypatch.setattr(resume_pipeline, "gateway", FakeGateway())

    with pytest.raises(GenerationStarted):
        await resume_pipeline.ingest_resume("concurrent-person", resume_text)

    assert state["write_batches"] == 0


@pytest.mark.asyncio
async def test_concurrent_first_uploads_commit_only_one_same_fingerprint_graph(
    monkeypatch,
):
    resume_text = (
        "Senior Backend Engineer and Platform Engineer at Acme from 2021 to present. "
        "Built reliable platform services and APIs for internal teams."
    )

    def extraction(title: str) -> dict:
        return {
            "contract_version": resume_pipeline.RUNTIME_EXTRACTION_CONTRACT,
            "work_history": [{
                "title_raw": title,
                "title_canonical": title,
                "title_confidence": 0.95,
                "employer_raw": "Acme",
                "employer_canonical": "Acme",
                "employer_confidence": 0.95,
                "start_date": "2021",
                "end_date": "present",
                "is_current": True,
                "description": "Built reliable platform services and APIs for internal teams.",
                "source_evidence": [resume_text],
            }],
            "education": [],
            "skills": [],
            "achievements": [],
            "certifications": [],
            "additional_evidence": [],
        }

    extractions = (
        extraction("Senior Backend Engineer"),
        extraction("Platform Engineer"),
    )
    generation_barrier = asyncio.Event()
    person_lock = asyncio.Lock()
    stored_snapshot: dict | None = None
    source_commit_batches = []

    class FakeGateway:
        config = resume_pipeline.gateway.config

        def __init__(self):
            self.calls = 0

        def is_configured(self):
            return True

        async def generate(self, **_kwargs):
            index = self.calls
            self.calls += 1
            if self.calls == 2:
                generation_barrier.set()
            await generation_barrier.wait()
            return AIResponse(
                text=json.dumps(extractions[index]),
                provider="test-provider",
                model=f"extract-{index}",
                input_tokens=10,
                output_tokens=20,
            )

    @asynccontextmanager
    async def serialized_guard(_person_id):
        async with person_lock:
            yield

    async def fake_run_query(cypher, parameters=None):
        if "deleted_at" in cypher:
            return []
        if "HAS_RESUME_SOURCE" in cypher and stored_snapshot is not None:
            return [dict(stored_snapshot)]
        return []

    async def fake_run_write_batch(statements):
        nonlocal stored_snapshot
        source_statement = next(
            (
                (query, params or {})
                for query, params in statements
                if "MERGE (source:ResumeSource" in query
            ),
            None,
        )
        if source_statement is not None:
            source_commit_batches.append(statements)
            params = source_statement[1]
            stored_snapshot = {
                "current_resume_fingerprint": params["resume_fingerprint"],
                "source_id": params["source_id"],
                "resume_text": params["resume_text"],
                "content_sha256": params["resume_fingerprint"],
                "extraction_json": params["extraction_json"],
                "ingestion_summary_json": params["ingestion_summary_json"],
                "memory_sync_status": "pending",
            }
        for query, params in statements:
            if "source.memory_sync_status = $status" in query and stored_snapshot:
                stored_snapshot["memory_sync_status"] = (params or {})["status"]

    async def noop(*args, **kwargs):
        return None

    fake_gateway = FakeGateway()
    monkeypatch.setattr(resume_pipeline, "gateway", fake_gateway)
    monkeypatch.setattr(
        resume_pipeline.semantic_memory,
        "person_ingestion_guard",
        serialized_guard,
    )
    monkeypatch.setattr(resume_pipeline, "run_query", fake_run_query)
    monkeypatch.setattr(resume_pipeline, "run_write_batch", fake_run_write_batch)
    monkeypatch.setattr(semantic, "upsert_many", noop)
    monkeypatch.setattr(episodic, "write_event", noop)

    results = await asyncio.gather(
        resume_pipeline.ingest_resume("concurrent-first-upload", resume_text),
        resume_pipeline.ingest_resume("concurrent-first-upload", resume_text),
    )

    assert fake_gateway.calls == 2
    assert len(source_commit_batches) == 1
    assert [result["reused_snapshot"] for result in results].count(True) == 1
    concurrent_result = next(result for result in results if result["reused_snapshot"])
    assert concurrent_result["concurrent_reuse"] is True
    assert concurrent_result["graph_status"] == "unchanged"
    assert concurrent_result["nodes_created"] == 0
    assert concurrent_result["edges_created"] == 0
    assert concurrent_result["tokens_used"] == 30


@pytest.mark.asyncio
async def test_stale_ui_upload_is_rejected_before_ai_extraction(monkeypatch):
    class FakeGateway:
        config = resume_pipeline.gateway.config
        calls = 0

        def is_configured(self):
            return True

        async def generate(self, **_kwargs):
            self.calls += 1
            raise AssertionError("a stale upload must not call the extraction model")

    async def fake_run_query(cypher, _parameters=None):
        if "current_resume_upload_order" in cypher:
            return [{"current_resume_upload_order": 20}]
        return []

    writes = []

    async def fake_batch(statements):
        writes.append(statements)

    fake_gateway = FakeGateway()
    monkeypatch.setattr(resume_pipeline, "gateway", fake_gateway)
    monkeypatch.setattr(resume_pipeline, "run_query", fake_run_query)
    monkeypatch.setattr(resume_pipeline, "run_write_batch", fake_batch)

    result = await resume_pipeline.ingest_resume(
        "ordered-person",
        "Older resume selection",
        upload_order=19,
    )

    assert result["status"] == "superseded"
    assert result["reason"] == "newer_resume_upload_committed"
    assert result["upload_order"] == 19
    assert result["current_upload_order"] == 20
    assert result["graph_status"] == "unchanged"
    assert result["tokens_used"] == 0
    assert fake_gateway.calls == 0
    assert writes == []


@pytest.mark.asyncio
async def test_upload_order_is_rechecked_before_graph_commit(monkeypatch):
    extraction, resume_text = _v2_with_exact_evidence({
        "work_history": [{
            "title_raw": "Platform Engineer",
            "title_canonical": "Platform Engineer",
            "title_confidence": 0.95,
            "employer_raw": "Acme",
            "employer_canonical": "Acme",
            "employer_confidence": 0.95,
            "start_date": "2021",
            "end_date": "present",
            "is_current": True,
            "description": "Built platform services.",
        }],
    })

    class FakeGateway:
        config = resume_pipeline.gateway.config

        def is_configured(self):
            return True

        async def generate(self, **_kwargs):
            return AIResponse(
                text=json.dumps(extraction),
                provider="test-provider",
                model="extract-v2",
                input_tokens=10,
                output_tokens=20,
            )

    order_reads = 0

    async def fake_run_query(cypher, _parameters=None):
        nonlocal order_reads
        if "current_resume_upload_order" in cypher:
            order_reads += 1
            return [{"current_resume_upload_order": 10 if order_reads == 1 else 30}]
        return []

    graph_batches = []

    async def fake_batch(statements):
        graph_batches.append(statements)

    monkeypatch.setattr(resume_pipeline, "gateway", FakeGateway())
    monkeypatch.setattr(resume_pipeline, "run_query", fake_run_query)
    monkeypatch.setattr(resume_pipeline, "run_write_batch", fake_batch)

    result = await resume_pipeline.ingest_resume(
        "ordered-person",
        resume_text,
        upload_order=20,
    )

    assert order_reads == 2
    assert result["status"] == "superseded"
    assert result["upload_order"] == 20
    assert result["current_upload_order"] == 30
    assert result["tokens_used"] == 30
    assert result["graph_status"] == "unchanged"
    assert graph_batches == []


@pytest.mark.parametrize(
    ("upload_order", "state", "expected"),
    [
        (None, {"current_resume_upload_order": 1}, "missing_resume_upload_order"),
        (-1, {}, "invalid_resume_upload_order"),
        (0, {}, "invalid_resume_upload_order"),
        (1.5, {}, "invalid_resume_upload_order"),
        (True, {}, "invalid_resume_upload_order"),
        (6, {"latest_resume_upload_order": 5}, "unreserved_resume_upload_order"),
        (
            5,
            {
                "latest_resume_upload_order": 5,
                "current_resume_upload_order": 5,
                "current_resume_fingerprint": "different",
            },
            "resume_upload_order_conflict",
        ),
    ],
)
def test_resume_upload_order_validation(upload_order, state, expected):
    assert resume_pipeline._resume_upload_conflict_reason(
        upload_order=upload_order,
        resume_fingerprint="requested",
        state=state,
    ) == expected


def test_resume_reservation_is_bound_to_the_identity_epoch():
    assert resume_pipeline._resume_upload_conflict_reason(
        upload_order=1,
        resume_fingerprint="requested",
        identity_epoch=2,
        state={
            "latest_resume_upload_order": 1,
            "latest_resume_identity_epoch": 1,
        },
    ) == "resume_identity_epoch_conflict"


@pytest.mark.asyncio
async def test_server_reservations_are_monotonic_per_person(monkeypatch):
    state = {
        "current_resume_upload_order": 4,
        "current_resume_fingerprint": "current",
        "latest_resume_upload_order": 7,
    }
    writes = []

    async def fake_run_query(_cypher, _parameters=None):
        return []

    async def fake_write(query, parameters=None):
        writes.append((query, parameters))
        state["latest_resume_upload_order"] = max(
            state["latest_resume_upload_order"],
            state["current_resume_upload_order"],
        ) + 1
        return [{"upload_order": state["latest_resume_upload_order"]}]

    monkeypatch.setattr(resume_pipeline, "run_query", fake_run_query)
    monkeypatch.setattr(resume_pipeline, "run_write", fake_write)

    first = await resume_pipeline.reserve_resume_upload_order("reservation-person")
    second = await resume_pipeline.reserve_resume_upload_order("reservation-person")

    assert (first, second) == (8, 9)
    assert state["latest_resume_upload_order"] == 9
    assert len(writes) == 2


@pytest.mark.asyncio
async def test_higher_order_exact_reuse_blocks_intermediate_and_equal_conflicts(
    monkeypatch,
):
    extraction, resume_text = _v2_with_exact_evidence({
        "work_history": [{
            "title_raw": "Platform Engineer",
            "title_canonical": "Platform Engineer",
            "title_confidence": 0.95,
            "employer_raw": "Acme",
            "employer_canonical": "Acme",
            "employer_confidence": 0.95,
            "start_date": "2021",
            "end_date": "present",
            "is_current": True,
            "description": "Built platform services.",
        }],
    })
    state: dict = {"latest_resume_upload_order": 20}
    snapshot: dict | None = None

    class FakeGateway:
        config = resume_pipeline.gateway.config
        calls = 0

        def is_configured(self):
            return True

        async def generate(self, **_kwargs):
            self.calls += 1
            return AIResponse(
                text=json.dumps(extraction),
                provider="test-provider",
                model="extract-v2",
                input_tokens=10,
                output_tokens=20,
            )

    async def fake_run_query(cypher, parameters=None):
        if "latest_resume_upload_order" in cypher:
            return [dict(state)]
        if "HAS_RESUME_SOURCE" in cypher and snapshot is not None:
            if parameters["resume_fingerprint"] == state.get(
                "current_resume_fingerprint"
            ):
                return [dict(snapshot)]
        return []

    async def fake_batch(statements):
        nonlocal snapshot
        for query, params in statements:
            params = params or {}
            if "MERGE (source:ResumeSource" in query:
                state["current_resume_upload_order"] = params["upload_order"]
                state["current_resume_fingerprint"] = params["resume_fingerprint"]
                snapshot = {
                    "current_resume_fingerprint": params["resume_fingerprint"],
                    "source_id": params["source_id"],
                    "resume_text": params["resume_text"],
                    "content_sha256": params["resume_fingerprint"],
                    "extraction_json": params["extraction_json"],
                    "ingestion_summary_json": params["ingestion_summary_json"],
                    "memory_sync_status": "synced",
                }
            if "has_source.upload_order = $upload_order" in query:
                state["current_resume_upload_order"] = params["upload_order"]

    async def noop(*_args, **_kwargs):
        return None

    fake_gateway = FakeGateway()
    monkeypatch.setattr(resume_pipeline, "gateway", fake_gateway)
    monkeypatch.setattr(resume_pipeline, "run_query", fake_run_query)
    monkeypatch.setattr(resume_pipeline, "run_write_batch", fake_batch)
    monkeypatch.setattr(semantic, "upsert_many", noop)
    monkeypatch.setattr(episodic, "write_event", noop)

    first = await resume_pipeline.ingest_resume(
        "ordered-reuse", resume_text, upload_order=10
    )
    higher_repeat = await resume_pipeline.ingest_resume(
        "ordered-reuse", resume_text, upload_order=20
    )
    equal_repeat = await resume_pipeline.ingest_resume(
        "ordered-reuse", resume_text, upload_order=20
    )
    equal_conflict = await resume_pipeline.ingest_resume(
        "ordered-reuse", resume_text + " different", upload_order=20
    )
    intermediate = await resume_pipeline.ingest_resume(
        "ordered-reuse", resume_text + " older", upload_order=15
    )

    assert first["status"] == "ok"
    assert higher_repeat["reused_snapshot"] is True
    assert higher_repeat["upload_order"] == 20
    assert equal_repeat["reused_snapshot"] is True
    assert equal_conflict["reason"] == "resume_upload_order_conflict"
    assert intermediate["reason"] == "newer_resume_upload_committed"
    assert state["current_resume_upload_order"] == 20
    assert state["current_resume_fingerprint"] == first["resume_fingerprint"]
    assert fake_gateway.calls == 1


@pytest.mark.asyncio
async def test_highest_reserved_order_wins_when_extraction_finishes_first(
    monkeypatch,
):
    def resume(title: str):
        return _v2_with_exact_evidence({
            "work_history": [{
                "title_raw": title,
                "title_canonical": title,
                "title_confidence": 0.95,
                "employer_raw": "Acme",
                "employer_canonical": "Acme",
                "employer_confidence": 0.95,
                "start_date": "2021",
                "end_date": "present",
                "is_current": True,
                "description": f"Worked as {title}.",
            }],
        })

    lower_extraction, lower_text = resume("Platform Engineer")
    higher_extraction, higher_text = resume("Principal Engineer")
    lower_started = asyncio.Event()
    higher_committed = asyncio.Event()
    person_lock = asyncio.Lock()
    state = {
        "latest_resume_upload_order": 20,
        "current_resume_upload_order": None,
        "current_resume_fingerprint": None,
    }
    source_batches = []

    class FakeGateway:
        config = resume_pipeline.gateway.config
        calls = 0

        def is_configured(self):
            return True

        async def generate(self, **kwargs):
            self.calls += 1
            if lower_text in kwargs["user"]:
                lower_started.set()
                await higher_committed.wait()
                payload = lower_extraction
            else:
                await lower_started.wait()
                payload = higher_extraction
            return AIResponse(
                text=json.dumps(payload),
                provider="test-provider",
                model="extract-v2",
                input_tokens=10,
                output_tokens=20,
            )

    @asynccontextmanager
    async def serialized_guard(_person_id):
        async with person_lock:
            yield

    async def fake_run_query(cypher, _parameters=None):
        if "latest_resume_upload_order" in cypher:
            return [dict(state)]
        return []

    async def fake_batch(statements):
        source = next(
            (
                (query, params or {})
                for query, params in statements
                if "MERGE (source:ResumeSource" in query
            ),
            None,
        )
        if source is not None:
            source_batches.append(statements)
            params = source[1]
            state["current_resume_upload_order"] = params["upload_order"]
            state["current_resume_fingerprint"] = params["resume_fingerprint"]
            if params["upload_order"] == 20:
                higher_committed.set()

    async def noop(*_args, **_kwargs):
        return None

    fake_gateway = FakeGateway()
    monkeypatch.setattr(resume_pipeline, "gateway", fake_gateway)
    monkeypatch.setattr(
        resume_pipeline.semantic_memory,
        "person_ingestion_guard",
        serialized_guard,
    )
    monkeypatch.setattr(resume_pipeline, "run_query", fake_run_query)
    monkeypatch.setattr(resume_pipeline, "run_write_batch", fake_batch)
    monkeypatch.setattr(semantic, "upsert_many", noop)
    monkeypatch.setattr(episodic, "write_event", noop)

    lower, higher = await asyncio.gather(
        resume_pipeline.ingest_resume(
            "reverse-completion", lower_text, upload_order=10
        ),
        resume_pipeline.ingest_resume(
            "reverse-completion", higher_text, upload_order=20
        ),
    )

    assert higher["status"] == "ok"
    assert lower["status"] == "superseded"
    assert lower["reason"] == "newer_resume_upload_committed"
    assert lower["tokens_used"] == 30
    assert len(source_batches) == 1
    assert state["current_resume_upload_order"] == 20
    assert state["current_resume_fingerprint"] == higher["resume_fingerprint"]
    assert fake_gateway.calls == 2


@pytest.mark.asyncio
async def test_changed_resume_upserts_stable_records_and_prunes_stale_snapshot(
    monkeypatch,
):
    first_extraction, first_text = _v2_with_exact_evidence({
        "work_history": [
            {
                "title_raw": "Platform Engineer",
                "title_canonical": "Platform Engineer",
                "title_confidence": 0.95,
                "employer_raw": "Acme",
                "employer_canonical": "Acme",
                "employer_confidence": 0.94,
                "start_date": "2021-01",
                "end_date": "present",
                "is_current": True,
                "description": "Built platform APIs.",
            },
            {
                "title_raw": "Software Engineer",
                "title_canonical": "Software Engineer",
                "title_confidence": 0.93,
                "employer_raw": "Earlier Co",
                "employer_canonical": "Earlier Co",
                "employer_confidence": 0.92,
                "start_date": "2018-01",
                "end_date": "2020-12",
                "is_current": False,
                "description": "Built services.",
            },
        ],
        "education": [],
        "skills": [],
        "achievements": [],
        "certifications": [],
        "additional_evidence": [],
    })
    updated_extraction, updated_text = _v2_with_exact_evidence({
        "work_history": [{
            "title_raw": "Platform Engineer",
            "title_canonical": "Platform Engineer",
            "title_confidence": 0.97,
            "employer_raw": "Acme",
            "employer_canonical": "Acme",
            "employer_confidence": 0.96,
            "start_date": "2021-01",
            "end_date": "present",
            "is_current": True,
            "description": "Built platform APIs and event-driven queues.",
        }],
        "education": [],
        "skills": [],
        "achievements": [],
        "certifications": [],
        "additional_evidence": [],
    })

    class FakeGateway:
        config = resume_pipeline.gateway.config

        def __init__(self):
            self.responses = iter((first_extraction, updated_extraction))

        def is_configured(self):
            return True

        async def generate(self, **kwargs):
            return AIResponse(
                text=json.dumps(next(self.responses)),
                provider="test-provider",
                model="extract-v2",
                input_tokens=10,
                output_tokens=20,
            )

    batches = []

    async def fake_batch(statements):
        batches.append(statements)

    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(resume_pipeline, "gateway", FakeGateway())
    monkeypatch.setattr(resume_pipeline, "run_write_batch", fake_batch)
    monkeypatch.setattr(semantic, "upsert_many", noop)
    monkeypatch.setattr(behavioral, "grant_consent", noop)
    monkeypatch.setattr(episodic, "write_event", noop)

    first = await resume_pipeline.ingest_resume(
        "replace-person", first_text, upload_order=100
    )
    updated = await resume_pipeline.ingest_resume(
        "replace-person", updated_text, upload_order=101
    )

    graph_batches = [
        batch
        for batch in batches
        if any("MERGE (source:ResumeSource" in query for query, _ in batch)
    ]
    assert len(graph_batches) == 2
    first_roles = [
        params for query, params in graph_batches[0] if "MERGE (r:Role" in query
    ]
    updated_roles = [
        params for query, params in graph_batches[1] if "MERGE (r:Role" in query
    ]
    assert first["resume_fingerprint"] != updated["resume_fingerprint"]
    assert first_roles[0]["role_id"] == updated_roles[0]["role_id"]
    assert updated_roles[0]["description"] == (
        "Built platform APIs and event-driven queues."
    )
    first_source = next(
        params
        for query, params in graph_batches[0]
        if "MERGE (source:ResumeSource" in query
    )
    updated_source = next(
        params
        for query, params in graph_batches[1]
        if "MERGE (source:ResumeSource" in query
    )
    assert first_source["source_id"] == updated_source["source_id"]
    assert first_source["upload_order"] == 100
    assert updated_source["upload_order"] == 101
    assert first["upload_order"] == 100
    assert updated["upload_order"] == 101
    replacement_queries = "\n".join(query for query, _ in graph_batches[1])
    assert "r.title_embedding    = null" in replacement_queries
    assert "p.embedding = null" in replacement_queries
    assert "stale_roles" in replacement_queries
    assert "stale_achievements" in replacement_queries
    assert "stale_degrees" in replacement_queries
    assert "stale_evidence" in replacement_queries
    assert "remaining_owners" in replacement_queries
    assert "legacy_unversioned" in replacement_queries
    legacy_params = next(
        params
        for query, params in graph_batches[1]
        if "legacy_unversioned" in query
    )
    assert "legacy_uuid_pattern" in legacy_params


@pytest.mark.asyncio
async def test_resume_parse_failure_returns_billed_usage(monkeypatch):
    class MalformedGateway:
        config = resume_pipeline.gateway.config

        def is_configured(self):
            return True

        async def generate(self, **kwargs):
            return AIResponse(
                text='{"work_history": [{"title_raw": "truncated"}',
                provider="test-provider",
                model="extract-v2",
                input_tokens=70,
                output_tokens=11,
                metadata={"estimated_cost_usd": 0.0027, "usage_source": "provider"},
            )

    monkeypatch.setattr(resume_pipeline, "gateway", MalformedGateway())

    result = await resume_pipeline.ingest_resume("malformed-person", "resume")

    assert result["status"] == "error"
    assert result["reason"] == "extraction_parse_failed"
    assert result["tokens_used"] == 81
    assert result["estimated_cost_usd"] == 0.0027
    assert result["ai_usage"]["extraction"]["provider"] == "test-provider"
    assert result["ai_usage"]["canonicalization"]["included"] is False


@pytest.mark.asyncio
async def test_fresh_provider_output_requires_contract_version(monkeypatch):
    extraction = {
        "work_history": [],
        "education": [],
        "skills": [],
        "achievements": [],
        "certifications": [],
        "additional_evidence": [],
    }

    class VersionlessGateway:
        config = resume_pipeline.gateway.config

        def is_configured(self):
            return True

        async def generate(self, **kwargs):
            return AIResponse(
                text=json.dumps(extraction),
                provider="test-provider",
                model="extract-v2",
            )

    writes = []

    async def unexpected_write(statements):
        writes.append(statements)

    monkeypatch.setattr(resume_pipeline, "gateway", VersionlessGateway())
    monkeypatch.setattr(resume_pipeline, "run_write_batch", unexpected_write)

    result = await resume_pipeline.ingest_resume("missing-contract", "Resume")

    assert result["status"] == "error"
    assert result["reason"] == "extraction_contract_failed"
    contract = result["validation"]["contract"]
    assert contract["mode"] == "enforced"
    assert {
        (error["path"], error["code"])
        for error in contract["errors"]
    } == {("$.contract_version", "missing_field")}
    assert result["validation"]["correlation"]["status"] == "not_run"
    assert writes == []


@pytest.mark.asyncio
async def test_resume_graph_failure_aborts_before_memory_sync(monkeypatch):
    extraction = {
        "work_history": [{
            "title_raw": "Platform Engineer",
            "title_canonical": "Platform Engineer",
            "title_confidence": 0.95,
            "is_current": True,
        }],
        "education": [],
        "skills": [],
        "achievements": [],
        "certifications": [],
    }
    extraction, resume_text = _v2_with_exact_evidence(extraction)

    class FakeGateway:
        config = resume_pipeline.gateway.config
        calls = 0

        def is_configured(self):
            return True

        async def generate(self, **kwargs):
            return AIResponse(text=json.dumps(extraction), provider="test", model="test")

    batches = []
    memory_called = False

    async def failing_batch(statements):
        batches.append(statements)
        raise RuntimeError("injected transactional failure")

    async def unexpected_memory_call(*args, **kwargs):
        nonlocal memory_called
        memory_called = True

    fake_gateway = FakeGateway()
    monkeypatch.setattr(resume_pipeline, "gateway", fake_gateway)
    monkeypatch.setattr(resume_pipeline, "run_write_batch", failing_batch)
    monkeypatch.setattr(semantic, "upsert_many", unexpected_memory_call)

    with pytest.raises(RuntimeError, match="transactional failure"):
        await resume_pipeline.ingest_resume("atomic-person", resume_text)

    assert len(batches) == 1
    assert any("current_resume_fingerprint" in query for query, _ in batches[0])
    assert "HAS_RESUME_SOURCE" in batches[0][-1][0]
    assert memory_called is False


@pytest.mark.asyncio
async def test_resume_memory_replace_source_is_uncapped_and_reported(monkeypatch):
    skill_names = [f"Skill {index}" for index in range(35)]
    extraction = {
        "work_history": [],
        "education": [],
        "skills": [
            {
                "skill_raw": name,
                "canonical_confidence": 0.95,
                "proficiency_inferred": 0.8,
                "proficiency_confidence": 0.9,
                "context_snippets": [],
            }
            for name in skill_names
        ],
        "achievements": [],
        "certifications": [],
    }
    extraction, resume_text = _v2_with_exact_evidence(extraction)

    class FakeGateway:
        config = resume_pipeline.gateway.config

        def is_configured(self):
            return True

        async def generate(self, **kwargs):
            return AIResponse(text=json.dumps(extraction), provider="test", model="test")

    semantic_calls = []

    graph_batches = []

    async def fake_batch(statements):
        graph_batches.append(statements)

    async def fake_canonicalize(raw_skills):
        return [
            (f"skill:test-{index}", 0.99)
            for index, _ in enumerate(raw_skills)
        ]

    async def fake_upsert(person_id, facts, **kwargs):
        semantic_calls.append((person_id, facts, kwargs))

    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(resume_pipeline, "gateway", FakeGateway())
    monkeypatch.setattr(resume_pipeline, "run_write_batch", fake_batch)
    monkeypatch.setattr(resume_pipeline, "canonicalize_batch", fake_canonicalize)
    monkeypatch.setattr(semantic, "upsert_many", fake_upsert)
    monkeypatch.setattr(behavioral, "grant_consent", noop)
    monkeypatch.setattr(episodic, "write_event", noop)

    result = await resume_pipeline.ingest_resume("memory-person", resume_text)

    assert result["memory_sync"] == {"status": "synced"}
    assert any(
        "current_resume_fingerprint" in query
        for query, _ in graph_batches[0]
    )
    assert "source.memory_sync_status = $status" in graph_batches[1][0][0]
    assert len(semantic_calls) == 1
    person_id, facts, kwargs = semantic_calls[0]
    assert person_id == "memory-person"
    assert kwargs == {"source": "resume_pipeline", "replace_source": True}
    assert [fact["fact_value"] for fact in facts if fact["fact_type"] == "skills"] == skill_names


@pytest.mark.asyncio
async def test_resume_memory_failure_returns_explicit_partial_status(monkeypatch, caplog):
    extraction = {
        "work_history": [],
        "education": [],
        "skills": [],
        "achievements": [],
        "certifications": [],
        "additional_evidence": [{
            "category": "other",
            "text": "Resume memory synchronization test.",
            "details": {},
        }],
    }
    extraction, resume_text = _v2_with_exact_evidence(
        extraction,
        fallback_resume="Resume memory synchronization test.",
    )

    class FakeGateway:
        config = resume_pipeline.gateway.config

        def is_configured(self):
            return True

        async def generate(self, **kwargs):
            return AIResponse(text=json.dumps(extraction), provider="test", model="test")

    async def fake_batch(statements):
        return None

    async def failing_memory(*args, **kwargs):
        raise RuntimeError("memory unavailable")

    monkeypatch.setattr(resume_pipeline, "gateway", FakeGateway())
    monkeypatch.setattr(resume_pipeline, "run_write_batch", fake_batch)
    monkeypatch.setattr(semantic, "upsert_many", failing_memory)

    result = await resume_pipeline.ingest_resume("memory-warning", resume_text)

    assert result["status"] == "partial"
    assert result["graph_status"] == "committed"
    assert result["memory_sync"]["status"] == "failed"
    assert result["memory_sync"]["retryable"] is True
    assert "semantic memory" in result["memory_sync"]["message"]
    assert "memory unavailable" not in result["memory_sync"]["message"]
    assert "memory unavailable" not in caplog.text


@pytest.mark.asyncio
async def test_partial_snapshot_retry_replays_memory_without_calling_ai(monkeypatch):
    resume_text = "Platform Engineer from 2020 to present. Python."
    fingerprint = resume_pipeline._resume_fingerprint(resume_text)
    extraction = {
        "work_history": [{
            "title_raw": "Platform Engineer",
            "title_canonical": "Platform Engineer",
            "start_date": "2020",
            "end_date": "present",
            "is_current": True,
        }],
        "education": [],
        "skills": [{"skill_raw": "Python"}],
        "achievements": [],
        "certifications": [],
    }
    source_id = resume_pipeline._stable_id("resume-source", "partial-person")
    snapshot = {
        "current_resume_fingerprint": fingerprint,
        "source_id": source_id,
        "resume_text": resume_text,
        "content_sha256": fingerprint,
        "extraction_json": json.dumps(extraction),
        "ingestion_summary_json": json.dumps({"skills_extracted": 1}),
        "memory_sync_status": "failed",
    }

    class NoCallGateway:
        config = resume_pipeline.gateway.config

        def is_configured(self):
            return True

        async def generate(self, **kwargs):
            raise AssertionError("AI extraction must not run for a retained snapshot")

    semantic_calls = []
    status_writes = []

    async def existing_snapshot(*args, **kwargs):
        return [snapshot]

    async def fake_upsert(person_id, facts, **kwargs):
        semantic_calls.append((person_id, facts, kwargs))

    async def fake_batch(statements):
        status_writes.extend(statements)

    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(resume_pipeline, "gateway", NoCallGateway())
    monkeypatch.setattr(resume_pipeline, "run_query", existing_snapshot)
    monkeypatch.setattr(resume_pipeline, "run_write_batch", fake_batch)
    monkeypatch.setattr(semantic, "upsert_many", fake_upsert)
    monkeypatch.setattr(behavioral, "grant_consent", noop)
    monkeypatch.setattr(episodic, "write_event", noop)

    result = await resume_pipeline.ingest_resume("partial-person", resume_text)

    assert result["status"] == "ok"
    assert result["reused_snapshot"] is True
    assert result["graph_status"] == "unchanged"
    assert result["memory_sync"] == {"status": "synced", "operation": "replayed"}
    assert result["validation"]["status"] == "passed_legacy_unverified"
    assert result["validation"]["contract"]["mode"] == "legacy_import"
    assert result["validation"]["correlation"]["mode"] == "legacy_import"
    assert result["tokens_used"] == 0
    assert len(semantic_calls) == 1
    status_statement = next(
        statement
        for statement in status_writes
        if "source.memory_sync_status = $status" in statement[0]
    )
    assert status_statement[1] == {"source_id": source_id, "status": "synced"}


@pytest.mark.asyncio
async def test_canonicalizer_bounds_concurrency_and_aggregates_fallback_usage(monkeypatch):
    class FakeGateway:
        active = 0
        max_active = 0

        async def generate_json(self, **kwargs):
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            try:
                await asyncio.sleep(0.01)
                user = kwargs["user"]
                response = AIResponse(
                    text="{}",
                    provider="canonical-provider",
                    model="canonical-model",
                    input_tokens=4,
                    output_tokens=2,
                    metadata={
                        "estimated_cost_usd": 0.001,
                        "usage_source": "provider",
                    },
                )
                if "Parse Skill" in user:
                    raise ProviderResponseError(
                        "invalid JSON",
                        response=response,
                    )
                if "Reject Skill" in user:
                    return {"canonical_id": "", "confidence": 0.2}, response
                return {
                    "canonical_id": "skill:python",
                    "confidence": 0.92,
                }, response
            finally:
                self.active -= 1

    gateway_double = FakeGateway()
    monkeypatch.setattr(canonicalizer, "gateway", gateway_double)
    monkeypatch.setattr(canonicalizer, "exact_match", lambda value: None)
    monkeypatch.setattr(canonicalizer, "_build_alias_list", lambda: [])
    monkeypatch.setattr(canonicalizer, "CANONICALIZATION_MAX_CONCURRENCY", 2)

    skills = [
        "Unknown Skill 1",
        "Unknown Skill 2",
        "Parse Skill",
        "Unknown Skill 3",
        "Reject Skill",
    ]
    result = await canonicalizer.canonicalize_batch(skills)

    assert isinstance(result, list)
    assert gateway_double.max_active == 2
    assert result == [
        ("skill:python", 0.8),
        ("skill:python", 0.8),
        (None, 0.0),
        ("skill:python", 0.8),
        (None, 0.2),
    ]
    assert result.ai_usage["calls"] == 5
    assert result.ai_usage["total_tokens"] == 30
    assert result.ai_usage["estimated_cost_usd"] == 0.005
    assert result.ai_usage["outcomes"] == {
        "llm_match": 3,
        "llm_parse_failed": 1,
        "llm_rejected": 1,
    }
    assert len(result.ai_usage["responses"]) == 5


@pytest.mark.asyncio
async def test_canonicalizer_rejects_non_finite_and_out_of_range_confidence(monkeypatch):
    confidence_by_skill = {
        "NaN Skill": float("nan"),
        "Infinite Skill": float("inf"),
        "Overconfident Skill": 1.01,
        "Negative Skill": -0.01,
    }

    class FakeGateway:
        async def generate_json(self, **kwargs):
            raw_skill = next(
                skill
                for skill in confidence_by_skill
                if skill in kwargs["user"]
            )
            response = AIResponse(
                text="{}",
                provider="canonical-provider",
                model="canonical-model",
                input_tokens=2,
                output_tokens=1,
                metadata={"estimated_cost_usd": 0.0005},
            )
            return {
                "canonical_id": "skill:python",
                "confidence": confidence_by_skill[raw_skill],
            }, response

    monkeypatch.setattr(canonicalizer, "gateway", FakeGateway())
    monkeypatch.setattr(canonicalizer, "exact_match", lambda value: None)
    monkeypatch.setattr(canonicalizer, "_build_alias_list", lambda: [])

    result = await canonicalizer.canonicalize_batch(list(confidence_by_skill))

    assert result == [(None, 0.0)] * len(confidence_by_skill)
    assert result.ai_usage["calls"] == len(confidence_by_skill)
    assert result.ai_usage["outcomes"] == {
        "llm_invalid_confidence": len(confidence_by_skill)
    }
    assert all(confidence == 0.0 for _, confidence in result)


@pytest.mark.asyncio
async def test_resume_totals_include_canonicalization_provider_usage(monkeypatch):
    extraction = {
        "work_history": [],
        "education": [],
        "skills": [{
            "skill_raw": "Unmapped Platform Skill",
            "canonical_confidence": 0.9,
            "proficiency_inferred": 0.8,
            "proficiency_confidence": 0.85,
            "context_snippets": [],
        }],
        "achievements": [],
        "certifications": [],
    }
    extraction, resume_text = _v2_with_exact_evidence(extraction)

    class FakeGateway:
        config = resume_pipeline.gateway.config

        def is_configured(self):
            return True

        async def generate(self, **kwargs):
            return AIResponse(
                text=json.dumps(extraction),
                provider="extract-provider",
                model="extract-model",
                input_tokens=10,
                output_tokens=20,
                metadata={"estimated_cost_usd": 0.01},
            )

    canonical_usage = {
        "included": True,
        "calls": 1,
        "providers": ["canonical-provider"],
        "models": ["canonical-model"],
        "input_tokens": 4,
        "output_tokens": 2,
        "total_tokens": 6,
        "estimated_cost_usd": 0.002,
        "usage_estimated": False,
        "outcomes": {"llm_match": 1},
        "responses": [],
    }

    async def fake_canonicalize(raw_skills):
        return canonicalizer.CanonicalizationBatch(
            [("skill:python", 0.8)],
            canonical_usage,
        )

    async def fake_batch(statements):
        return None

    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(resume_pipeline, "gateway", FakeGateway())
    monkeypatch.setattr(resume_pipeline, "canonicalize_batch", fake_canonicalize)
    monkeypatch.setattr(resume_pipeline, "run_write_batch", fake_batch)
    monkeypatch.setattr(semantic, "upsert_many", noop)
    monkeypatch.setattr(behavioral, "grant_consent", noop)
    monkeypatch.setattr(episodic, "write_event", noop)

    result = await resume_pipeline.ingest_resume("usage-person", resume_text)

    assert result["tokens_used"] == 36
    assert result["estimated_cost_usd"] == 0.012
    assert result["ai_usage"]["canonicalization"] == canonical_usage
    assert result["ai_usage"]["total"] == {
        "input_tokens": 14,
        "output_tokens": 22,
        "total_tokens": 36,
        "estimated_cost_usd": 0.012,
    }


@pytest.mark.asyncio
async def test_live_concurrent_resume_reservations_are_unique():
    if os.environ.get("RUN_NEO4J_INTEGRATION_TESTS") != "1":
        pytest.skip("Set RUN_NEO4J_INTEGRATION_TESTS=1 to run live Neo4j ingestion")

    person_id = f"resume-reservation-{uuid.uuid4().hex}"
    from career_dna_service.graph.neo4j_client import close_driver, run_query, run_write

    try:
        orders = await asyncio.gather(
            resume_pipeline.reserve_resume_upload_order(person_id),
            resume_pipeline.reserve_resume_upload_order(person_id),
        )
        rows = await run_query(
            """
            MATCH (p:Person {id: $person_id})
            RETURN p.latest_resume_upload_order AS latest_resume_upload_order
            """,
            {"person_id": person_id},
        )

        assert sorted(orders) == [1, 2]
        assert rows == [{"latest_resume_upload_order": 2}]
    finally:
        try:
            await run_write(
                "MATCH (p:Person {id: $person_id}) DETACH DELETE p",
                {"person_id": person_id},
            )
        finally:
            await close_driver()


@pytest.mark.asyncio
async def test_resume_ingestion_live_neo4j_replay_is_idempotent(monkeypatch):
    if os.environ.get("RUN_NEO4J_INTEGRATION_TESTS") != "1":
        pytest.skip("Set RUN_NEO4J_INTEGRATION_TESTS=1 to run live Neo4j ingestion")

    suffix = uuid.uuid4().hex
    person_id = f"resume-integration-{suffix}"
    legacy_role_id = f"legacy-role-{suffix}"
    employer_name = f"Employer {suffix}"
    institution_name = f"Institution {suffix}"
    certification_name = f"Certification {suffix}"
    extraction = {
        "work_history": [
            {
                "title_raw": "Platform Engineer",
                "title_canonical": "Platform Engineer",
                "title_confidence": 0.95,
                "employer_raw": employer_name,
                "employer_canonical": employer_name,
                "employer_confidence": 0.9,
                "start_date": "2020-02",
                "end_date": "2023-06",
                "is_current": False,
                "employment_type": "full_time",
                "location_raw": "Pune",
                "description": "Built platforms.",
            },
            {
                "title_raw": "Independent Consultant",
                "title_canonical": "Consultant",
                "title_confidence": 0.92,
                "start_date": "2023-07",
                "end_date": "present",
                "is_current": True,
                "employment_type": "freelance",
                "location_raw": "Remote",
                "description": "Advised engineering teams.",
            },
        ],
        "education": [{
            "institution_raw": institution_name,
            "institution_canonical": institution_name,
            "degree_type": "master",
            "field": "Computer Science",
            "start_year": 2018,
            "end_year": 2020,
            "gpa": 9.0,
            "honors": "Distinction",
        }],
        "skills": [],
        "achievements": [{
            "description": "Reduced cloud spend by 31%.",
            "metric_type": "percentage",
            "metric_value": 31,
            "metric_unit": "%",
            "context": "Platform migration",
            "in_role_sequence": 1,
        }],
        "certifications": [{
            "name": certification_name,
            "issuer": "Integration Issuer",
            "year": 2021,
        }],
        "additional_evidence": [{
            "category": "publication",
            "text": "Integration publication evidence",
            "details": {"identifier": suffix},
        }],
    }
    extraction, resume_text = _v2_with_exact_evidence(extraction)

    class FakeGateway:
        config = resume_pipeline.gateway.config
        calls = 0

        def is_configured(self):
            return True

        async def generate(self, **kwargs):
            self.calls += 1
            return AIResponse(
                text=json.dumps(extraction),
                provider="integration-provider",
                model="integration-extraction",
                input_tokens=5,
                output_tokens=10,
            )

    async def noop(*args, **kwargs):
        return None

    fake_gateway = FakeGateway()
    monkeypatch.setattr(resume_pipeline, "gateway", fake_gateway)
    monkeypatch.setattr(semantic, "upsert_many", noop)
    monkeypatch.setattr(behavioral, "grant_consent", noop)
    monkeypatch.setattr(episodic, "write_event", noop)
    from career_dna_service.graph.neo4j_client import (
        close_driver,
        initialize_schema,
        run_query,
        run_write,
    )
    from career_dna_service.graph.queries.profile import get_full_profile
    monkeypatch.setattr(resume_pipeline, "run_query", run_query)

    try:
        await initialize_schema()
        await run_write(
            """
            MERGE (p:Person {id: $person_id})
            MERGE (legacy:Role {id: $legacy_role_id})
            SET legacy.title_raw = 'Legacy Current Role',
                legacy.title_canonical = 'Legacy Current Role',
                legacy.is_current = true,
                legacy.source = 'legacy_import'
            MERGE (p)-[held:HELD_ROLE]->(legacy)
            SET held.sequence = 1, held.source = 'legacy_import'
            """,
            {"person_id": person_id, "legacy_role_id": legacy_role_id},
        )
        first_order = await resume_pipeline.reserve_resume_upload_order(person_id)
        first = await resume_pipeline.ingest_resume(
            person_id, resume_text, upload_order=first_order
        )
        second_order = await resume_pipeline.reserve_resume_upload_order(person_id)
        second = await resume_pipeline.ingest_resume(
            person_id, resume_text, upload_order=second_order
        )

        rows = await run_query(
            """
            MATCH (p:Person {id: $person_id})
            OPTIONAL MATCH (p)-[:HELD_ROLE]->(r:Role)
            OPTIONAL MATCH (r)-[:HAS_ACHIEVEMENT]->(a:Achievement)
            OPTIONAL MATCH (p)-[:EARNED_DEGREE]->(d:Degree)
            OPTIONAL MATCH (p)-[:HAS_ADDITIONAL_EVIDENCE]->(ae:AdditionalEvidence)
            OPTIONAL MATCH (p)-[:HAS_CERTIFICATION]->(c:Certification)
            OPTIONAL MATCH (r)-[:AT_EMPLOYER]->(e:Employer)
            RETURN count(DISTINCT r) AS roles,
                   count(DISTINCT a) AS achievements,
                   count(DISTINCT d) AS degrees,
                   count(DISTINCT ae) AS evidence,
                   count(DISTINCT c) AS certifications,
                   count(DISTINCT e) AS employers
            """,
            {"person_id": person_id},
        )
        source_rows = await run_query(
            """
            MATCH (p:Person {id: $person_id})
            OPTIONAL MATCH (p)-[:HELD_ROLE]->(legacy:Role {id: $legacy_role_id})
            WITH p, count(legacy) AS legacy_roles
            OPTIONAL MATCH (p)-[has_source:HAS_RESUME_SOURCE]->(source:ResumeSource)
            RETURN legacy_roles,
                   count(DISTINCT source) AS resume_sources,
                   head(collect(source.id)) AS source_id,
                   head(collect(source.resume_text)) AS resume_text,
                   head(collect(source.content_sha256)) AS content_sha256,
                   head(collect(source.resume_fingerprint)) AS resume_fingerprint,
                   p.current_resume_upload_order AS current_upload_order,
                   p.latest_resume_upload_order AS latest_upload_order,
                   head(collect(source.upload_order)) AS source_upload_order,
                   head(collect(has_source.upload_order)) AS relationship_upload_order
            """,
            {"person_id": person_id, "legacy_role_id": legacy_role_id},
        )
        profile = await get_full_profile(person_id)

        assert first["status"] == second["status"] == "ok"
        assert fake_gateway.calls == 1
        assert second["reused_snapshot"] is True
        assert second["graph_status"] == "unchanged"
        assert rows == [{
            "roles": 2,
            "achievements": 1,
            "degrees": 1,
            "evidence": 1,
            "certifications": 1,
            "employers": 1,
        }]
        assert [role["title"] for role in profile["roles"]] == [
            "Platform Engineer",
            "Consultant",
        ]
        assert source_rows == [{
            "legacy_roles": 0,
            "resume_sources": 1,
            "source_id": resume_pipeline._stable_id(
                "resume-source", person_id
            ),
            "resume_text": resume_text,
            "content_sha256": first["resume_fingerprint"],
            "resume_fingerprint": first["resume_fingerprint"],
            "current_upload_order": second_order,
            "latest_upload_order": second_order,
            "source_upload_order": second_order,
            "relationship_upload_order": second_order,
        }]
    finally:
        try:
            await run_write(
                """
                MATCH (p:Person {id: $person_id})
                OPTIONAL MATCH (p)-[:HELD_ROLE]->(r:Role)
                OPTIONAL MATCH (r)-[:HAS_ACHIEVEMENT]->(a:Achievement)
                OPTIONAL MATCH (p)-[:EARNED_DEGREE]->(d:Degree)
                OPTIONAL MATCH (p)-[:HAS_ADDITIONAL_EVIDENCE]->(ae:AdditionalEvidence)
                OPTIONAL MATCH (p)-[:HAS_RESUME_SOURCE]->(source:ResumeSource)
                WITH p, collect(DISTINCT r) + collect(DISTINCT a) +
                        collect(DISTINCT d) + collect(DISTINCT ae) +
                        collect(DISTINCT source) AS owned
                FOREACH (node IN owned | DETACH DELETE node)
                DETACH DELETE p
                """,
                {"person_id": person_id},
            )
            await run_write(
                """
                MATCH (node)
                WHERE node.canonical_id IN $canonical_ids
                   OR (node:Certification AND node.name = $certification_name)
                DETACH DELETE node
                """,
                {
                    "canonical_ids": [
                        resume_pipeline._canonical_id("employer", employer_name),
                        resume_pipeline._canonical_id("inst", institution_name),
                    ],
                    "certification_name": certification_name,
                },
            )
        finally:
            await close_driver()
