"""An upload is finished when the profile is committed, and the read is parallel.

The last production upload took ~230s: one two-minute extraction call, then
the section re-reads, then ~40s of embeddings work between the graph commit
and the status the page was polling for. None of that tail was the person's
result. These pin the two changes that shorten it and the log lines that make
the next slow ingest readable.
"""

from __future__ import annotations

import logging
import pathlib
import time

import pytest

import career_dna_service.ingestion.resume_pipeline as resume_pipeline
import career_dna_service.main as career_main
from career_dna_service import cache
from tests.test_resume_upload_api import CLAIM_ID, _install_durable_handoff


ROOT = pathlib.Path(__file__).resolve().parents[1]


class _OneModel:
    class config:  # noqa: N801 - mirrors the gateway attribute
        @staticmethod
        def model_for(_task):
            return "one-model"


# -- The read ------------------------------------------------------------------


def test_the_parallel_flag_reads_the_three_groups_at_once(monkeypatch):
    monkeypatch.setattr(resume_pipeline, "gateway", _OneModel())

    monkeypatch.delenv("RESUME_EXTRACTION_PARALLEL", raising=False)
    assert resume_pipeline._extraction_passes() == (("extraction", None),)

    monkeypatch.setenv("RESUME_EXTRACTION_PARALLEL", "true")
    assert resume_pipeline._extraction_passes() == resume_pipeline._EXTRACTION_GROUPS

    monkeypatch.setenv("RESUME_EXTRACTION_PARALLEL", "no")
    assert resume_pipeline._extraction_passes() == (("extraction", None),)


def test_every_contract_section_belongs_to_exactly_one_group():
    grouped = [
        section
        for _task, sections in resume_pipeline._EXTRACTION_GROUPS
        for section in sections
    ]

    assert len(resume_pipeline._EXTRACTION_GROUPS) == 3
    assert sorted(grouped) == sorted(resume_pipeline._CONTRACT_SECTION_FIELDS)
    # Achievements point at the role they sit under, so they travel with it.
    assert ("work_history", "achievements") in [s for _t, s in resume_pipeline._EXTRACTION_GROUPS]


def test_production_reads_resumes_in_parallel():
    ecs = (ROOT / "iac" / "ecs.tf").read_text(encoding="utf-8")

    flag = ecs.index('"RESUME_EXTRACTION_PARALLEL"')
    assert flag < ecs.index("voice-agent = [")
    assert 'value = "true"' in ecs[flag:flag + 120]


def test_each_phase_logs_how_long_it_took(caplog):
    with caplog.at_level(logging.INFO, logger="resume_pipeline"):
        resume_pipeline._log_phase("extraction", time.perf_counter(), chars=5511)

    assert "resume_ingest_phase phase=extraction ms=" in caplog.text
    assert "chars=5511" in caplog.text


# -- The worker ----------------------------------------------------------------


def _ok_ingest(events):
    async def ingest(**kwargs):
        events.append("ingest")
        return {
            "status": "ok",
            "person_id": kwargs["person_id"],
            "resume_fingerprint": "fp-1",
            "upload_order": kwargs["upload_order"],
        }
    return ingest


def _wire_worker(monkeypatch, events, jobs, embed):
    durable = _install_durable_handoff(monkeypatch)

    async def invalidate(_person_id, **_kwargs):
        events.append("invalidate")

    async def record(_person_id, data):
        jobs.append(data)
        events.append("status:" + data["status"])
        return True

    monkeypatch.setattr(career_main, "ingest_resume", _ok_ingest(events))
    monkeypatch.setattr(cache, "invalidate_person", invalidate)
    monkeypatch.setattr(cache, "set_resume_job", record)
    monkeypatch.setattr(career_main, "_generate_embeddings", embed)
    return durable


async def _run_worker():
    await career_main._process_resume_upload(
        person_id="fast-person",
        resume_text="A" * 120,
        upload_order=3,
        identity_epoch=0,
        filename="resume.txt",
        fmt="txt",
        claim_id=CLAIM_ID,
        durable_job_id="durable:fast-person:0:3:fast",
        durable_claim_id=CLAIM_ID,
    )


@pytest.mark.asyncio
async def test_the_finished_status_is_written_before_embeddings(monkeypatch):
    events: list[str] = []
    jobs: list[dict] = []

    async def embed(_person_id, **_kwargs):
        events.append("embed")
        return {"input_tokens": 10, "cost_usd": 0.0001}

    durable = _wire_worker(monkeypatch, events, jobs, embed)

    await _run_worker()

    assert events == ["ingest", "invalidate", "status:ok", "embed"]
    assert durable["complete"] == [("durable:fast-person:0:3:fast", CLAIM_ID)]
    assert jobs[-1]["upload_order"] == 3


@pytest.mark.asyncio
async def test_an_embeddings_crash_leaves_a_finished_upload_finished(monkeypatch, caplog):
    """Before, this exception reached the outer handler and rewrote the job as
    'could not be processed' over a profile that was already committed."""
    events: list[str] = []
    jobs: list[dict] = []

    async def embed(_person_id, **_kwargs):
        raise RuntimeError("embeddings endpoint returned 400")

    durable = _wire_worker(monkeypatch, events, jobs, embed)

    with caplog.at_level(logging.WARNING):
        await _run_worker()

    assert [job["status"] for job in jobs] == ["ok"]
    assert events == ["ingest", "invalidate", "status:ok"]
    assert len(durable["complete"]) == 1
    assert "resume_embeddings_post_step_failed" in caplog.text
    assert "RuntimeError" in caplog.text
