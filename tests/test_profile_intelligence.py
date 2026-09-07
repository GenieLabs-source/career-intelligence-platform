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


def test_what_cannot_be_scored_is_named_rather_than_missing():
    """The page draws the comp's label and leaves it empty, so it has to be
    told which questions we decline rather than having to know."""
    facts = pi.derived_facts(_profile())

    for field in ("growth_health", "market_value", "career_velocity",
                  "hire_confidence", "market_position", "score_projection"):
        assert field in facts["unscoreable"], field


def test_no_score_is_ever_produced():
    facts = pi.derived_facts(_profile())

    for key, value in facts.items():
        if key == "unscoreable":
            continue
        assert not isinstance(value, (int, float)), key
        if isinstance(value, str):
            assert "%" not in value, key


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

    assert result == {
        "executive_summary": "", "recruiter_pitch": "", "leadership_summary": "",
    }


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
