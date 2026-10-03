from __future__ import annotations

from io import BytesIO

import pytest
from fastapi import UploadFile
from starlette.datastructures import Headers

import career_dna_service.main as career_main
from career_dna_service import cache
from career_dna_service.ingestion import resume_jobs


CLAIM_ID = "2" * 64
CLAIM_STARTED_AT_US = 1_789_000_000_000_002


def _install_durable_handoff(monkeypatch, *, events=None) -> dict[str, list]:
    calls: dict[str, list] = {
        "persist": [],
        "bind": [],
        "complete": [],
        "discard": [],
    }
    payloads: dict[str, dict] = {}

    async def persist(**kwargs):
        job_id = (
            f"durable:{kwargs['person_id']}:{kwargs['identity_epoch']}:"
            f"{kwargs['upload_order']}:{kwargs['resume_fingerprint'][:12]}"
        )
        calls["persist"].append(kwargs)
        payloads[job_id] = kwargs
        if events is not None:
            events.append("persist")
        return {"job_id": job_id, **kwargs, "status": "pending"}

    async def bind_claim(source_job_id, *, admitted_job, replace_claim):
        calls["bind"].append({
            "source_job_id": source_job_id,
            "admitted_job": admitted_job,
            "replace_claim": replace_claim,
        })
        if events is not None:
            events.append("bind")
        payload = payloads[source_job_id]
        return {
            "job_id": source_job_id,
            "person_id": admitted_job["person_id"],
            "identity_epoch": admitted_job["identity_epoch"],
            "upload_order": admitted_job["upload_order"],
            "resume_fingerprint": admitted_job["resume_fingerprint"],
            "resume_text": payload["resume_text"],
            "filename": payload["filename"],
            "format": payload["fmt"],
            "attempt": admitted_job["attempt"],
            "claim_id": admitted_job["claim_id"],
            "should_launch": replace_claim,
        }

    async def complete_if_claim(job_id, claim_id):
        calls["complete"].append((job_id, claim_id))
        return True

    async def discard_unclaimed(job_id):
        calls["discard"].append(job_id)
        return True

    async def renew_resume_job_lease(_person_id, **_claim):
        return True

    monkeypatch.setattr(resume_jobs, "persist", persist)
    monkeypatch.setattr(resume_jobs, "bind_claim", bind_claim)
    monkeypatch.setattr(resume_jobs, "complete_if_claim", complete_if_claim)
    monkeypatch.setattr(resume_jobs, "discard_unclaimed", discard_unclaimed)
    monkeypatch.setattr(cache, "renew_resume_job_lease", renew_resume_job_lease)
    return calls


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
async def test_resume_reservation_returns_the_identity_epoch(monkeypatch):
    async def identity_epoch(_person_id):
        return 7

    async def reserve(_person_id, *, expected_identity_epoch=None):
        assert expected_identity_epoch == 7
        return 4

    monkeypatch.setattr(career_main, "authorize_person", _noop_authorize)
    monkeypatch.setattr(
        "memory.semantic.person_identity_epoch",
        identity_epoch,
    )
    monkeypatch.setattr(career_main, "reserve_resume_upload_order", reserve)

    result = await career_main.reserve_resume_upload(
        career_main.ResumeUploadReservationRequest(person_id="person-1"),
    )

    assert result == {
        "person_id": "person-1",
        "upload_order": 4,
        "identity_epoch": 7,
    }


@pytest.mark.asyncio
async def test_old_identity_reservation_is_rejected_before_file_read(monkeypatch):
    read = False

    class UnreadUpload:
        filename = "old-resume.txt"
        content_type = "text/plain"

        async def read(self, size=-1):
            nonlocal read
            read = True
            return b"must not be read"

    async def active_epoch(_person_id):
        return 8

    async def unexpected(*_args, **_kwargs):
        raise AssertionError("a stale reservation must have no side effects")

    monkeypatch.setattr(career_main, "authorize_person", _noop_authorize)
    monkeypatch.setattr(
        "memory.semantic.person_identity_epoch",
        active_epoch,
    )
    monkeypatch.setattr(cache, "claim_resume_job", unexpected)

    from fastapi import BackgroundTasks

    with pytest.raises(career_main.HTTPException) as error:
        await career_main.upload_resume_file(
            BackgroundTasks(),
            person_id="person-1",
            file=UnreadUpload(),
            upload_order=3,
            identity_epoch=7,
        )

    assert error.value.status_code == 409
    assert read is False


@pytest.mark.asyncio
async def test_upload_requires_reservation_epoch_before_file_read(monkeypatch):
    read = False

    class UnreadUpload:
        filename = "resume.txt"
        content_type = "text/plain"

        async def read(self, size=-1):
            nonlocal read
            read = True
            return b"must not be read"

    async def active_epoch(_person_id):
        return 0

    monkeypatch.setattr(career_main, "authorize_person", _noop_authorize)
    monkeypatch.setattr(
        "memory.semantic.person_identity_epoch",
        active_epoch,
    )

    from fastapi import BackgroundTasks

    with pytest.raises(career_main.HTTPException) as error:
        await career_main.upload_resume_file(
            BackgroundTasks(),
            person_id="person-1",
            file=UnreadUpload(),
            upload_order=1,
            identity_epoch=None,
        )

    assert error.value.status_code == 409
    assert read is False


@pytest.mark.asyncio
async def test_unreserved_upload_captures_epoch_before_file_read(monkeypatch):
    events: list[str] = []
    _install_durable_handoff(monkeypatch, events=events)

    class TrackingUpload:
        filename = "resume.txt"
        content_type = "text/plain"

        async def read(self, size=-1):
            events.append("file-read")
            return (
                b"Platform Engineer with extensive experience building reliable "
                b"distributed systems, observability, APIs, and data platforms."
            )

    async def active_epoch(_person_id):
        events.append("identity-epoch")
        return 5

    async def reserve(_person_id, *, expected_identity_epoch=None):
        assert expected_identity_epoch == 5
        events.append("reserve")
        return 1

    async def claim_job(_person_id, data, *, retry=False):
        assert data["identity_epoch"] == 5
        assert retry is False
        events.append("job")
        return {
            "action": "start",
            "job": {
                **data,
                "status": "processing",
                "attempt": 1,
                "claim_id": CLAIM_ID,
                "claim_started_at_us": CLAIM_STARTED_AT_US,
            },
            "reason": "new",
        }

    monkeypatch.setattr(career_main, "authorize_person", _noop_authorize)
    monkeypatch.setattr(
        "memory.semantic.person_identity_epoch",
        active_epoch,
    )
    monkeypatch.setattr(career_main, "reserve_resume_upload_order", reserve)
    monkeypatch.setattr(cache, "claim_resume_job", claim_job)

    from fastapi import BackgroundTasks

    response = await career_main.upload_resume_file(
        BackgroundTasks(),
        person_id="person-1",
        file=TrackingUpload(),
        upload_order=None,
        identity_epoch=None,
    )

    assert response.status_code == 202
    assert events == [
        "identity-epoch",
        "reserve",
        "file-read",
        "persist",
        "job",
        "bind",
    ]


@pytest.mark.asyncio
async def test_text_ingest_skips_cache_and_embeddings_when_superseded(monkeypatch):
    side_effects = []

    async def identity_epoch(_person_id):
        return 0

    async def reserve(_person_id, *, expected_identity_epoch=None):
        assert expected_identity_epoch == 0
        return 1

    async def ingest(
        *,
        person_id,
        resume_text,
        upload_order,
        expected_identity_epoch,
    ):
        assert resume_text == "Older resume text"
        assert upload_order == 1
        assert expected_identity_epoch == 0
        return _superseded_result(person_id)

    async def unexpected(*_args, **_kwargs):
        side_effects.append("called")
        raise AssertionError("superseded uploads must skip post-ingestion work")

    monkeypatch.setattr(career_main, "reserve_resume_upload_order", reserve)
    monkeypatch.setattr(career_main, "ingest_resume", ingest)
    monkeypatch.setattr(
        career_main.semantic_memory,
        "person_identity_epoch",
        identity_epoch,
    )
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
async def test_text_ingest_rejects_delete_reactivate_before_return(monkeypatch):
    epochs = iter((7, 8))

    async def identity_epoch(_person_id):
        return next(epochs)

    async def reserve(_person_id, *, expected_identity_epoch=None):
        assert expected_identity_epoch == 7
        return 1

    async def ingest(**kwargs):
        assert kwargs["expected_identity_epoch"] == 7
        return {
            "status": "ok",
            "person_id": kwargs["person_id"],
            "resume_fingerprint": "same-fingerprint",
            "upload_order": 1,
        }

    async def invalidate(_person_id, *, expected_identity_epoch=None, **_kwargs):
        assert expected_identity_epoch == 7

    async def embed(_person_id, **kwargs):
        assert kwargs["expected_identity_epoch"] == 7
        return {"status": "failed"}

    monkeypatch.setattr(
        career_main.semantic_memory,
        "person_identity_epoch",
        identity_epoch,
    )
    monkeypatch.setattr(career_main, "reserve_resume_upload_order", reserve)
    monkeypatch.setattr(career_main, "ingest_resume", ingest)
    monkeypatch.setattr(cache, "invalidate_person", invalidate)
    monkeypatch.setattr(career_main, "_generate_embeddings", embed)

    with pytest.raises(career_main.HTTPException) as error:
        await career_main.ingest_resume_endpoint(
            career_main.ResumeIngestRequest(
                person_id="reactivated-person",
                resume_text="Old identity resume",
            )
        )

    assert error.value.status_code == 410


@pytest.mark.asyncio
async def test_file_upload_skips_cache_and_embeddings_when_superseded(monkeypatch):
    side_effects = []
    durable_calls = _install_durable_handoff(monkeypatch)

    async def ingest(
        *, person_id, resume_text, upload_order, expected_identity_epoch
    ):
        assert len(resume_text) >= 100
        assert upload_order == 2
        assert expected_identity_epoch == 0
        return _superseded_result(person_id)

    async def identity_epoch(_person_id):
        return 0

    async def unexpected(*_args, **_kwargs):
        side_effects.append("called")
        raise AssertionError("superseded uploads must skip post-ingestion work")

    monkeypatch.setattr(career_main, "ingest_resume", ingest)
    monkeypatch.setattr(
        "memory.semantic.person_identity_epoch",
        identity_epoch,
    )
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
    from fastapi import BackgroundTasks

    jobs: list[dict] = []

    async def claim(_person_id, data, *, retry=False):
        assert retry is False
        return {
            "action": "start",
            "job": {
                **data,
                "status": "processing",
                "attempt": 1,
                "claim_id": CLAIM_ID,
                "claim_started_at_us": CLAIM_STARTED_AT_US,
            },
            "reason": "new",
        }

    async def record(_person_id, data):
        jobs.append(data)
        return True

    monkeypatch.setattr(cache, "claim_resume_job", claim)
    monkeypatch.setattr(cache, "set_resume_job", record)

    background = BackgroundTasks()
    response = await career_main.upload_resume_file(
        background,
        person_id="api-person",
        file=upload,
        upload_order=2,
        identity_epoch=0,
    )
    # The upload is answered before the ingest runs, so the outcome arrives on
    # the job rather than in this response.
    assert response.status_code == 202
    await background()

    finished = jobs[-1]
    assert finished["status"] == "superseded"
    assert finished["filename"] == "older-resume.txt"
    assert finished["format"] == "txt"
    assert finished["claim_id"] == CLAIM_ID
    assert durable_calls["complete"] == [
        (durable_calls["bind"][0]["source_job_id"], CLAIM_ID)
    ]
    assert side_effects == []


@pytest.mark.asyncio
async def test_background_resume_failure_always_writes_a_terminal_job(monkeypatch):
    """The worker has no request to report through, so its error job is final."""
    jobs: list[dict] = []
    durable_calls = _install_durable_handoff(monkeypatch)

    async def fail_ingest(**_kwargs):
        raise RuntimeError("provider disappeared")

    async def record(person_id, data):
        jobs.append({"person_id": person_id, **data})
        return True

    monkeypatch.setattr(career_main, "ingest_resume", fail_ingest)
    monkeypatch.setattr(cache, "set_resume_job", record)

    await career_main._process_resume_upload(
        person_id="failure-person",
        resume_text="A" * 120,
        upload_order=3,
        identity_epoch=0,
        filename="resume.txt",
        fmt="txt",
        claim_id=CLAIM_ID,
        durable_job_id="durable:failure-person:0:3:failure",
        durable_claim_id=CLAIM_ID,
    )

    assert jobs[-1]["status"] == "error"
    assert jobs[-1]["reason"] == "resume_processing_failed"
    assert jobs[-1]["message"]
    assert "error_type" not in jobs[-1]
    assert jobs[-1]["upload_order"] == 3
    assert durable_calls["complete"] == [
        ("durable:failure-person:0:3:failure", CLAIM_ID)
    ]


# -- Reading back the resume on file -------------------------------------------


@pytest.mark.asyncio
async def test_the_endpoint_returns_the_stored_resume(monkeypatch):
    """The page needs the document, not a reconstruction of it."""
    async def _stored(person_id):
        return {
            "resume_text": "Vishwas Talule\nSenior Engineer at Acme",
            "resume_fingerprint": "abc123",
            "upload_order": 2,
            "characters": 37,
        }

    monkeypatch.setattr(career_main, "authorize_person", _noop_authorize)
    _open_read_guard(monkeypatch)
    monkeypatch.setattr(
        "career_dna_service.ingestion.resume_pipeline.load_current_resume",
        _stored,
    )
    result = await career_main.get_current_resume_endpoint("person-1", request=None)

    assert result["has_resume"] is True
    assert result["resume_text"].startswith("Vishwas Talule")
    assert result["characters"] == 37


@pytest.mark.asyncio
async def test_no_resume_is_a_state_not_an_error(monkeypatch):
    """"You have not uploaded one yet" is a page the UI draws, not a 404."""
    async def _none(person_id):
        return None

    monkeypatch.setattr(career_main, "authorize_person", _noop_authorize)
    _open_read_guard(monkeypatch)
    monkeypatch.setattr(
        "career_dna_service.ingestion.resume_pipeline.load_current_resume",
        _none,
    )
    result = await career_main.get_current_resume_endpoint("person-1", request=None)

    assert result["has_resume"] is False
    assert result["resume_text"] == ""


async def _noop_authorize(request, person_id, **kwargs):
    return None


def _open_read_guard(monkeypatch):
    """The privacy guard needs a live store; these tests are about the payload."""
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _guard(*_args, **_kwargs):
        yield None

    monkeypatch.setattr(career_main, "_person_read_guard", _guard)


# -- Reaching a profile whose stored extraction is the thing that is wrong -----


@pytest.mark.asyncio
async def test_a_rebuild_replays_the_stored_extraction_by_default(monkeypatch):
    """The stored extraction already cleared every gate; do not pay to redo it."""
    seen = {}

    async def _ingest(person_id, resume_text, **kwargs):
        seen.update(kwargs)
        return {"status": "ok"}

    await _drive_rebuild(monkeypatch, _ingest)

    assert seen["rebuild_graph"] is True
    assert seen["reuse_extraction"] is True


@pytest.mark.asyncio
async def test_re_extract_asks_the_model_again(monkeypatch):
    """A change to how a resume is read cannot reach a profile any other way.

    The stored extraction is kept post-quarantine, so records dropped as
    ungrounded are not in it and replaying it can never bring them back.
    """
    seen = {}

    async def _ingest(person_id, resume_text, **kwargs):
        seen.update(kwargs)
        return {"status": "ok"}

    await _drive_rebuild(monkeypatch, _ingest, re_extract=True)

    assert seen["reuse_extraction"] is False


async def _drive_rebuild(monkeypatch, ingest, *, re_extract=False):
    from career_dna_service.ingestion import resume_pipeline

    async def _state(_person_id):
        return {
            "current_resume_fingerprint": "fp",
            "current_resume_upload_order": 1,
        }

    async def _snapshot(_person_id, _fingerprint):
        return {"resume_text": "Vishwas Talule\nEngineer", "source_id": "s"}

    monkeypatch.setattr(resume_pipeline, "_current_resume_upload_state", _state)
    monkeypatch.setattr(resume_pipeline, "_load_resume_snapshot", _snapshot)
    monkeypatch.setattr(resume_pipeline, "ingest_resume", ingest)
    return await resume_pipeline.rebuild_profile_from_snapshot(
        "person-1",
        re_extract=re_extract,
        expected_identity_epoch=0,
    )


# -- Re-uploading a file that is already on file ------------------------------


def test_the_reuse_path_answers_a_shortfall_before_refusing():
    """It re-gates an extraction that already cleared the gate.

    Uploading the same resume again lands on the snapshot-reuse path, which
    re-validated the stored extraction and rejected outright on any failure.
    Every answer the ingest path has for a shortfall - quarantine the bad
    field, keep the lines nothing covered - was built into that path and never
    reached this one, so a re-upload came back "Resume upload didn't finish"
    while the profile it was worried about sat there intact.
    """
    import inspect
    from career_dna_service.ingestion import resume_pipeline

    source = inspect.getsource(resume_pipeline._reuse_resume_snapshot)

    assert "_quarantine_unsupported_records" in source
    assert "_preserve_uncovered_source" in source
    # Accounting comes first; the refusal is what is left over.
    assert source.index("_quarantine_unsupported_records") < source.index(
        "stored_extraction_quality_failed"
    )


def test_a_preserved_line_carries_every_field_the_contract_requires():
    """Records written without "details" failed re-validation.

    additional_evidence requires it, so a resume salvaged on one upload was
    refused on the next - and the person was told their upload had failed about
    the resume already sitting in their graph.
    """
    from career_dna_service.ingestion.resume_pipeline import (
        _REQUIRED_V2_FIELDS, _preserve_uncovered_source,
        correlate_extraction_to_cv,
    )

    resume = (
        "Jane Doe\n"
        "Staff Engineer at Acme from 2019 to 2023.\n"
        "Ran the on-call rotation for twelve engineers.\n"
    )
    extraction = {
        "contract_version": "resume_extraction.v2",
        "work_history": [{
            "title_raw": "Staff Engineer", "title_canonical": "Staff Engineer",
            "title_confidence": 0.9,
            "source_evidence": ["Staff Engineer at Acme from 2019 to 2023."],
        }],
        "achievements": [], "education": [],
        "skills": [], "certifications": [], "additional_evidence": [],
    }
    correlation = correlate_extraction_to_cv(resume, extraction)

    salvaged, _corr, preserved = _preserve_uncovered_source(
        resume, extraction, correlation,
    )

    assert preserved
    for record in salvaged["additional_evidence"]:
        assert _REQUIRED_V2_FIELDS["additional_evidence"] <= set(record)


def test_a_stored_record_missing_details_is_repaired_on_read():
    """The ones already written, which no new record can fix."""
    from career_dna_service.ingestion.resume_pipeline import (
        _repair_stored_extraction, validate_extraction_contract,
    )

    stored = {
        "contract_version": "resume_extraction.v2",
        "work_history": [], "education": [], "skills": [],
        "achievements": [], "certifications": [],
        "additional_evidence": [
            {"category": "other", "text": "Pune, India",
             "source_evidence": ["Pune, India"]},
        ],
    }

    assert validate_extraction_contract(
        dict(stored), allow_legacy_import=True,
    )["passed"] is False
    repaired = _repair_stored_extraction(stored)
    assert validate_extraction_contract(
        repaired, allow_legacy_import=True,
    )["passed"] is True
    # Restored shape, invented content: none.
    assert repaired["additional_evidence"][0]["details"] == {}


# -- The upload answers; the reading follows ----------------------------------


def test_the_upload_hands_off_instead_of_doing_the_work():
    """An ingest is an extraction, fourteen to eighteen canonicalization calls
    and an embedding pass - minutes of work. It ran inside the upload request,
    and CloudFront ends an origin request at sixty seconds, so the browser got a
    504 while the ingest carried on behind it and finished."""
    import inspect
    import career_dna_service.main as career_main

    source = inspect.getsource(career_main.upload_resume_file)

    assert "background.add_task" in source
    assert "_process_resume_upload" in source
    assert 'admitted_job.get("status") == "processing"' in source
    assert "status_code=response_status" in source
    # The ingest itself must not be awaited in the request path.
    assert "await ingest_resume(" not in source


def test_the_worker_reports_every_ending_to_the_job():
    """There is no request left to raise into, so a failure that is not written
    to the job is a page waiting on something that already stopped."""
    import inspect
    import career_dna_service.main as career_main

    source = inspect.getsource(career_main._process_resume_upload)
    recorder = inspect.getsource(career_main._record_resume_processing_error)

    # The ingest's own error result and its success are written inline; an
    # exception and the deadline both end through the shared recorder.
    assert source.count("set_resume_job") >= 2
    assert "except TimeoutError" in source
    assert "except Exception" in source
    assert source.count("_record_resume_processing_error(") >= 2
    assert "set_resume_job" in recorder


def test_a_person_with_nothing_in_flight_is_told_so():
    """"no_job" is a state the page draws, not an error it retries forever."""
    import inspect
    import career_dna_service.main as career_main

    assert "no_job" in inspect.getsource(career_main.resume_upload_status)
