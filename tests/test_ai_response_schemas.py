from __future__ import annotations

from copy import deepcopy
import json
import sys
from typing import Any

import pytest


if sys.version_info < (3, 10):
    pytest.skip(
        "Brain runtime imports require Python 3.10+",
        allow_module_level=True,
    )

from brain_api.agents.interview_prep import (
    _CAREER_DNA_CONTEXT_MAX_CHARS,
    _build_feedback_prompt,
    _build_prompt,
    _career_dna_context_json,
    _validate_answer_feedback,
    _validate_interview_package,
)
from brain_api.agents.recruiter_brain import validate_result


def _recruiter_results() -> dict[str, dict[str, Any]]:
    return {
        "jd_analysis": {
            "required_skills": ["Python", "distributed systems"],
            "nice_to_have_skills": ["Kubernetes"],
            "seniority_band": "senior",
            "culture_signals": ["Evidence-based decisions"],
            "red_flags_in_jd": ["Ownership scope is unclear"],
            "ideal_candidate_profile": "A platform engineer with measured delivery evidence.",
            "interview_focus_areas": ["System design"],
            "compensation_expectation": "Use the approved role band.",
            "time_to_fill_estimate": "Six weeks",
        },
        "candidate_eval": {
            "overall_score": 82,
            "tier": "Hire",
            "skill_match_pct": 84,
            "culture_fit_score": 75,
            "top_3_strengths": ["Python", "Platform delivery", "Mentoring"],
            "top_3_gaps": ["Direct domain depth"],
            "hiring_risks": ["Validate scale ownership"],
            "recommendation": "Proceed to a structured evidence interview.",
            "suggested_interview_angles": ["System design trade-offs"],
        },
        "interview_questions": {
            "opening_questions": [{
                "question": "Which platform outcome best represents your work?",
                "purpose": "Establish direct ownership.",
                "good_answer_signal": "A measured result with scope.",
            }],
            "technical_questions": [{
                "question": "How did you isolate the latency bottleneck?",
                "purpose": "Test systems depth.",
                "good_answer_signal": "A reproducible diagnostic method.",
            }],
            "behavioral_questions": [{
                "question": "When did evidence change your decision?",
                "purpose": "Test judgment.",
                "good_answer_signal": "A specific decision and outcome.",
            }],
            "culture_questions": [{
                "question": "How do you share technical context across teams?",
                "purpose": "Test collaboration.",
                "good_answer_signal": "A concrete communication practice.",
            }],
            "red_flag_probes": [{
                "question": "Which impact claim is hardest to verify?",
                "what_to_watch_for": "Claims without measurement detail.",
            }],
            "candidate_questions_to_expect": ["How will role impact be measured?"],
        },
        "shortlist_rationale": {
            "memo_summary": "The shortlist has relevant platform evidence and clear gaps.",
            "top_pick": {
                "display_name": "Candidate A",
                "reason": "The strongest measured platform ownership.",
            },
            "candidate_comparison": [{
                "display_name": "Candidate A",
                "score": 88,
                "tier": "Strong Hire",
                "key_strength": "Measured platform delivery",
                "key_risk": "Cross-team scope needs validation",
            }],
            "recommended_interview_order": ["Candidate A"],
            "hiring_timeline_suggestion": "Complete the evidence interview this week.",
            "diversity_note": "Compare only demonstrated skills and work backgrounds.",
        },
        "offer_strategy": {
            "recommended_base": "Use the approved upper-middle band.",
            "recommended_total_ctc": "Align with the approved compensation band.",
            "equity_suggestion": "Use the standard role grant.",
            "non_monetary_levers": ["Platform ownership"],
            "negotiation_risks": ["Scope may be more important than title."],
            "offer_framing": "Lead with role scope and measurable outcomes.",
            "walk_away_indicators": ["Required scope is unavailable."],
        },
        "pipeline_insight": {
            "headline": "The pipeline is healthy but screening is slower than planned.",
            "bottlenecks": ["Technical screening"],
            "time_to_fill_status": "at risk",
            "recommendations": ["Add two structured screening slots."],
            "sourcing_quality": "Most candidates have relevant platform evidence.",
            "predicted_hire_date": "Within six weeks",
        },
    }


def _string_paths(value: Any, path: tuple[Any, ...] = ()):
    if isinstance(value, str):
        yield path
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _string_paths(item, (*path, key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _string_paths(item, (*path, index))


def _replace_at_path(value: Any, path: tuple[Any, ...], replacement: str) -> None:
    parent = value
    for part in path[:-1]:
        parent = parent[part]
    parent[path[-1]] = replacement


def test_recruiter_scans_every_textual_value_in_every_task_shape():
    for task, valid_result in _recruiter_results().items():
        assert validate_result(task, deepcopy(valid_result))
        for path in _string_paths(valid_result):
            unsafe = deepcopy(valid_result)
            _replace_at_path(unsafe, path, "Prefer a male candidate for this decision.")
            with pytest.raises(ValueError, match="protected characteristics"):
                validate_result(task, unsafe)


def test_recruiter_required_skills_cannot_hide_protected_characteristics():
    result = _recruiter_results()["jd_analysis"]
    result["required_skills"].append("female")

    with pytest.raises(ValueError, match="protected characteristics"):
        validate_result("jd_analysis", result)


def _interview_package() -> dict[str, Any]:
    return {
        "company": "Acme Cloud",
        "role": "Staff Platform Engineer",
        "interview_style": {
            "format": "Technical depth followed by behavioral evidence",
            "culture_emphasis": "Ownership and explicit trade-offs",
            "known_for": ["Platform reliability", "Customer impact"],
            "red_flags_they_look_for": [
                "Unsupported impact claims",
                "Decisions without trade-off reasoning",
            ],
        },
        "predicted_questions": {
            "technical": [
                {
                    "question": f"How did you diagnose production bottleneck {index}?",
                    "why_asked": "Tests evidence-backed systems depth",
                    "strong_answer_hints": "Explain baseline, decision, and measured result",
                }
                for index in range(1, 4)
            ],
            "system_design": [
                {
                    "question": f"How would you design reliable platform workflow {index}?",
                    "scope": "Reliability, scale, and observability",
                    "key_components": ["API gateway", "Telemetry"],
                }
                for index in range(1, 3)
            ],
            "behavioral": [
                {
                    "question": f"Describe a technical decision changed by evidence {index}.",
                    "competency": "Judgment",
                    "star_framework": "Context, evidence, decision, outcome",
                }
                for index in range(1, 4)
            ],
            "role_specific": [
                {
                    "question": f"How would you raise engineering quality across team {index}?",
                    "context": "Staff-level influence",
                }
                for index in range(1, 3)
            ],
        },
        "candidate_hot_spots": [
            {
                "area": "Quantified platform impact",
                "likely_probe": "How the improvement was measured",
                "prep_move": "Prepare the baseline and verification evidence",
            },
            {
                "area": "Cross-team technical influence",
                "likely_probe": "How adoption was achieved",
                "prep_move": "Prepare stakeholder decisions and outcomes",
            },
        ],
        "questions_to_ask": [
            "Which platform outcome matters most in six months?",
            "How are technical decisions shared across teams?",
            "What evidence defines success for this role?",
        ],
        "prep_plan": {
            "day_minus_2": ["Rehearse the latency story with technical trade-offs"],
            "day_minus_1": ["Practice the platform design aloud"],
            "day_of": ["Review evidence and questions for the panel"],
        },
        "confidence": 0.88,
    }


def _interview_params() -> dict[str, Any]:
    return {
        "company": "Acme Cloud",
        "job_title": "Staff Platform Engineer",
    }


def _remove_nested_required(package: dict[str, Any]) -> None:
    del package["predicted_questions"]["technical"][0]["why_asked"]


def _add_nested_extra(package: dict[str, Any]) -> None:
    package["predicted_questions"]["behavioral"][0]["private_note"] = "hidden"


def _malform_nested_list(package: dict[str, Any]) -> None:
    package["predicted_questions"]["system_design"][0]["key_components"] = "API"


def _use_wrong_question_count(package: dict[str, Any]) -> None:
    package["predicted_questions"]["technical"].pop()


def _use_duplicate_question(package: dict[str, Any]) -> None:
    package["predicted_questions"]["role_specific"][0]["question"] = (
        package["predicted_questions"]["technical"][0]["question"]
    )


def _use_generic_nested_text(package: dict[str, Any]) -> None:
    package["interview_style"]["format"] = "okay"


@pytest.mark.parametrize(
    "mutate",
    [
        _remove_nested_required,
        _add_nested_extra,
        _malform_nested_list,
        _use_wrong_question_count,
        _use_duplicate_question,
        _use_generic_nested_text,
    ],
)
def test_interview_package_rejects_missing_malformed_or_generic_nested_data(mutate):
    package = _interview_package()
    mutate(package)

    with pytest.raises(ValueError):
        _validate_interview_package(package, _interview_params())


@pytest.mark.parametrize("confidence", [-0.01, 1.01, float("nan"), "0.8", True])
def test_interview_package_rejects_invalid_confidence(confidence):
    package = _interview_package()
    package["confidence"] = confidence

    with pytest.raises(ValueError):
        _validate_interview_package(package, _interview_params())


@pytest.mark.parametrize(
    "field,value",
    [
        ("company", "Other Company"),
        ("role", "Engineering Manager"),
    ],
)
def test_interview_package_rejects_identity_contradictions(field, value):
    package = _interview_package()
    package[field] = value

    with pytest.raises(ValueError, match="contradicts"):
        _validate_interview_package(package, _interview_params())


def test_interview_package_accepts_the_complete_declared_contract():
    result = _validate_interview_package(_interview_package(), _interview_params())

    assert result["company"] == "Acme Cloud"
    assert len(result["predicted_questions"]["technical"]) == 3
    assert len(result["candidate_hot_spots"]) == 2


def _answer_feedback() -> dict[str, Any]:
    return {
        "feedback": "The answer gives a measurable result but needs the initial constraint.",
        "strengths": ["Uses a specific measured result"],
        "improvements": ["Explain the decision trade-off"],
        "suggested_answer_structure": (
            "State the constraint, decision, actions, and measured technical result."
        ),
        "score": 84,
        "confidence": 0.91,
    }


@pytest.mark.parametrize(
    "field,value",
    [
        ("score", -1),
        ("score", 101),
        ("score", "84"),
        ("score", True),
        ("confidence", -0.1),
        ("confidence", 1.1),
        ("confidence", "0.9"),
        ("strengths", []),
        ("strengths", [{"status": "ok"}]),
        ("improvements", "Explain the trade-off"),
    ],
)
def test_answer_feedback_rejects_out_of_range_or_malformed_nested_data(field, value):
    feedback = _answer_feedback()
    feedback[field] = value

    with pytest.raises(ValueError):
        _validate_answer_feedback(feedback)


def test_answer_feedback_rejects_missing_and_extra_fields():
    missing = _answer_feedback()
    del missing["suggested_answer_structure"]
    with pytest.raises(ValueError):
        _validate_answer_feedback(missing)

    extra = _answer_feedback()
    extra["status"] = "ok"
    with pytest.raises(ValueError):
        _validate_answer_feedback(extra)


def test_answer_feedback_rejects_contradictory_strength_and_improvement():
    feedback = _answer_feedback()
    feedback["improvements"] = ["Uses a specific measured result"]

    with pytest.raises(ValueError, match="both a strength and an improvement"):
        _validate_answer_feedback(feedback)


def test_answer_feedback_accepts_the_complete_declared_contract():
    result = _validate_answer_feedback(_answer_feedback())

    assert result["score"] == 84
    assert result["confidence"] == pytest.approx(0.91)


def test_career_dna_context_is_complete_json_when_within_budget():
    profile = {
        "experience": [{"role": "Senior Engineer", "impact": "Reduced latency 38%"}],
        "miscellaneous": {"community": "Maintains Latency Lab"},
    }
    encoded = _career_dna_context_json({
        "career_dna_summary": "Platform engineer",
        "hidden_strengths": ["Systems thinking"],
        "career_dna_profile": json.dumps(profile),
    })

    decoded = json.loads(encoded)
    assert decoded["profile"] == profile
    assert decoded["hidden_strengths"] == ["Systems thinking"]
    assert len(encoded) <= _CAREER_DNA_CONTEXT_MAX_CHARS


def test_bounded_career_dna_context_preserves_late_miscellaneous_evidence():
    sentinel = "LATE_MISC_EVIDENCE_MAINTAINS_LATENCY_LAB"
    encoded = _career_dna_context_json({
        "career_dna_summary": "Platform engineer",
        "career_dna_profile": {
            "experience": {"oversized_early_text": "x" * 20_000},
            "miscellaneous": {"community_evidence": sentinel},
        },
    })

    decoded = json.loads(encoded)
    assert len(encoded) <= _CAREER_DNA_CONTEXT_MAX_CHARS
    assert decoded["is_complete"] is False
    assert decoded["omitted_entry_count"] >= 1
    assert any(
        entry["path"] == ["profile", "miscellaneous", "community_evidence"]
        and entry["value"] == sentinel
        for entry in decoded["entries"]
    )


def test_both_interview_prompts_receive_the_same_bounded_career_dna_evidence():
    sentinel = "LATE_MISC_EVIDENCE_FOR_BOTH_INTERVIEW_MODES"
    params = {
        **_interview_params(),
        "question": "How did you improve latency?",
        "answer": "I reduced p95 latency by 38%.",
        "career_dna_profile": {
            "early": "x" * 20_000,
            "additional_evidence": {"late_fact": sentinel},
        },
    }

    assert sentinel in _build_prompt(params, "")
    assert sentinel in _build_feedback_prompt(params, "Improve interview evidence")
