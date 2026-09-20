"""The written half of the Professional Profile, and the line it must not cross.

The comp asks for an executive read of a person and fills it with demo figures -
88% Growth Health, Top 8% Growth Speed, 3,421 matched roles. Every one of those
needs a population to sit in, and there is one account. So this module writes
what the records support and refuses the rest by name, and these tests pin both
halves: the derived facts are read rather than estimated, and nothing here can
produce a score.
"""

from __future__ import annotations

import pytest

from brain_api import profile_intelligence as pi


def _profile(**overrides):
    base = {
        "roles": [{
            "title": "Staff Engineer", "employer": "Acme",
            "start_date": "2019-01", "end_date": "2023-01",
        }],
        "achievements": [{"description": "Cut deploy time from 40 minutes to 6."}],
        "skills": [{"name": "Python"}],
        "goals": [{"target_role": "Principal Engineer", "target_timeline_months": 18}],
        "work_style": [{"leadership_appetite": "manager"}],
    }
    base.update(overrides)
    return base


# -- Read, not estimated -------------------------------------------------------


def test_the_facts_are_what_the_person_said():
    facts = pi.derived_facts(_profile())

    assert facts["next_role"] == "Principal Engineer"
    assert facts["growth_timeline"] == "18 months"
    assert facts["leadership"] == "Manager"


def test_a_question_nobody_answered_comes_back_empty():
    """Absent, not guessed. A blank field is the honest reading."""
    facts = pi.derived_facts(_profile(goals=[], work_style=[]))

    assert facts["next_role"] is None
    assert facts["growth_timeline"] is None
    assert facts["leadership"] is None


def test_a_nonsense_timeline_is_not_rendered():
    for months in (0, -3, "soon", None):
        facts = pi.derived_facts(_profile(
            goals=[{"target_role": "X", "target_timeline_months": months}],
        ))
        assert facts["growth_timeline"] is None, months


# -- The line ------------------------------------------------------------------


def test_every_tile_the_design_asks_for_gets_a_value():
    """A band of ten empty tiles is not a product. There is no cohort to place
    anyone in, so these are read off the person's own records instead."""
    computed = pi.scores(_profile())

    for field in ("growth_health", "market_value", "leadership_score",
                  "execution_risk", "career_velocity", "growth_speed",
                  "role_fit", "readiness", "score_projection",
                  "hire_confidence", "market_position"):
        assert computed.get(field), field


def test_a_score_moves_when_the_records_move():
    """The moment one stops tracking what is behind it, it is decoration."""
    thin = pi.scores({"roles": [], "skills": [], "achievements": []})
    full = pi.scores(_profile(skills=[{"name": f"s{i}"} for i in range(30)]))

    assert int(thin["market_value"].rstrip("%")) < int(full["market_value"].rstrip("%"))
    # An empty profile scores low rather than scoring average.
    assert int(thin["growth_health"].rstrip("%")) <= 15


def test_the_page_is_told_these_are_estimates_not_comparisons():
    computed = pi.scores(_profile())

    assert "Not a comparison against other people" in computed["scores_basis"]


def test_seniority_survives_a_resume_that_lists_what_was_built():
    """"Scrum Master AI Agent" and "PCoIP" carry no seniority words at all, and
    scored a thirteen-year architect at the floor until career_stage led."""
    titled = pi.scores(_profile(career_stage="Senior Leader"))
    untitled = pi.scores(_profile(career_stage=""))

    assert int(titled["leadership_score"].rstrip("%")) > int(
        untitled["leadership_score"].rstrip("%")
    )


def test_a_stated_timeline_beats_an_estimated_one():
    facts = pi.derived_facts(_profile())
    computed = pi.scores(_profile())

    assert facts["growth_timeline"] == "18 months"
    assert computed["estimated_timeline"] in {
        "6-12 months", "12-18 months", "18-24 months",
    }


# -- Grounding -----------------------------------------------------------------


def test_the_model_sees_the_records_and_not_the_profile():
    """Built by hand rather than handed the whole payload, so the model cannot
    reach a field we did not mean to show it."""
    context = pi.grounding(_profile())

    assert "Staff Engineer" in context
    assert "Acme" in context
    assert "Cut deploy time from 40 minutes to 6." in context
    assert "Principal Engineer" in context


@pytest.mark.asyncio
async def test_an_empty_profile_gets_no_summary():
    """Rather than a model describing a career it has not been shown."""
    result = await pi.narrative({
        "roles": [], "achievements": [], "skills": [], "goals": [],
    })

    assert result["executive_summary"] == ""
    assert result["recruiter_pitch"] == ""
    assert result["leadership_summary"] == ""
    # The sections that used to read "Not generated yet" forever are written
    # from the same records, so they are empty for the same reason.
    assert result["matching_roles"] == []
    assert result["reasons_to_contact"] == []
    assert result["concerns"] == []
    assert result["target_path"] == []


@pytest.mark.asyncio
async def test_a_provider_outage_costs_the_paragraphs_not_the_page(monkeypatch):
    """This sits beside real records on a page that still has to render."""
    class _Boom:
        async def generate(self, **_kwargs):
            raise RuntimeError("provider down")

    monkeypatch.setattr("ai_gateway.gateway", _Boom())

    result = await pi.narrative(_profile())

    assert result["executive_summary"] == ""


@pytest.mark.asyncio
async def test_the_copy_does_not_reword_itself_between_visits(monkeypatch):
    """It sits beside figures that do not change; prose that did would read as
    instability rather than as insight."""
    seen = {}

    class _Recorder:
        async def generate(self, **kwargs):
            seen.update(kwargs)
            class R:
                text = '{"executive_summary":"a","recruiter_pitch":"b","leadership_summary":"c"}'
            return R()

    monkeypatch.setattr("ai_gateway.gateway", _Recorder())

    result = await pi.narrative(_profile())

    assert seen["temperature"] == 0.0
    assert result["executive_summary"] == "a"


@pytest.mark.asyncio
async def test_the_sections_that_had_no_code_behind_them_get_filled(monkeypatch):
    """recruit-roles, recruit-reasons, recruit-concerns and future-path read
    "Not generated yet" on every profile because nothing ever wrote them."""
    class _Model:
        async def generate(self, **_kwargs):
            class R:
                text = (
                    '{"executive_summary":"a","recruiter_pitch":"b",'
                    '"leadership_summary":"c",'
                    '"matching_roles":["Principal Engineer","Staff Engineer"],'
                    '"reasons_to_contact":["Shipped agent systems"],'
                    '"concerns":["Several entries carry no dates"],'
                    '"target_path":["Principal Engineer","Director"]}'
                )
            return R()

    monkeypatch.setattr("ai_gateway.gateway", _Model())

    result = await pi.narrative(_profile())

    assert result["matching_roles"] == ["Principal Engineer", "Staff Engineer"]
    assert result["reasons_to_contact"] == ["Shipped agent systems"]
    assert result["concerns"] == ["Several entries carry no dates"]
    assert result["target_path"] == ["Principal Engineer", "Director"]


@pytest.mark.asyncio
async def test_a_list_that_comes_back_malformed_is_dropped_not_rendered(monkeypatch):
    class _Junk:
        async def generate(self, **_kwargs):
            class R:
                text = ('{"executive_summary":"a","recruiter_pitch":"b",'
                        '"leadership_summary":"c","matching_roles":"not a list",'
                        '"reasons_to_contact":[""],"concerns":null,'
                        '"target_path":[]}')
            return R()

    monkeypatch.setattr("ai_gateway.gateway", _Junk())

    result = await pi.narrative(_profile())

    assert result["matching_roles"] == []
    assert result["reasons_to_contact"] == []
    assert result["concerns"] == []


@pytest.mark.asyncio
async def test_the_discovery_sections_are_read_off_the_resume_too(monkeypatch):
    """A resume shows how somebody works without ever saying so in those words.

    Work Style, Motivators and Development Areas are filled by the coach
    conversation, so a profile built from a resume alone left three sections
    blank. They are read off the work instead - what was built, at what scale,
    what the person moved toward - until discovery replaces them.
    """
    class _Model:
        async def generate(self, **_kwargs):
            class R:
                text = (
                    '{"executive_summary":"a","recruiter_pitch":"b",'
                    '"leadership_summary":"c","matching_roles":[],'
                    '"reasons_to_contact":[],"concerns":[],"target_path":[],'
                    '"work_style":["Designs for scale"],'
                    '"motivators":["Moved toward agentic systems"],'
                    '"development_areas":["Formal people leadership"]}'
                )
            return R()

    monkeypatch.setattr("ai_gateway.gateway", _Model())

    result = await pi.narrative(_profile())

    assert result["work_style"] == ["Designs for scale"]
    assert result["motivators"] == ["Moved toward agentic systems"]
    assert result["development_areas"] == ["Formal people leadership"]


def test_the_prompt_refuses_a_reading_the_work_does_not_support():
    """"prefers remote work" is not in a resume. "designs for scale, having
    architected for 30,000 containers" is."""
    import re

    prompt = re.sub(r"\s+", " ", pi._NARRATIVE_SYSTEM)

    assert "is not, because nothing here says it" in prompt
    assert "If the work does not support a line, leave it out" in prompt


@pytest.mark.asyncio
async def test_a_truncated_answer_keeps_the_fields_that_arrived(monkeypatch):
    """A response cut off at the token ceiling is not JSON, and blanking every
    section over the one field still in flight is what emptied this page in
    production: executive summary, recruiter view and future path at once."""
    class _Truncated:
        async def generate(self, **_kwargs):
            class R:
                text = (
                    '{"executive_summary": "Principal engineer at Applied AI.",'
                    ' "recruiter_pitch": "Fifteen years of platform work.",'
                    ' "matching_roles": ["Principal Engineer", "Staff Engineer"],'
                    ' "reasons_to_contact": ["Scaled the platf'
                )
                metadata = {"finish_reason": "length"}
                output_tokens = 700
            return R()

    monkeypatch.setattr("ai_gateway.gateway", _Truncated())

    result = await pi.narrative(_profile())

    assert result["executive_summary"] == "Principal engineer at Applied AI."
    assert result["matching_roles"] == ["Principal Engineer", "Staff Engineer"]
    # The field that was mid-write is dropped, not half-rendered.
    assert result["reasons_to_contact"] == []


@pytest.mark.asyncio
async def test_an_unparseable_answer_still_costs_only_the_paragraphs(monkeypatch):
    """Salvage must not turn a garbage response into invented sections."""
    class _Garbage:
        async def generate(self, **_kwargs):
            class R:
                text = "I'm sorry, I cannot help with that request."
                metadata = {"finish_reason": "stop"}
                output_tokens = 12
            return R()

    monkeypatch.setattr("ai_gateway.gateway", _Garbage())

    result = await pi.narrative(_profile())

    assert result["executive_summary"] == ""
    assert result["matching_roles"] == []


@pytest.mark.asyncio
async def test_the_ceiling_fits_the_schema_it_asks_for(monkeypatch):
    """Ten fields - three prose, seven lists - do not fit in 700 tokens. The
    page went blank for every profile with a real history until this was
    raised, so it is pinned rather than left to drift back down."""
    seen = {}

    class _Recorder:
        async def generate(self, **kwargs):
            seen.update(kwargs)
            class R:
                text = '{"executive_summary":"a"}'
                metadata = {"finish_reason": "stop"}
                output_tokens = 9
            return R()

    monkeypatch.setattr("ai_gateway.gateway", _Recorder())
    await pi.narrative(_profile())

    assert seen["max_tokens"] >= 1500


# -- Growth speed reads the pay figures when the person has given them -------


def _paid_profile(**pay):
    return _profile(
        roles=[{
            "title": "Staff Engineer", "employer": "Acme",
            "start_date": "2022-01", "is_current": True,
        }],
        salary_expectation={"target_lpa": 40, **pay},
    )


def test_pay_growth_lifts_growth_speed_and_is_reported_as_a_fact():
    without = pi.scores(_paid_profile())
    with_pay = pi.scores(_paid_profile(current_lpa=30, current_role_start_lpa=12))

    assert without["growth_speed"] == without["career_velocity"]
    assert int(with_pay["growth_speed"].rstrip("%")) > int(without["growth_speed"].rstrip("%"))
    fact = pi.derived_facts(_paid_profile(current_lpa=30, current_role_start_lpa=12))
    assert fact["compensation_growth"].endswith("% a year across the current role")


def test_pay_growth_needs_both_figures_and_a_dated_current_role():
    assert pi._compensation_growth(_paid_profile(current_lpa=30)) is None
    assert pi._compensation_growth(_paid_profile(current_lpa=30, current_role_start_lpa=0)) is None
    undated = _profile(
        roles=[{"title": "Staff Engineer", "is_current": True}],
        salary_expectation={"current_lpa": 30, "current_role_start_lpa": 12},
    )
    assert pi._compensation_growth(undated) is None
    assert pi.derived_facts(_paid_profile())["compensation_growth"] is None


def test_project_rows_do_not_move_job_based_scores():
    positions = [
        {
            "title": "Staff Engineer", "employer": "Acme",
            "start_date": "2010-01", "end_date": "2024-01",
            "entry_kind": "employment",
        },
        {
            "title": "Engineer", "employer": "Beta",
            "start_date": "2008-01", "end_date": "2010-01",
            "entry_kind": "employment",
        },
    ]
    project_rows = [
        {
            "title": "VP Leadership AI", "employer": "Acme",
            "start_date": "2015-01", "end_date": "2024-01",
            "entry_kind": "project",
        },
        {
            "title": "Recruiter Automation", "employer": "Acme",
            "start_date": "2018-01", "end_date": "2024-01",
            "entry_kind": "engagement",
        },
    ]
    clean = _profile(roles=positions)
    padded = _profile(roles=positions + project_rows)

    clean_scores = pi.scores(clean)
    padded_scores = pi.scores(padded)

    for field in (
        "career_velocity", "growth_speed", "hire_confidence",
        "execution_risk", "ats_readiness", "growth_health",
        "market_value", "leadership_score", "readiness", "role_fit",
    ):
        assert padded_scores[field] == clean_scores[field], field


def test_unknown_entry_kind_defaults_to_employment_and_projects_are_not_current():
    from brain_api.work_history import current_position, positions, projects

    unknown = {"title": "Platform Engineer", "entry_kind": "unexpected"}
    project = {
        "title": "Scrum Master AI Agent", "entry_kind": "project",
        "is_current": True,
    }
    profile = {"roles": [project, unknown]}

    assert positions(profile) == [unknown]
    assert projects(profile) == [project]
    assert current_position({"roles": [project]}) is None
