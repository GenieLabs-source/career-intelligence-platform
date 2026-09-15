"""The profile's pay record merges what onboarding and discovery each know."""

from career_dna_service.graph.queries.profile import _salary_expectation


def test_discovery_figures_join_the_onboarding_target():
    record = _salary_expectation(
        [{"target_lpa": 40.0, "current_lpa": 20.0, "currency": "INR", "source": "phase1_mcq"}],
        [{"current_lpa": 22, "current_role_start_lpa": 12, "source": "discovery_chat"}],
    )

    # The quoted figure wins over the slider for current pay.
    assert record["target_lpa"] == 40.0
    assert record["current_lpa"] == 22
    assert record["current_role_start_lpa"] == 12


def test_discovery_alone_still_produces_a_record():
    record = _salary_expectation([], [{"current_lpa": 22, "current_role_start_lpa": None}])

    assert record == {"current_lpa": 22}


def test_no_pay_anywhere_is_none():
    assert _salary_expectation([], []) is None
