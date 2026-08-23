from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from pydantic import ValidationError

from career_dna_service.ingestion import phase1_pipeline
from career_dna_service.main import DiscoveryMessageRequest, Phase1Request


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _allow_active_phase1_person(monkeypatch):
    guarded_person_ids: list[str] = []

    @asynccontextmanager
    async def allow(person_id: str):
        guarded_person_ids.append(person_id)
        yield

    monkeypatch.setattr(
        phase1_pipeline.semantic_memory,
        "person_ingestion_guard",
        allow,
    )
    return guarded_person_ids


@pytest.mark.asyncio
async def test_phase1_preserves_multi_work_setups_and_city_choices(
    monkeypatch,
    _allow_active_phase1_person,
):
    captured = []

    async def capture(statements):
        captured.extend(statements)

    monkeypatch.setattr(phase1_pipeline, "run_write_batch", capture)

    result = await phase1_pipeline.ingest_phase1(
        person_id="multi-choice-person",
        career_stage="Student",
        work_setup=["Remote", "Hybrid", "remote"],
        salary_target=25,
        locations=[" Bengaluru ", "Pune", "bengaluru", ""],
    )

    behavior = next(params for _query, params in captured if "props" in params)
    constraint = next(
        params
        for query, params in captured
        if "PersonalConstraint" in query
    )

    assert behavior["props"]["work_setups"] == ["remote", "hybrid"]
    assert behavior["props"]["remote_preference"] == "flexible"
    assert constraint["locations"] == ["Bengaluru", "Pune"]
    assert result["nodes_written"] == [
        "CareerStage",
        "SalaryExpectation",
        "BehavioralProfile",
        "PersonalConstraint",
    ]
    assert _allow_active_phase1_person == ["multi-choice-person"]


@pytest.mark.asyncio
async def test_phase1_keeps_legacy_scalar_answers_compatible(
    monkeypatch,
    _allow_active_phase1_person,
):
    captured = []

    async def capture(statements):
        captured.extend(statements)

    monkeypatch.setattr(phase1_pipeline, "run_write_batch", capture)

    await phase1_pipeline.ingest_phase1(
        person_id="legacy-choice-person",
        work_setup="On-site",
        salary_target=20,
        locations=" Pune, Mumbai, pune ",
    )

    behavior = next(params for _query, params in captured if "props" in params)
    constraint = next(
        params
        for query, params in captured
        if "PersonalConstraint" in query
    )

    assert behavior["props"]["work_setups"] == ["onsite"]
    assert behavior["props"]["remote_preference"] == "onsite"
    assert constraint["locations"] == ["Pune", "Mumbai"]
    assert _allow_active_phase1_person == ["legacy-choice-person"]


@pytest.mark.asyncio
async def test_phase1_durable_erasure_guard_blocks_graph_write(monkeypatch):
    graph_called = False

    @asynccontextmanager
    async def reject_erased_person(person_id: str):
        assert person_id == "erased-phase1-person"
        raise phase1_pipeline.semantic_memory.PersonErasedError("durably erased")
        yield  # pragma: no cover - required for an async context manager

    async def capture(_statements):
        nonlocal graph_called
        graph_called = True

    monkeypatch.setattr(
        phase1_pipeline.semantic_memory,
        "person_ingestion_guard",
        reject_erased_person,
    )
    monkeypatch.setattr(phase1_pipeline, "run_write_batch", capture)

    with pytest.raises(phase1_pipeline.semantic_memory.PersonErasedError):
        await phase1_pipeline.ingest_phase1(
            person_id="erased-phase1-person",
            salary_target=25,
        )

    assert graph_called is False


def test_phase1_request_remains_compatible_with_scalar_and_array_answers():
    legacy = Phase1Request(
        person_id="legacy-person",
        work_setup="On-site",
        salary_target=20,
        locations="Pune, Mumbai",
    )
    current = Phase1Request(
        person_id="current-person",
        work_setup=["Remote", "Hybrid"],
        salary_target=25,
        locations=["Bengaluru", "Pune"],
    )

    assert legacy.work_setup == "On-site"
    assert legacy.locations == "Pune, Mumbai"
    assert current.work_setup == ["Remote", "Hybrid"]
    assert current.locations == ["Bengaluru", "Pune"]


def test_phase1_request_requires_a_positive_salary_target():
    with pytest.raises(ValidationError):
        Phase1Request(person_id="missing-salary-person")

    with pytest.raises(ValidationError):
        Phase1Request(person_id="zero-salary-person", salary_target=0)


def test_phase1_request_enforces_ui_risk_and_salary_ranges():
    for risk_tolerance in (0, 11):
        with pytest.raises(ValidationError):
            Phase1Request(
                person_id="invalid-risk-person",
                risk_tolerance=risk_tolerance,
                salary_target=25,
            )

    for salary_target in (4.99, 100.01):
        with pytest.raises(ValidationError):
            Phase1Request(
                person_id="invalid-salary-person",
                risk_tolerance=5,
                salary_target=salary_target,
            )

    minimum = Phase1Request(
        person_id="minimum-person",
        risk_tolerance=1,
        salary_target=5,
    )
    maximum = Phase1Request(
        person_id="maximum-person",
        risk_tolerance=10,
        salary_target=100,
    )
    assert (minimum.risk_tolerance, minimum.salary_target) == (1, 5)
    assert (maximum.risk_tolerance, maximum.salary_target) == (10, 100)


def test_phase1_motivator_defaults_are_not_shared():
    first = Phase1Request(person_id="first-person", salary_target=25)
    second = Phase1Request(person_id="second-person", salary_target=25)

    first.motivators.append("impact")

    assert second.motivators == []


def test_discovery_message_is_trimmed_nonblank_and_bounded():
    assert DiscoveryMessageRequest(message="  useful answer  ").message == "useful answer"

    with pytest.raises(ValidationError):
        DiscoveryMessageRequest(message="   \n\t")
    with pytest.raises(ValidationError):
        DiscoveryMessageRequest(message="x" * 4001)


def test_signup_questions_match_the_required_multiselect_contract():
    page = (ROOT / "ui" / "product" / "signup.html").read_text(encoding="utf-8")

    resume = page[
        page.index("<!-- ════════════ PAGE 2: RESUME UPLOAD"):
        page.index("<!-- ════════════ PAGE 3: CAREER ANALYSIS")
    ]
    assert "Skip — I'll type my details" not in resume
    assert 'id="resume-continue"' in resume
    assert "disabled>Continue</button>" in resume
    assert '<button type="button" class="dropzone"' in resume
    assert 'aria-label="Remove selected resume"' in resume
    assert "if (!currentFile) {" in page
    assert "fileName.endsWith('.pdf')" in page
    assert "fileName.endsWith('.docx')" in page

    career_stage = page[
        page.index("title: 'Where are you in your career?'"):
        page.index("title: 'What drives you?'")
    ]
    assert "label: 'Student'" in career_stage

    work_setup = page[
        page.index("title: 'How do you like to work?'"):
        page.index("title: 'Risk appetite'")
    ]
    assert "type: 'multi', key: 'work_setup'" in work_setup
    assert "max: 4" in work_setup
    assert "q.type === 'single' ? 'radio' : 'checkbox'" in page
    assert 'aria-checked="false"' in page
    assert "function handleCareerOptionKey" in page

    salary = page[
        page.index("title: 'Salary expectation'"):
        page.index("title: 'Where do you want to work?'")
    ]
    assert "required: true" in salary
    assert 'aria-labelledby="ca-question-title"' in page
    assert '<line x1="12" y1="1" x2="12" y2="23"/>' not in salary

    location = page[
        page.index("title: 'Where do you want to work?'"):
        page.index("function renderCard")
    ]
    assert "type: 'dropdown-multi', key: 'locations'" in location
    assert "options: cityOptions" in location
    assert 'role="listbox"' in page
    assert 'aria-multiselectable="true"' in page
    assert "handleCityOptionKey(event,this)" in page
    assert "closeCityDropdown(true)" in page


def test_signup_exposes_only_the_supported_google_authentication():
    page = (ROOT / "ui" / "product" / "signup.html").read_text(encoding="utf-8")

    assert "Continue with Google" in page
    assert "_adoptSessionUser(user);" in page
    assert "_adoptSessionUser(me.user" in page
    assert 'id="signup-email"' not in page
    assert 'id="signup-pass"' not in page
    assert "handleEmailSignup" not in page


def test_profile_consumers_preserve_multiselect_work_preferences():
    for relative_path in (
        "ui/product/profile.html",
        "ui/product/analytics.html",
        "ui/profile.html",
    ):
        page = (ROOT / relative_path).read_text(encoding="utf-8")
        assert "firstWorkStyleValue" in page
        assert "work_setups" in page
        assert "workSetupText" in page
        assert "onsite: 'On-site'" in page
        assert "'phase1_mcq'" in page
        assert (
            "if (!preferredRow || preferredRow.source !== preferredSource) continue;"
            in page
        )
