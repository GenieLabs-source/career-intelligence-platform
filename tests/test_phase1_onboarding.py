from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

import career_dna_service.main as career_main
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
async def test_partial_phase1_projection_does_not_invent_risk_or_salary(
    monkeypatch,
    _allow_active_phase1_person,
):
    captured = []

    async def capture(statements):
        captured.extend(statements)

    monkeypatch.setattr(phase1_pipeline, "run_write_batch", capture)

    result = await phase1_pipeline.ingest_phase1(
        person_id="partial-person",
        career_stage="Growth Phase",
        source_interaction_id="interaction-event-1",
    )

    queries = "\n".join(query for query, _params in captured)
    assert "SalaryExpectation" not in queries
    assert "BehavioralProfile" not in queries
    stage = next(params for query, params in captured if "CareerStage" in query)
    assert stage["provenance"] == {
        "assertion_status": "user_asserted",
        "source_field_path": "career_stage",
        "source_interaction_id": "interaction-event-1",
    }
    assert result["nodes_written"] == ["CareerStage"]


@pytest.mark.asyncio
async def test_unknown_work_setup_is_not_promoted_as_flexible(
    monkeypatch,
    _allow_active_phase1_person,
):
    captured = []

    async def capture(statements):
        captured.extend(statements)

    monkeypatch.setattr(phase1_pipeline, "run_write_batch", capture)

    result = await phase1_pipeline.ingest_phase1(
        person_id="unknown-work-style-person",
        work_setup="A setup the schema does not recognize",
    )

    assert all("BehavioralProfile" not in query for query, _params in captured)
    assert "BehavioralProfile" not in result["nodes_written"]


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


def test_phase1_request_allows_partial_answers_without_inventing_salary():
    partial = Phase1Request(
        person_id="partial-person",
        answer_key="career_stage",
        career_stage="Growth Phase",
        request_id="partial-answer-1",
    )

    assert partial.salary_target is None
    assert partial.risk_tolerance is None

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


@pytest.mark.asyncio
async def test_phase1_endpoint_persists_exact_answer_before_graph_projection(
    monkeypatch,
):
    calls = []

    async def authorize(_request, person_id):
        assert person_id == "answer-person"

    async def active():
        return None

    async def persist(**kwargs):
        calls.append(("persist", kwargs))
        return "interaction-event-1"

    async def project(**kwargs):
        calls.append(("project", kwargs))
        return {"status": "ok", "nodes_written": ["CareerStage"]}

    async def active_after(_person_id):
        return None

    monkeypatch.setattr(career_main, "authorize_person", authorize)
    monkeypatch.setattr(career_main, "_ensure_legacy_erasure_reconciliation", active)
    monkeypatch.setattr(career_main, "_require_active_person", active_after)
    monkeypatch.setattr(career_main.episodic_memory, "write_event", persist)
    monkeypatch.setattr(career_main, "ingest_phase1", project)

    result = await career_main.ingest_phase1_endpoint(Phase1Request(
        person_id="answer-person",
        answer_key="career_stage",
        question="Where are you in your career?",
        request_id="phase1-answer-1",
        career_stage="Growth Phase",
        salary_target=99,
    ))

    assert [name for name, _kwargs in calls] == ["persist", "project"]
    persisted = calls[0][1]
    assert persisted == {
        "person_id": "answer-person",
        "turn_type": "onboarding_answer",
        "content": {
            "schema_version": 1,
            "provenance": "user_asserted",
            "answer_key": "career_stage",
            "question": "Where are you in your career?",
            "answers": {"career_stage": "Growth Phase"},
            "profile_eligible": True,
            "resume_eligible": False,
        },
        "surface": "signup",
        "source": "user",
        "idempotency_key": "phase1-answer-1",
    }
    projected = calls[1][1]
    assert projected["career_stage"] == "Growth Phase"
    assert projected["salary_target"] is None
    assert projected["risk_tolerance"] is None
    assert projected["source_interaction_id"] == "interaction-event-1"
    assert projected["submitted_fields"] == {"career_stage"}
    assert result["interaction_stored"] is True
    assert result["interaction_event_id"] == "interaction-event-1"


@pytest.mark.asyncio
async def test_phase1_endpoint_does_not_project_when_raw_input_cannot_be_saved(
    monkeypatch,
):
    projected = False

    async def authorize(_request, _person_id):
        return None

    async def active():
        return None

    async def unavailable(**_kwargs):
        raise RuntimeError("postgres unavailable")

    async def project(**_kwargs):
        nonlocal projected
        projected = True

    monkeypatch.setattr(career_main, "authorize_person", authorize)
    monkeypatch.setattr(career_main, "_ensure_legacy_erasure_reconciliation", active)
    monkeypatch.setattr(career_main.episodic_memory, "write_event", unavailable)
    monkeypatch.setattr(career_main, "ingest_phase1", project)

    with pytest.raises(HTTPException) as error:
        await career_main.ingest_phase1_endpoint(Phase1Request(
            person_id="answer-person",
            answer_key="career_stage",
            request_id="phase1-answer-2",
            career_stage="Growth Phase",
        ))

    assert error.value.status_code == 503
    assert error.value.detail["error"] == "interaction_persistence_unavailable"
    assert projected is False


@pytest.mark.asyncio
async def test_explicit_empty_phase1_answer_clears_stale_graph_projection(
    monkeypatch,
):
    captured = []

    async def capture(statements):
        captured.extend(statements)

    monkeypatch.setattr(phase1_pipeline, "run_write_batch", capture)

    result = await phase1_pipeline.ingest_phase1(
        person_id="clear-location-person",
        locations=[],
        submitted_fields={"locations"},
        source_interaction_id="clear-location-event",
    )

    clear_query = next(
        query for query, _params in captured
        if "PersonalConstraint" in query
    )
    assert "DETACH DELETE pc" in clear_query
    assert result["nodes_written"] == []


@pytest.mark.asyncio
async def test_behavioral_fields_keep_independent_source_interaction_ids(
    monkeypatch,
):
    batches = []

    async def capture(statements):
        batches.append(statements)

    monkeypatch.setattr(phase1_pipeline, "run_write_batch", capture)

    await phase1_pipeline.ingest_phase1(
        person_id="behavior-source-person",
        work_setup=["Remote"],
        source_interaction_id="work-answer-event",
        submitted_fields={"work_setup"},
    )
    await phase1_pipeline.ingest_phase1(
        person_id="behavior-source-person",
        risk_tolerance=8,
        source_interaction_id="risk-answer-event",
        submitted_fields={"risk_tolerance"},
    )

    work_props = next(params["props"] for _query, params in batches[0] if "props" in params)
    risk_props = next(params["props"] for _query, params in batches[1] if "props" in params)
    assert work_props["work_setup_source_interaction_id"] == "work-answer-event"
    assert "risk_source_interaction_id" not in work_props
    assert risk_props["risk_source_interaction_id"] == "risk-answer-event"
    assert "work_setup_source_interaction_id" not in risk_props


def test_discovery_message_is_trimmed_nonblank_and_bounded():
    assert DiscoveryMessageRequest(
        message="  useful answer  ",
        request_id="discovery-message-1",
    ).message == "useful answer"

    with pytest.raises(ValidationError):
        DiscoveryMessageRequest(
            message="   \n\t",
            request_id="discovery-message-2",
        )
    with pytest.raises(ValidationError):
        DiscoveryMessageRequest(
            message="x" * 4001,
            request_id="discovery-message-3",
        )
    with pytest.raises(ValidationError):
        DiscoveryMessageRequest(message="A valid answer")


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
    # The type check is shared with the resume page, so the two cannot drift
    # apart about what a resume may be.
    assert "window.StarityAPI.isSupportedResumeFile(file)" in page
    client = (ROOT / "ui" / "starity-api.js").read_text(encoding="utf-8")
    extensions = client[client.index("var RESUME_EXTENSIONS"):]
    extensions = extensions[:extensions.index("]);")]
    assert "'.pdf'" in extensions
    assert "'.docx'" in extensions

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
    # The list is shared now, but it stays optional: a missing or blocked
    # /locations.js must shorten the question, never break it.
    assert 'src="/locations.js"' in page
    assert "const FALLBACK_CITY_OPTIONS = [" in page
    assert "const cityOptions = loadCityOptions();" in page
    # Free text is possible, and both bounds match what the API stores.
    assert "function addCustomCity()" in page
    assert "const MAX_LOCATION_SELECTIONS = 12;" in page
    assert "const MAX_LOCATION_LENGTH = 80;" in page
    assert 'role="listbox"' in page
    assert 'aria-multiselectable="true"' in page
    assert "handleCityOptionKey(event,this)" in page
    assert "closeCityDropdown(true)" in page
    assert "async function persistPhase1Answer(question)" in page
    assert "await persistPhase1Answer(q);" in page
    assert "answer_key: question.key" in page
    assert "request_id: phase1RequestId(question.key, value)" in page
    assert "caStep++;" in page[page.index("await persistPhase1Answer(q);"):]


def test_signup_exposes_only_server_verified_authentication():
    """Google and the email form both go through the server; the old
    localStorage-only email sign-up that the backend never honoured is gone."""
    page = (ROOT / "ui" / "product" / "signup.html").read_text(encoding="utf-8")

    assert "Continue with Google" in page
    assert "_adoptSessionUser(user);" in page
    assert "_adoptSessionUser(me.user" in page
    assert 'id="signup-email"' in page
    assert 'id="signup-password"' in page
    assert "'/auth/signup' : '/auth/login'" in page
    assert "handleEmailSignup" not in page
    assert "crypto.randomUUID()" not in page[page.index("// ── Auth ──"):page.index("function _adoptPersonId(")]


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


# ── Current pay ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_phase1_writes_current_pay_on_its_own_field(monkeypatch):
    captured = []

    async def capture(statements):
        captured.extend(statements)

    monkeypatch.setattr(phase1_pipeline, "run_write_batch", capture)

    result = await phase1_pipeline.ingest_phase1(
        person_id="paid-person",
        current_salary=12,
        source_interaction_id="interaction-event-9",
    )

    query, params = next(
        (query, params) for query, params in captured if "current_lpa" in query
    )
    assert "se.current_lpa = $current" in query
    assert "se.target_lpa" not in query
    assert params["current"] == 12.0
    assert params["source_interaction_id"] == "interaction-event-9"
    assert result["nodes_written"] == ["SalaryExpectation"]


@pytest.mark.asyncio
async def test_clearing_current_pay_leaves_the_target_in_place(monkeypatch):
    captured = []

    async def capture(statements):
        captured.extend(statements)

    monkeypatch.setattr(phase1_pipeline, "run_write_batch", capture)

    await phase1_pipeline.ingest_phase1(
        person_id="cleared-person",
        submitted_fields={"current_salary"},
    )

    queries = "\n".join(query for query, _params in captured)
    assert "REMOVE se.current_lpa" in queries
    assert "DETACH DELETE se" not in queries


def test_phase1_request_and_signup_carry_current_pay():
    request = Phase1Request(
        person_id="pay-person", answer_key="current_salary", current_salary=12,
    )
    assert request.current_salary == 12
    with pytest.raises(ValidationError):
        Phase1Request(person_id="pay-person", current_salary=0)

    page = (ROOT / "ui" / "product" / "signup.html").read_text(encoding="utf-8")
    assert "key: 'current_salary'" in page
    assert "current_salary" in career_main._PHASE1_ANSWER_FIELDS


def _option_values(source: str) -> list[str]:
    """Every ``value: '...'`` in a location list, in order."""
    values = []
    for chunk in source.split("value: '")[1:]:
        values.append(chunk.split("'", 1)[0])
    return values


def test_shared_location_list_keeps_every_value_the_page_already_stored():
    """Renaming a value orphans the profiles already saved against it."""
    shared = (ROOT / "ui" / "locations.js").read_text(encoding="utf-8")
    page = (ROOT / "ui" / "product" / "signup.html").read_text(encoding="utf-8")
    fallback = page[
        page.index("const FALLBACK_CITY_OPTIONS = ["):
        page.index("const MAX_LOCATION_SELECTIONS")
    ]

    inline = _option_values(fallback)
    published = _option_values(shared)

    assert len(inline) == 25
    assert set(inline) <= set(published)
    assert len(published) > 80, "the point of the shared list is reach"
    assert len(set(published)) == len(published), "a duplicate posts twice"
    assert all(len(value) <= 80 for value in published)
    # Places people actually work that the twenty-five metros excluded.
    assert {"Mysuru", "Dehradun", "Rourkela", "Siliguri"} <= set(published)
    # Flexible answers, but not a second copy of the work_setup question.
    assert {"Anywhere in India", "Open to relocating"} <= set(published)
    assert "Remote" not in published


def test_signup_never_reads_the_uploaded_resume_in_the_browser():
    """A .docx is a zip. Reading it as text put its bytes on screen."""
    page = (ROOT / "ui" / "product" / "signup.html").read_text(encoding="utf-8")

    assert "readAsText" not in page
    assert "currentFileText" not in page
    # Neither branch reads the declared MIME type any more: a .docx arrives as
    # a zip type and a PDF sometimes arrives with none at all.
    assert "file.type !== 'application/pdf'" not in page
    assert "currentFile.type === 'application/pdf'" not in page
    assert "function isPdfResume(file)" in page
    assert "isPdfResume(currentFile)" in page

    assert "'/career-dna/resume/' + encodeURIComponent(pid)" in page
    assert "body.textContent = text.slice(0, RESUME_PREVIEW_CHAR_LIMIT)" in page
    assert "RESUME_PREVIEW_TIMEOUT_MS" in page

    # The post-refresh panel reads the same source instead of apologising.
    assert "The local preview is unavailable after a refresh." not in page
    shell = page[
        page.index("function showDiscoveryInterviewShell"):
        page.index("function applyRecoveredDiscoverySession")
    ]
    assert "loadResumePreview();" in shell


def test_signup_treats_a_pending_completion_as_progress_not_failure():
    """202 means the extraction is still running on the server."""
    page = (ROOT / "ui" / "product" / "signup.html").read_text(encoding="utf-8")

    completion = page[
        page.index("async function runDiscoveryCompletion"):
        page.index("async function completeInterview")
    ]
    assert "response.status === 202" in completion
    assert "awaitDiscoveryCompletion(discoveryStatusPath(data.poll))" in completion
    assert "completion_state" in page
    assert "startCompletionProgress" in page

    failure = page[page.index("async function completeInterview"):]
    failure = failure[failure.index("} catch(e) {"):][:700]
    # A failed completion used to leave a dead input, send and mic.
    assert "setInterviewInputEnabled(true);" in failure
    assert "stopCompletionProgress();" in failure

    recovery = page[
        page.index("if (!ivRecoveryAttempted) {"):
        page.index("var results = await Promise.all([")
    ]
    # /active answers false for a COMPLETED session, which is not a reset.
    assert "readDiscoveryCompletionStatus" in recovery
    assert "alreadyCompleted: knownSessionId" in recovery
    assert "rejoinCompletion: knownSessionId" in recovery


def test_signup_uses_the_shared_interaction_state_parser():
    """One tri-state parser, loaded by both pages, not a second copy pasted
    into a 4000-line HTML file."""
    page = (ROOT / "ui" / "product" / "signup.html").read_text(encoding="utf-8")
    shared = (
        ROOT / "ui" / "starity-interaction-state.js"
    ).read_text(encoding="utf-8")

    assert 'src="/starity-interaction-state.js"' in page
    assert "window.StarityInteractionState.readFailure(payload)" in page

    # The parsing itself lives in exactly one file. Both body shapes - the flat
    # 402 and the nested {detail:{...}} - are read there, once.
    for parser_detail in (
        "structured.interaction_stored",
        "body.interaction_stored",
        "structured ? structured.retryable : undefined",
        "quota_exceeded",
    ):
        assert parser_detail in shared
    assert page.count("readFailure") == 1
    assert "detail.interaction_stored === true" not in page
    # Every read of the key in the page goes through the tri-state helper.
    assert "interaction_stored: booleanOrNull(interactionStored)" in page
    assert "interactionStored: booleanOrNull(value.interaction_stored)" in page

    # The two-state logic and its false accusation are gone.
    assert "Retry to safely save and process your answer" not in page
    assert "error.interactionStored" not in page
    assert "Boolean(" not in page[
        page.index("var failure = readInteractionFailure(data);"):
        page.index("}).catch(function(error) {")
    ]
    assert "mergeInteractionStored(" in page

    # Three states, and only a body that said so earns the loss sentence.
    phrases = page[
        page.index("var IV_STORAGE_PHRASES = {"):
        page.index("function booleanOrNull")
    ]
    assert "Your answer is saved, but the interview could not continue." in phrases
    assert "Your answer wasn't saved." in phrases
    assert "I couldn't confirm whether your answer was saved." in phrases

    # A missing or blocked module degrades, it does not throw.
    assert page.count("if (window.StarityInteractionState) {") == 4
    assert "interactionStored: null, retryable: null" in page

    # retryable:false never renders a retry that provably cannot work.
    failure = page[
        page.index("var failure = (error && error.interactionFailure)"):
        page.index("function moveBullet")
    ]
    assert "var terminal = Boolean(failure && failure.retryable === false);" in failure
    assert "terminal ? null : sendMessage," in failure
    assert "failure.code === 'quota_exceeded'" in failure


def test_shared_interaction_state_never_prints_a_metric_token():
    """"chat_daily" is an internal name. A customer is shown words."""
    shared = (
        ROOT / "ui" / "starity-interaction-state.js"
    ).read_text(encoding="utf-8")
    limits = (
        ROOT / "brain_api" / "entitlements" / "limits.py"
    ).read_text(encoding="utf-8")

    metered = limits.split("METERED = (", 1)[1].split(")", 1)[0]
    metrics = [
        chunk.split('"', 1)[0]
        for chunk in metered.split('"')[1::2]
    ]
    assert metrics, "the metered allowances should be readable from limits.py"

    labels = shared[
        shared.index("var METRIC_LABELS = {"):
        shared.index("var DEFAULT_TAILS")
    ]
    for metric in metrics:
        assert metric + ":" in labels, f"{metric} has no customer-facing wording"
    # WhatsApp is gated rather than metered, and still reaches a 402 body.
    assert "whatsapp:" in labels
    # Anything new falls back to words, never to the raw token.
    assert "token.split('_').join(' ')" in shared


def test_signup_says_nothing_about_a_resume_it_could_not_read():
    """An unparseable 200 used to render "No resume is on file for your
    account yet." - a false statement about the person's own account."""
    page = (ROOT / "ui" / "product" / "signup.html").read_text(encoding="utf-8")

    preview = page[
        page.index("payload = await response.json().catch"):
        page.index("function loadResumePreview")
    ]
    unavailable = preview.index("if (!payload) {")
    assert unavailable < preview.index("payload.has_resume === true")
    assert "showResumePreviewNote(container, RESUME_PREVIEW_UNAVAILABLE);" in preview[
        unavailable:
    ]


def test_signup_spells_out_each_repeated_string_once():
    page = (ROOT / "ui" / "product" / "signup.html").read_text(encoding="utf-8")

    assert page.count("places. Remove one to add another.") == 1
    assert "function cityLimitReached()" in page
    assert page.count("if (cityLimitReached()) return") == 2

    # message, complete, the status helper, and the voice poll that
    # test_voice_pages_use_authenticated_sessions_and_explicit_workflow_modes
    # pins to its literal.
    assert page.count("'/career-dna/discovery/' + encodeURIComponent") == 4
    assert "function discoverySessionStatusPath(sessionId)" in page
    # The definition plus its two callers.
    assert page.count("discoverySessionStatusPath(") == 3


def test_signup_phone_rules_stay_below_the_phone_breakpoint():
    page = (ROOT / "ui" / "product" / "signup.html").read_text(encoding="utf-8")

    assert "@media(max-width:640px){" in page
    phone = page[page.index("@media(max-width:640px){"):page.index("</style>")]
    # The two-column interview stacks rather than becoming a side-scroller.
    assert ".iv-sidebar{flex-direction:column" in phone
    # Anything iOS can focus stays at 16px or it zooms the page in.
    assert "font-size:16px" in phone
    # The signed-in product nav is not this page's: a bottom tab bar during
    # signup offers places this person cannot go yet.
    assert "starity-mobile-nav" not in page
