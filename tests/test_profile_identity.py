"""The profile is about the person the resume names, and they can correct it.

A signup greeted "Hi Sneha" over a resume headed PRAJESH MESHRAM: every page
took its name from Brain's identity, which nothing ever wrote, and fell
through to the login. The resume now names its own subject, the graph
carries that name, Edit Profile can overrule it, and the interview greets
whoever the profile is about.
"""

from __future__ import annotations

import json
import pathlib
from contextlib import asynccontextmanager

import pytest

import career_dna_service.ingestion.discovery_pipeline as discovery_pipeline
import career_dna_service.ingestion.resume_pipeline as resume_pipeline
import career_dna_service.main as career_main
from career_dna_service.graph.queries import profile as profile_queries
from career_dna_service.validation.cv_correlation import correlate_extraction_to_cv


ROOT = pathlib.Path(__file__).resolve().parents[1]

RESUME = (
    "PRAJESH MESHRAM\n"
    "Senior Backend Engineer\n"
    "prajesh@example.com | Pune\n\n"
    "EXPERIENCE\n"
    "Senior Backend Engineer, FinGrid Pvt. Ltd. (Jan 2021 - present)\n"
    "- Reduced API latency by 38% by moving hot reads to a cache.\n"
)


def _identity_verdict(extraction) -> tuple[str, dict]:
    """How the provenance gate judged the identity record.

    The gate's own `passed` covers the whole extraction - including a reverse
    coverage check over the entire resume - so a fixture with two records can
    never satisfy it. The name's provenance is a per-claim verdict.
    """
    gate = correlate_extraction_to_cv(RESUME, extraction)
    for state in ("supported_claims", "unsupported_claims", "unverified_claims"):
        for claim in gate[state]:
            if claim["path"] == "$.identity[0]":
                return state, claim
    raise AssertionError(f"no identity claim in {gate}")


def _extraction(identity):
    return {
        "contract_version": "resume_extraction.v2",
        "identity": identity,
        "work_history": [{
            "title_raw": "Senior Backend Engineer",
            "employer_raw": "FinGrid Pvt. Ltd.",
            "source_evidence": [
                "Senior Backend Engineer, FinGrid Pvt. Ltd. (Jan 2021 - present)"
            ],
        }],
        "education": [],
        "skills": [],
        "achievements": [],
        "certifications": [],
        "additional_evidence": [],
    }


# -- The resume names its subject ---------------------------------------------


def test_the_name_is_copied_from_the_header_and_verified_against_it():
    extraction = _extraction([{
        "name_raw": "PRAJESH MESHRAM",
        "source_evidence": ["PRAJESH MESHRAM"],
    }])

    assert resume_pipeline.validate_extraction_contract(extraction)["passed"] is True
    state, claim = _identity_verdict(extraction)
    assert state == "supported_claims", claim
    # The quote is located in the resume itself, not merely echoed back.
    assert claim["evidence"][0]["source"] == "resume_text"
    assert claim["evidence"][0]["start"] == 0
    # Stored as a name, not as a header.
    assert resume_pipeline._resume_identity_name(extraction) == "Prajesh Meshram"


def test_a_name_the_resume_does_not_contain_is_rejected():
    extraction = _extraction([{
        "name_raw": "Sneha Kulkarni",
        "source_evidence": ["Sneha Kulkarni"],
    }])

    state, claim = _identity_verdict(extraction)

    assert state == "unsupported_claims", claim
    assert claim["reason"] == "unverified_source_evidence"
    assert {failure["reason"] for failure in claim["evidence_failures"]} == {
        "source_excerpt_not_found", "claim_anchor_not_in_source_evidence",
    }
    # The pipeline can still read it; the gate is what keeps it out of the graph.
    assert resume_pipeline._resume_identity_name(extraction) == "Sneha Kulkarni"


def test_a_resume_that_names_nobody_still_passes_the_contract():
    nameless = _extraction([])
    del nameless["identity"]

    assert resume_pipeline.validate_extraction_contract(nameless)["passed"] is True
    assert resume_pipeline._resume_identity_name(nameless) is None
    assert resume_pipeline._resume_identity_name({"identity": [{"name_raw": "  "}]}) is None


def test_a_name_without_its_header_line_fails_the_contract():
    extraction = _extraction([{"name_raw": "PRAJESH MESHRAM"}])

    result = resume_pipeline.validate_extraction_contract(extraction)

    assert result["passed"] is False
    assert any(
        error["path"] == "$.identity[0].source_evidence"
        and error["code"] == "missing_field"
        for error in result["errors"]
    ), result["errors"]


# -- The profile says who it is about ------------------------------------------


def test_the_resume_name_outranks_the_account_name():
    identity = profile_queries._identity_from_snapshot({
        "account_name": "Sneha Kulkarni",
        "resume_name": "PRAJESH MESHRAM",
        "current_title": "Senior Backend Engineer",
        "current_salary": 1800000,
    })

    assert identity["name"] == "PRAJESH MESHRAM"
    assert identity["name_source"] == "resume"
    assert identity["current_title"] == "Senior Backend Engineer"
    assert identity["current_salary"] == 1800000
    assert identity["sector"] is None


def test_a_name_the_person_typed_outranks_the_resume():
    identity = profile_queries._identity_from_snapshot({
        "account_name": "Prajesh Meshram",
        "name_source": "user",
        "resume_name": "PRAJESH MESHRAM",
    })

    assert identity == {
        "name": "Prajesh Meshram",
        "name_source": "user",
        "current_title": None,
        "current_company": None,
        "sector": None,
        "current_salary": None,
        "location": None,
    }


def test_without_a_resume_the_account_name_is_all_there_is():
    assert profile_queries._identity_from_snapshot({"account_name": "Sneha"})["name_source"] == "account"
    assert profile_queries._identity_from_snapshot({})["name"] is None


@pytest.mark.asyncio
async def test_the_full_profile_carries_the_identity(monkeypatch):
    async def fake_run_query(query: str, params: dict):
        if "RETURN p.current_resume_fingerprint" in query:
            return [{
                "current_resume_fingerprint": "fp-1",
                "resume_version": 1,
                "account_name": "Sneha Kulkarni",
                "resume_name": "PRAJESH MESHRAM",
                "sector": "Fintech",
            }]
        return []

    monkeypatch.setattr(profile_queries, "run_query", fake_run_query)

    result = await profile_queries.get_full_profile("person-1")

    assert result["identity"]["name"] == "PRAJESH MESHRAM"
    assert result["identity"]["sector"] == "Fintech"
    assert result["identity"]["name_source"] == "resume"


# -- Edit Profile -------------------------------------------------------------


async def _noop_authorize(request, person_id, **kwargs):
    return None


def _open_write_guard(monkeypatch):
    @asynccontextmanager
    async def guard(_person_id):
        yield

    monkeypatch.setattr(career_main, "_person_write_guard", guard)


@pytest.mark.asyncio
async def test_edit_profile_writes_the_person_and_marks_the_name_as_theirs(monkeypatch):
    writes: list = []
    invalidated: list = []

    async def run_write_batch(statements):
        writes.extend(statements)

    async def invalidate(person_id, **_kwargs):
        invalidated.append(person_id)

    async def get_full_profile(person_id):
        return {"identity": {"name": "Prajesh Meshram", "name_source": "user"}}

    monkeypatch.setattr(career_main, "authorize_person", _noop_authorize)
    _open_write_guard(monkeypatch)
    monkeypatch.setattr("career_dna_service.graph.neo4j_client.run_write_batch", run_write_batch)
    monkeypatch.setattr("career_dna_service.cache.invalidate_person", invalidate)
    monkeypatch.setattr("career_dna_service.graph.queries.profile.get_full_profile", get_full_profile)

    result = await career_main.update_profile_identity(
        "person-1",
        career_main.IdentityUpdateRequest(
            name="  Prajesh Meshram ", sector="Fintech", current_salary=1850000,
        ),
        request=None,
    )

    assert result == {
        "person_id": "person-1",
        "identity": {"name": "Prajesh Meshram", "name_source": "user"},
    }
    (query, params), = writes
    assert "p.name = $name" in query
    assert "p.name_source = 'user'" in query
    assert "p.sector = $sector" in query
    assert "p.current_salary = $current_salary" in query
    assert "p.current_title" not in query
    assert params == {
        "person_id": "person-1",
        "name": "Prajesh Meshram",
        "sector": "Fintech",
        "current_salary": 1850000,
    }
    assert invalidated == ["person-1"]


@pytest.mark.asyncio
async def test_edit_profile_without_a_name_change_leaves_the_name_source_alone(monkeypatch):
    writes: list = []

    async def run_write_batch(statements):
        writes.extend(statements)

    async def invalidate(person_id, **_kwargs):
        pass

    async def get_full_profile(person_id):
        return {"identity": {"name": "PRAJESH MESHRAM", "name_source": "resume"}}

    monkeypatch.setattr(career_main, "authorize_person", _noop_authorize)
    _open_write_guard(monkeypatch)
    monkeypatch.setattr("career_dna_service.graph.neo4j_client.run_write_batch", run_write_batch)
    monkeypatch.setattr("career_dna_service.cache.invalidate_person", invalidate)
    monkeypatch.setattr("career_dna_service.graph.queries.profile.get_full_profile", get_full_profile)

    await career_main.update_profile_identity(
        "person-1",
        career_main.IdentityUpdateRequest(current_title="Staff Engineer"),
        request=None,
    )

    (query, _params), = writes
    assert "name_source" not in query


@pytest.mark.asyncio
async def test_edit_profile_with_nothing_in_it_is_a_422(monkeypatch):
    monkeypatch.setattr(career_main, "authorize_person", _noop_authorize)

    with pytest.raises(career_main.HTTPException) as error:
        await career_main.update_profile_identity(
            "person-1", career_main.IdentityUpdateRequest(), request=None,
        )

    assert error.value.status_code == 422


def test_edit_profile_rejects_an_empty_name():
    with pytest.raises(ValueError):
        career_main.IdentityUpdateRequest(name="")


# -- The interview greets the person the resume is about -----------------------


def test_the_interview_plan_carries_the_profile_name():
    plan = discovery_pipeline._interview_plan_from_profile({
        "identity": {"name": "PRAJESH MESHRAM", "name_source": "resume"},
    })

    assert plan["identity_name"] == "PRAJESH MESHRAM"
    assert discovery_pipeline._interview_plan_from_profile({})["identity_name"] == ""


# -- The pages read the same identity ------------------------------------------


def _page(name: str) -> str:
    return (ROOT / "ui" / "product" / name).read_text(encoding="utf-8")


def test_every_page_takes_its_name_from_the_shared_identity():
    api = (ROOT / "ui" / "starity-api.js").read_text(encoding="utf-8")
    assert "function personIdentity(graphProfile, brainProfile, localRecord)" in api
    assert "personIdentity: personIdentity," in api
    for page in ("profile.html", "resume.html", "analytics.html"):
        source = _page(page)
        assert "window.StarityAPI.personIdentity(gp, bp, dna)" in source, page
        assert "identity.name || dna.name || user.name" not in source, page


def test_the_shared_identity_carries_brain_fields_it_does_not_resolve():
    """It resolved a fixed list and dropped the rest: the resume page's
    target_title and linkedin came back undefined, and AI Finalize opened
    pre-filled with the current role instead of the target one."""
    api = (ROOT / "ui" / "starity-api.js").read_text(encoding="utf-8")
    body = api[api.index("function personIdentity("):api.index("function careerPositions(")]

    assert "Object.assign({}, brain, {" in body
    resume = _page("resume.html")
    assert "identity.target_title" in resume
    assert "identity.linkedin" in resume


def test_the_shared_identity_prefers_graph_then_brain_then_local():
    api = (ROOT / "ui" / "starity-api.js").read_text(encoding="utf-8")
    body = api[api.index("function personIdentity("):api.index("function careerPositions(")]
    assert "name: first(graph.name, brain.name, local.name)" in body
    assert "current_salary: Number.isFinite(salary) && salary > 0 ? salary : 0" in body
    assert "location: first(graph.location, brain.location, local.locations, local.location)" in body


def test_profile_page_edits_identity_in_a_dialog_and_never_reloads():
    source = _page("profile.html")

    assert 'id="edit-profile-open"' in source
    assert '<dialog id="edit-profile-dialog"' in source
    for field in ("name", "current_title", "current_company", "sector", "ctc_lpa", "location"):
        assert f'name="{field}"' in source, field
    assert "'/career-dna/profile/' + encodeURIComponent(pid) + '/identity'" in source
    assert "method: 'PATCH'" in source
    assert "paintIdentity(identity);" in source
    assert "location.reload()" not in source
    assert "Refresh Insights" not in source
    assert "sec-add" not in source
    assert 'href="coach.html?mode=discovery"' not in source

