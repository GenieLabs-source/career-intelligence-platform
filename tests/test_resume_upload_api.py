from __future__ import annotations

from io import BytesIO

import pytest
from fastapi import UploadFile
from starlette.datastructures import Headers

import career_dna_service.main as career_main
from career_dna_service import cache


def _superseded_result(person_id: str) -> dict:
    return {
        "status": "superseded",
        "reason": "newer_resume_upload_committed",
        "person_id": person_id,
        "resume_fingerprint": "older-fingerprint",
        "current_resume_fingerprint": "newer-fingerprint",
        "upload_order": 1,
        "current_upload_order": 2,
        "graph_status": "unchanged",
        "nodes_created": 0,
        "edges_created": 0,
    }


@pytest.mark.asyncio
async def test_text_ingest_skips_cache_and_embeddings_when_superseded(monkeypatch):
    side_effects = []

    async def reserve(_person_id):
        return 1

    async def ingest(*, person_id, resume_text, upload_order):
        assert resume_text == "Older resume text"
        assert upload_order == 1
        return _superseded_result(person_id)

    async def unexpected(*_args, **_kwargs):
        side_effects.append("called")
        raise AssertionError("superseded uploads must skip post-ingestion work")

    monkeypatch.setattr(career_main, "reserve_resume_upload_order", reserve)
    monkeypatch.setattr(career_main, "ingest_resume", ingest)
    monkeypatch.setattr(cache, "invalidate_person", unexpected)
    monkeypatch.setattr(career_main, "_generate_embeddings", unexpected)

    result = await career_main.ingest_resume_endpoint(
        career_main.ResumeIngestRequest(
            person_id="api-person",
            resume_text="Older resume text",
        )
    )

    assert result["status"] == "superseded"
    assert result["graph_status"] == "unchanged"
    assert side_effects == []


@pytest.mark.asyncio
async def test_file_upload_skips_cache_and_embeddings_when_superseded(monkeypatch):
    side_effects = []

    async def ingest(*, person_id, resume_text, upload_order):
        assert len(resume_text) >= 100
        assert upload_order == 2
        return _superseded_result(person_id)

    async def unexpected(*_args, **_kwargs):
        side_effects.append("called")
        raise AssertionError("superseded uploads must skip post-ingestion work")

    monkeypatch.setattr(career_main, "ingest_resume", ingest)
    monkeypatch.setattr(cache, "invalidate_person", unexpected)
    monkeypatch.setattr(career_main, "_generate_embeddings", unexpected)

    resume_bytes = (
        "Platform Engineer with extensive experience building reliable APIs, "
        "distributed systems, observability, and data platforms for global teams."
    ).encode()
    upload = UploadFile(
        file=BytesIO(resume_bytes),
        filename="older-resume.txt",
        headers=Headers({"content-type": "text/plain"}),
    )
    result = await career_main.upload_resume_file(
        person_id="api-person",
        file=upload,
        upload_order=2,
    )

    assert result["status"] == "superseded"
    assert result["filename"] == "older-resume.txt"
    assert result["format"] == "txt"
    assert side_effects == []
