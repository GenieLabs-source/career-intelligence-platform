"""An existing profile can pick up a corrected graph write.

Changing how the graph is written reaches a fresh upload immediately and an
existing profile never. Uploading the same resume again takes the snapshot
reuse path, which reports `nodes_created: 0` on the assumption that the graph
already matches the snapshot - true until the write itself changes, which is
exactly when a rebuild is needed. Skills moving off the taxonomy key was such a
change: without this, every profile already on file would have kept showing a
QA engineer's Selenium and Appium as "Additional Resume Details" forever.

The rebuild re-runs the write, not the reading: the stored extraction is reused
so no model is called, but every gate downstream of it runs exactly as it does
for a fresh upload.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager

import pytest

import career_dna_service.ingestion.resume_pipeline as resume_pipeline
from memory import behavioral, episodic, semantic


PERSON = "rebuild-person"
FINGERPRINT = "fp-rebuild"


def _extraction():
    from test_resume_ingestion_lossless import _v2_with_exact_evidence

    extraction, resume_text = _v2_with_exact_evidence({
        "skills": [
            {"skill_raw": "Selenium WebDriver"},
            {"skill_raw": "Java"},
        ],
    })
    return (
        extraction,
        resume_text
        + "\nSUMMARY\n"
        + "Quality engineer who builds reliable browser automation.\n",
    )


@pytest.fixture
def harness(monkeypatch):
    """A person with a resume already on file, and no model available."""
    extraction, resume_text = _extraction()
    fingerprint = resume_pipeline._resume_fingerprint(resume_text)
    state = {
        "writes": [],
        "generate_calls": 0,
        "evidence_ids": {"old-summary-heading", "old-partial-summary"},
        "extraction": extraction,
        "resume_text": resume_text,
        "fingerprint": fingerprint,
    }

    snapshot = {
        "current_resume_fingerprint": fingerprint,
        "source_id": "source-rebuild",
        "resume_text": resume_text,
        "content_sha256": fingerprint,
        "extraction_json": json.dumps(extraction),
        "ingestion_summary_json": json.dumps({"nodes_created": 12}),
        "memory_sync_status": "synced",
    }

    class FakeGateway:
        def is_configured(self):
            return True

        async def generate(self, **kwargs):
            state["generate_calls"] += 1
            raise AssertionError("a rebuild must not call the model")

    async def fake_run_write_batch(statements):
        for query, raw_params in statements:
            params = raw_params or {}
            state["writes"].append((query, params))
            if "MERGE (ae:AdditionalEvidence" in query:
                state["evidence_ids"].add(params["evidence_id"])
            if "NOT evidence.id IN $written_evidence_ids" in query:
                state["evidence_ids"].intersection_update(
                    params["written_evidence_ids"]
                )

    async def fake_canonicalize_batch(names):
        return [
            ("skill:java", 1.0) if name == "Java" else (None, 0.2)
            for name in names
        ]

    async def fake_run_query(query, params=None):
        if "current_resume_upload_order" in query and "RETURN p.current" in query:
            return [{
                "current_resume_upload_order": 3,
                "current_resume_fingerprint": fingerprint,
                "latest_resume_upload_order": 3,
                "latest_resume_identity_epoch": 0,
            }]
        if "HAS_RESUME_SOURCE" in query and "extraction_json" in query:
            return [snapshot]
        return []

    @asynccontextmanager
    async def allow_ingestion(_person_id, **_kwargs):
        yield 0

    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(resume_pipeline, "gateway", FakeGateway())
    monkeypatch.setattr(resume_pipeline, "run_query", fake_run_query)
    monkeypatch.setattr(resume_pipeline, "run_write_batch", fake_run_write_batch)
    monkeypatch.setattr(resume_pipeline, "canonicalize_batch", fake_canonicalize_batch)
    monkeypatch.setattr(
        resume_pipeline.semantic_memory, "person_ingestion_guard", allow_ingestion
    )
    monkeypatch.setattr(semantic, "upsert_many", noop)
    monkeypatch.setattr(behavioral, "grant_consent", noop)
    monkeypatch.setattr(episodic, "write_event", noop)
    return state


# -- The behaviour a re-upload cannot give you -------------------------------


@pytest.mark.asyncio
async def test_uploading_the_same_resume_still_rewrites_nothing(harness):
    """The behaviour that made a rebuild necessary. Pinned so that if reuse ever
    starts rewriting the graph, this test says so rather than the rebuild
    silently becoming redundant."""
    result = await resume_pipeline.ingest_resume(
        PERSON, harness["resume_text"], upload_order=3
    )

    assert result["nodes_created"] == 0
    assert not [
        params for query, params in harness["writes"] if "MERGE (s:Skill" in query
    ]


@pytest.mark.asyncio
async def test_a_rebuild_rewrites_the_graph(harness):
    result = await resume_pipeline.rebuild_profile_from_snapshot(PERSON)

    assert result["status"] == "ok"
    skills = [
        params for query, params in harness["writes"] if "MERGE (s:Skill" in query
    ]
    assert [params["skill_name"] for params in skills] == [
        "Selenium WebDriver", "Java",
    ]


@pytest.mark.asyncio
async def test_a_rebuild_costs_no_extraction(harness):
    """The stored extraction is reused, so rebuilding a profile is free of the
    ~16k-token extraction pass and cannot produce a different reading."""
    result = await resume_pipeline.rebuild_profile_from_snapshot(PERSON)

    assert harness["generate_calls"] == 0
    assert result["tokens_used"] == 0
    assert result["ai_usage"]["extraction"]["usage_source"] == "snapshot_reuse"


@pytest.mark.asyncio
async def test_a_rebuild_repairs_a_missing_summary_without_an_ai_call(harness):
    await resume_pipeline.rebuild_profile_from_snapshot(PERSON)

    summary_writes = [
        params
        for query, params in harness["writes"]
        if "MERGE (ae:AdditionalEvidence" in query
        and params.get("category") == "summary"
    ]
    assert harness["generate_calls"] == 0
    assert [params["text"] for params in summary_writes] == [
        "Quality engineer who builds reliable browser automation."
    ]
    assert "old-summary-heading" not in harness["evidence_ids"]
    assert "old-partial-summary" not in harness["evidence_ids"]
    assert {params["evidence_id"] for params in summary_writes} <= harness[
        "evidence_ids"
    ]


@pytest.mark.asyncio
async def test_the_unmappable_skill_survives_the_rebuild(harness):
    """The point of the exercise: Selenium WebDriver has no taxonomy entry and
    is stored anyway, with no taxonomy link."""
    await resume_pipeline.rebuild_profile_from_snapshot(PERSON)

    skills = {
        params["skill_name"]: params["canonical_id"]
        for query, params in harness["writes"]
        if "MERGE (s:Skill" in query
    }
    assert skills["Selenium WebDriver"] is None
    assert skills["Java"] == "skill:java"


# -- Refusals ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_person_with_no_resume_is_told_so(monkeypatch):
    async def no_rows(query, params=None):
        return []

    monkeypatch.setattr(resume_pipeline, "run_query", no_rows)
    monkeypatch.setattr(
        resume_pipeline.semantic_memory,
        "person_identity_epoch",
        lambda _person_id: _async_value(0),
    )

    result = await resume_pipeline.rebuild_profile_from_snapshot(PERSON)

    assert result["status"] == "error"
    assert result["reason"] == "no_resume_on_file"


@pytest.mark.asyncio
async def test_an_unreadable_snapshot_asks_for_a_re_upload(monkeypatch):
    async def rows(query, params=None):
        if "RETURN p.current" in query:
            return [{
                "current_resume_upload_order": 1,
                "current_resume_fingerprint": FINGERPRINT,
                "latest_resume_upload_order": 1,
            }]
        return []

    monkeypatch.setattr(resume_pipeline, "run_query", rows)
    monkeypatch.setattr(
        resume_pipeline.semantic_memory,
        "person_identity_epoch",
        lambda _person_id: _async_value(0),
    )

    result = await resume_pipeline.rebuild_profile_from_snapshot(PERSON)

    assert result["status"] == "error"
    assert result["reason"] == "resume_snapshot_unavailable"
    assert not result["retryable"]


async def _async_value(value):
    return value


def test_malformed_stored_extraction_is_not_rebuilt_from():
    for unusable in (None, {}, {"extraction_json": ""},
                     {"extraction_json": "{not json"},
                     {"extraction_json": "[]"}):
        assert resume_pipeline._snapshot_extraction(unusable) is None


# -- The endpoint ------------------------------------------------------------


def test_the_endpoint_is_reachable_and_authorised():
    import pathlib

    source = (
        pathlib.Path(__file__).resolve().parents[1]
        / "career_dna_service" / "main.py"
    ).read_text(encoding="utf-8")

    assert '@app.post("/career-dna/profile/{person_id}/rebuild")' in source
    rebuild = source[source.index('/career-dna/profile/{person_id}/rebuild'):]
    rebuild = rebuild[:rebuild.index("@app.post(\"/career-dna/ingest/resume\")")]
    # A rebuild rewrites someone's profile; it must not be open.
    assert "await authorize_person(request, person_id)" in rebuild
    # ...and the read-side cache must not keep serving the old shape.
    assert "await cache.invalidate_person(" in rebuild
    assert "expected_identity_epoch=identity_epoch" in rebuild
