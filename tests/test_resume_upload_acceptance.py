"""A resume the candidate actually submitted must survive every quality gate.

Three gates stand between an upload and a stored profile. Two of them rejected a
real resume for reasons that said nothing about the resume:

  1. extraction contract        - a catch-all label and an explicit null
  2. cv_source_provenance       - an employer named on its own line, which the
                                  model did not quote inside that role's evidence
  3. resume_source_completeness - unchanged; it is the anti-summarisation gate

This pins the acceptance behaviour end to end against the real resume from the
production rejection, and pins the fabrication guarantees that must survive
alongside it. Loosening a gate so a genuine resume passes is only correct if an
invented claim still cannot, so every guarantee below is asserted too.
"""

from __future__ import annotations

import pathlib

import pytest

from career_dna_service.ingestion.resume_pipeline import (
    RUNTIME_EXTRACTION_CONTRACT,
    _normalize_extraction,
    _preserve_uncovered_source,
    _recover_named_resume_sections,
    _uncovered_source_lines,
    validate_extraction_contract,
)
from career_dna_service.validation.cv_correlation import (
    correlate_extraction_to_cv,
    quote_found_in_source,
)


# The completeness gate scores whole-document coverage, so an abridged copy would
# measure the fixture rather than the product: bare section headers dominate a
# short excerpt. This is the real file.
RESUME = (
    pathlib.Path(__file__).resolve().parents[1]
    / "test-resumes"
    / "06-qa-engineer-production-rejection.txt"
).read_text(encoding="utf-8")

BACKEND_RESUME = (
    pathlib.Path(__file__).resolve().parents[1]
    / "test-resumes"
    / "01-senior-backend-engineer.txt"
).read_text(encoding="utf-8")

ROLE_1 = (
    "Lead functional and regression testing for a core banking web application "
    "serving 200,000+ active users, ensuring release quality across 3 parallel "
    "sprint teams. Designed and maintained a Selenium WebDriver + TestNG "
    "automation framework covering 400+ test cases, cutting regression cycle "
    "time from 5 days to under 1 day. Integrated automated test suites into "
    "Jenkins CI/CD pipelines, enabling test execution on every build and "
    "reducing production defect leakage by roughly 30%. Performed API testing "
    "using Postman and RestAssured to validate REST services, request/response "
    "schemas, and error handling prior to UI test execution. Authored and "
    "reviewed test plans, test cases, and traceability matrices; mentored 2 "
    "junior testers on automation best practices and defect triage. "
    "Collaborated with developers and business analysts in daily stand-ups and "
    "sprint planning to clarify requirements and reduce ambiguous acceptance "
    "criteria."
)
ROLE_2 = (
    "Executed manual functional, smoke, and regression testing for an "
    "e-commerce order management platform across web and mobile (Android/iOS) "
    "channels. Built and expanded an Appium-based mobile automation suite for "
    "critical checkout and payment flows, improving release confidence for "
    "bi-weekly deployments. Logged, tracked, and verified defects in JIRA; "
    "partnered with developers to reproduce and root-cause issues, maintaining "
    "a defect resolution SLA above 90%. Created SQL queries to validate backend "
    "data integrity for order, inventory, and payment modules during system and "
    "integration testing. Participated in UAT coordination with business "
    "stakeholders, documenting sign-off criteria and go-live checklists for "
    "each release."
)
ROLE_3 = (
    "Performed manual testing (functional, UI, cross-browser, and sanity) for "
    "internal HR and payroll web applications used by 5,000+ employees. Wrote "
    "detailed test cases and test scenarios from business requirement documents "
    "and collaborated with the BA team to close requirement gaps. Assisted in "
    "early-stage adoption of Selenium for smoke test automation, reducing "
    "manual smoke-test effort by roughly 40%. Reported bugs with clear repro "
    "steps, severity, and priority in HP ALM, maintaining an average defect "
    "rejection rate below 5%."
)
SUMMARY = (
    "Detail-oriented Software Test Engineer with 6+ years of experience across "
    "manual, functional, regression, API, and automation testing for web and "
    "mobile applications in the BFSI and e-commerce domains. Skilled in "
    "building automation frameworks using Selenium WebDriver, Java, and TestNG, "
    "integrating tests into CI/CD pipelines, and driving quality throughout the "
    "Agile SDLC. Strong background in test planning, defect management, API "
    "testing with Postman/RestAssured, and cross-functional collaboration with "
    "developers, product owners, and business stakeholders to deliver "
    "high-quality, on-time releases."
)

SKILLS = (
    "Functional", "Regression", "Smoke", "Sanity", "Integration", "System",
    "UAT", "API", "Cross-browser", "Mobile", "Performance (basic)",
    "Database Testing", "Selenium WebDriver", "TestNG", "JUnit",
    "Cucumber (BDD)", "Appium", "Postman", "RestAssured", "Java",
    "Python (basic)", "SQL", "Jenkins", "Git/GitHub", "Maven", "Docker (basic)",
    "JIRA", "Zephyr", "TestRail", "HP ALM/Quality Center", "Azure DevOps",
    "Agile/Scrum", "Waterfall", "STLC", "SDLC", "Test-Driven Development (TDD)",
    "MySQL", "Oracle SQL Developer", "MS SQL Server",
)


def _extraction(**role_overrides) -> dict:
    """The shape the model really produces for this resume."""
    first_role = {
        "title_raw": "Senior QA Engineer",
        # Named on its own line in the resume, above the title, so the model does
        # not quote it inside this role's source_evidence. This is the exact
        # claim that used to be rejected.
        "employer_raw": "Infotech Solutions Pvt. Ltd.",
        "location_raw": "Pune, India",
        "start_date": "2022-06",
        "end_date": "present",
        "is_current": True,
        "description": ROLE_1,
        "source_evidence": [
            "Senior QA Engineer  |  Pune, India",
            "Jun 2022 - Present",
        ],
    }
    first_role.update(role_overrides)
    return {
        "contract_version": RUNTIME_EXTRACTION_CONTRACT,
        "work_history": [
            first_role,
            {
                "title_raw": "QA Engineer",
                "employer_raw": "NextGen Software Systems",
                "location_raw": "Pune, India",
                "start_date": "2020-08",
                "end_date": "2022-05",
                "description": ROLE_2,
                "source_evidence": [
                    "QA Engineer  |  Pune, India",
                    "Aug 2020 - May 2022",
                ],
            },
            {
                "title_raw": "Associate QA Engineer / Software Tester",
                "employer_raw": "BrightWave Technologies",
                "location_raw": "Pune, India",
                "start_date": "2018-07",
                "end_date": "2020-07",
                "description": ROLE_3,
                "source_evidence": [
                    "Associate QA Engineer / Software Tester  |  Pune, India",
                    "Jul 2018 - Jul 2020",
                ],
            },
        ],
        "education": [
            {
                "institution_raw": "Savitribai Phule Pune University",
                "field": "Computer Science",
                "start_year": 2014,
                "end_year": 2018,
                "source_evidence": [
                    "Bachelor of Engineering in Computer Science  |  "
                    "Savitribai Phule Pune University  |  2014 - 2018"
                ],
            }
        ],
        "skills": [
            {"skill_raw": s, "context_snippets": [s], "source_evidence": [s]}
            for s in SKILLS
        ],
        "achievements": [
            {"description": t, "in_role_sequence": 1, "source_evidence": [t]}
            for t in (
                "cutting regression cycle time from 5 days to under 1 day",
                "reducing production defect leakage by roughly 30%",
            )
        ],
        "certifications": [
            {
                "name": "ISTQB Certified Tester - Foundation Level (CTFL)",
                "issuer": "ISTQB",
                "year": None,
                "source_evidence": [
                    "ISTQB Certified Tester - Foundation Level (CTFL)"
                ],
            },
            {
                # The resume does not say who issues this one, so the model
                # emits an explicit null rather than omitting the key.
                "name": "Certified Agile Tester Fundamentals",
                "issuer": None,
                "year": None,
                "source_evidence": ["Certified Agile Tester Fundamentals"],
            },
        ],
        "additional_evidence": [
            {
                # None of these categories were in the original enum.
                "category": "contact",
                "text": "Pune, Maharashtra, India  |  +91 98765 43210  |  "
                        "vrushali.dhurpate@email.com",
                "details": {"phone": "+91 98765 43210"},
                "source_evidence": [
                    "Pune, Maharashtra, India  |  +91 98765 43210  |  "
                    "vrushali.dhurpate@email.com"
                ],
            },
            {
                "category": "portfolio",
                "text": "linkedin.com/in/vrushalidhurpate",
                "details": {},
                "source_evidence": ["linkedin.com/in/vrushalidhurpate"],
            },
            {
                "category": "portfolio",
                "text": "github.com/vrushali-d",
                "details": {},
                "source_evidence": ["github.com/vrushali-d"],
            },
            {
                "category": "professional_summary",
                "text": SUMMARY,
                "details": {},
                "source_evidence": [SUMMARY],
            },
        ],
    }


def _run(extraction: dict) -> tuple[dict, dict]:
    normalized = _normalize_extraction(extraction)
    return (
        validate_extraction_contract(normalized),
        correlate_extraction_to_cv(RESUME, normalized, allow_legacy_import=False),
    )


# -- Acceptance --------------------------------------------------------------


def test_a_real_resume_clears_every_gate():
    contract, provenance = _run(_extraction())

    assert contract["passed"], contract["errors"]
    assert provenance["completeness"]["passed"], provenance["completeness"]
    assert provenance["passed"], provenance["unsupported_claims"]


def test_known_summary_category_alias_is_not_collapsed_to_other():
    normalized = _normalize_extraction(_extraction(), RESUME)

    summary = next(
        item
        for item in normalized["additional_evidence"]
        if item["text"] == SUMMARY
    )
    assert summary["category"] == "summary"


def test_explicit_summary_and_interests_sections_survive_model_omission():
    extraction = {
        "contract_version": RUNTIME_EXTRACTION_CONTRACT,
        "work_history": [],
        "education": [],
        "skills": [],
        "achievements": [],
        "certifications": [],
        # This is the shape observed in production: the model preserved bare
        # headings as miscellaneous facts and omitted both section bodies.
        "additional_evidence": [
            {
                "category": "other",
                "text": heading,
                "details": {},
                "source_evidence": [heading],
            }
            for heading in ("SUMMARY", "SKILLS", "EDUCATION", "CERTIFICATIONS")
        ] + [{
            "category": "summary",
            "text": "Senior Backend Engineer with 7 years",
            "details": {"seniority": "Senior"},
            "source_evidence": ["Senior Backend Engineer with 7 years"],
        }, {
            "category": "interest",
            "text": "Platform Engineer",
            "details": {},
            "source_evidence": ["Platform Engineer"],
        }],
    }

    recovered = _recover_named_resume_sections(
        _normalize_extraction(extraction, BACKEND_RESUME),
        BACKEND_RESUME,
    )
    correlation = correlate_extraction_to_cv(
        BACKEND_RESUME,
        recovered,
        allow_legacy_import=False,
    )
    recovered, final_correlation, _ = _preserve_uncovered_source(
        BACKEND_RESUME,
        recovered,
        correlation,
        _uncovered_source_lines(BACKEND_RESUME, correlation),
    )
    evidence = recovered["additional_evidence"]
    summaries = [item for item in evidence if item["category"] == "summary"]
    assert len(summaries) == 1
    summary = summaries[0]
    interests = next(item for item in evidence if item["category"] == "interest")

    assert summary["text"].startswith("Senior Backend Engineer with 7 years")
    assert summary["details"] == {}
    assert "Platform Engineer" in interests["text"]
    assert any(
        item.get("category") == "interest"
        and item.get("text") == "Platform Engineer"
        for item in evidence
    )
    assert quote_found_in_source(BACKEND_RESUME, summary["text"])
    assert quote_found_in_source(BACKEND_RESUME, interests["text"])
    assert final_correlation["passed"], final_correlation
    assert not {
        str(item.get("text") or "").strip().casefold()
        for item in evidence
        if isinstance(item, dict)
    }.intersection({"summary", "skills", "education", "certifications"})


def test_structural_headings_are_not_candidate_facts_or_salvage_units():
    resume = (
        "Jane Doe\n"
        "SUMMARY\n"
        "Reliable engineer who builds production APIs.\n"
        "SKILLS:\n"
        "Python\n"
    )
    extraction = {
        "contract_version": RUNTIME_EXTRACTION_CONTRACT,
        "work_history": [],
        "education": [],
        "skills": [{
            "skill_raw": "Python",
            "source_evidence": ["Python"],
        }],
        "achievements": [],
        "certifications": [],
        "additional_evidence": [{
            "category": "summary",
            "text": "Reliable engineer who builds production APIs.",
            "details": {},
            "source_evidence": [
                "Reliable engineer who builds production APIs."
            ],
        }],
    }

    correlation = correlate_extraction_to_cv(
        resume,
        extraction,
        allow_legacy_import=False,
    )
    completeness = correlation["completeness"]

    assert completeness["source_units"] == 3
    assert not {"SUMMARY", "SKILLS:"}.intersection(
        completeness["uncovered_units"]
    )
    assert not {"SUMMARY", "SKILLS:"}.intersection(
        _uncovered_source_lines(resume, correlation)
    )


def test_heading_artifacts_are_cleaned_without_a_summary_or_interests_section():
    resume = (
        "EXPERIENCE\nBuilt reliable APIs.\n"
        "PORTFOLIO AND COMMUNITY EVIDENCE\nMaintains an API toolkit.\n"
        "TOOLS AND SKILLS\nPython\n"
    )
    extraction = {
        "contract_version": RUNTIME_EXTRACTION_CONTRACT,
        "work_history": [],
        "education": [],
        "skills": [],
        "achievements": [],
        "certifications": [],
        "additional_evidence": [
            {
                "category": "other",
                "text": heading,
                "details": {},
                "source_evidence": [heading],
            }
            for heading in (
                "EXPERIENCE",
                "PORTFOLIO AND COMMUNITY EVIDENCE",
                "TOOLS AND SKILLS",
            )
        ],
    }

    recovered = _recover_named_resume_sections(extraction, resume)

    assert recovered["additional_evidence"] == []


def test_named_section_recovery_does_not_invent_absent_sections():
    extraction = {
        "contract_version": RUNTIME_EXTRACTION_CONTRACT,
        "work_history": [],
        "education": [],
        "skills": [],
        "achievements": [],
        "certifications": [],
        "additional_evidence": [],
    }

    recovered = _recover_named_resume_sections(
        extraction,
        "Ananya Rao\nSenior Backend Engineer\nBuilt reliable APIs.",
    )

    assert recovered == extraction


def test_an_employer_named_outside_the_quoted_evidence_is_still_grounded():
    """The exact production failure: in the resume, not in this record's quotes."""
    _, provenance = _run(_extraction())

    assert provenance["claims_unsupported"] == 0
    assert provenance["claims_supported"] == provenance["claims_total"]


# -- Guarantees that must survive the loosening ------------------------------


@pytest.mark.parametrize(
    ("field", "invented"),
    [
        ("employer_raw", "Acme Fabrications Inc."),
        ("title_raw", "Chief Vibes Officer"),
        ("location_raw", "Zurich, Switzerland"),
    ],
)
def test_a_literal_absent_from_the_resume_is_still_rejected(field, invented):
    _, provenance = _run(_extraction(**{field: invented}))

    assert not provenance["passed"]
    failed = {
        failure["field"]
        for claim in provenance["unsupported_claims"]
        for failure in claim.get("evidence_failures", [])
    }
    assert field in failed


def test_a_date_is_still_bound_to_the_records_own_evidence():
    """Dates are association-sensitive: presence elsewhere must not vouch for them."""
    _, provenance = _run(_extraction(start_date="1999-01"))

    assert not provenance["passed"]
    failed = {
        failure["field"]
        for claim in provenance["unsupported_claims"]
        for failure in claim.get("evidence_failures", [])
    }
    assert "start_date" in failed


def test_a_year_present_elsewhere_cannot_vouch_for_this_role():
    """2018 is in the resume, but not as this role's start date."""
    _, provenance = _run(_extraction(start_date="2018-01"))

    assert not provenance["passed"]


def test_a_record_with_no_source_evidence_is_still_rejected():
    _, provenance = _run(_extraction(source_evidence=[]))

    assert not provenance["passed"]


def test_losing_the_contact_record_still_fails_completeness():
    """The phone number is a numeric anchor; dropping it must still be caught."""
    extraction = _extraction()
    extraction["additional_evidence"] = []

    _, provenance = _run(extraction)

    assert not provenance["completeness"]["passed"]
    assert "unpreserved_numeric_source_anchors" in (
        provenance["completeness"]["failure_reasons"]
    )


def test_a_summarised_extraction_still_fails_completeness():
    """The anti-summarisation gate is untouched by any of these changes."""
    extraction = _extraction(description="Did some testing.")
    extraction["work_history"] = extraction["work_history"][:1]
    extraction["skills"] = []

    _, provenance = _run(extraction)

    assert not provenance["completeness"]["passed"]


def test_provenance_is_reported_from_a_stored_validation_record():
    """The ingest gate measures how much of a profile is source-backed. Nothing
    read it back, so the page could not say how well grounded a profile was."""
    from career_dna_service.graph.queries import profile as profile_queries

    assert hasattr(profile_queries, "_source_provenance")


@pytest.mark.asyncio
async def test_provenance_is_absent_until_a_resume_has_been_ingested(monkeypatch):
    """An unmeasured profile must return nothing rather than a zero score."""
    from career_dna_service.graph.queries import profile as profile_queries

    assert await profile_queries._source_provenance("p1", None) is None
    assert await profile_queries._source_provenance("p1", "") is None


# -- The production 422 of 2026-09-06 -----------------------------------------


PLACEHOLDER_RESUME = (
    "Vishwas Talule\n"
    "Pune, India | +91 96572 12323 | v@example.test\n"
    "WORK EXPERIENCE & PROJECTS\n"
    "Scrum Master AI Agent | Dec 2025 - Present\n"
    "Designed the overall architecture for an AI-powered Scrum Master agent.\n"
)


def _placeholder_role(**overrides):
    role = {
        "title_raw": "Scrum Master AI Agent",
        # The model reinterprets the title rather than normalising it: nothing
        # in the resume says "AI Engineer".
        "title_canonical": "AI Engineer",
        "title_confidence": 0.75,
        # ...and writes a placeholder where the resume names no employer.
        "employer_raw": "Not specified",
        "location_raw": "Not specified",
        "start_date": "2025-12",
        "end_date": "present",
        "is_current": True,
        "description": (
            "Designed the overall architecture for an AI-powered Scrum Master agent."
        ),
        "source_evidence": [
            "Scrum Master AI Agent | Dec 2025 - Present",
            "Designed the overall architecture for an AI-powered Scrum Master agent.",
        ],
    }
    role.update(overrides)
    return {
        "contract_version": RUNTIME_EXTRACTION_CONTRACT,
        "work_history": [role],
        "education": [], "skills": [], "achievements": [],
        "certifications": [], "additional_evidence": [],
    }


def test_a_placeholder_employer_is_not_a_claim_to_ground():
    """"Not specified" is the model saying a field is absent. Treated as a
    value it reads as a claim, the gate cannot find that string in the resume,
    and eight otherwise-verified roles were rejected over an unnamed employer."""
    from career_dna_service.ingestion.resume_pipeline import _normalize_extraction

    normalized = _normalize_extraction(_placeholder_role(), PLACEHOLDER_RESUME)
    role = normalized["work_history"][0]

    assert "employer_raw" not in role
    assert "location_raw" not in role
    # The real facts are untouched.
    assert role["title_raw"] == "Scrum Master AI Agent"
    assert role["source_evidence"]


def test_a_reinterpreted_title_is_dropped_and_the_role_survives():
    """title_canonical "AI Engineer" is not derived from "Scrum Master AI
    Agent", so it must go - but the role itself is grounded and must stay."""
    from career_dna_service.ingestion.resume_pipeline import (
        _normalize_extraction, _quarantine_unsupported_records,
    )

    normalized = _normalize_extraction(_placeholder_role(), PLACEHOLDER_RESUME)
    correlation = correlate_extraction_to_cv(
        PLACEHOLDER_RESUME, normalized, allow_legacy_import=False
    )
    survivor, report, dropped = _quarantine_unsupported_records(
        PLACEHOLDER_RESUME, normalized, correlation
    )

    assert report["recheck"]["claims_unsupported"] == 0
    assert survivor["work_history"], "the role itself must survive"
    assert survivor["work_history"][0].get("title_canonical") is None
    assert dropped == ["$.work_history[0] (title_canonical)"]


def test_quarantine_iterates_rather_than_repeating_its_first_pass():
    """Each pass must act on what the recheck found. Feeding the original list
    back in re-dropped fields already gone and never reached the failure that
    dropping them exposed - which is why one placeholder could not be
    recovered from, and why every record appeared three times in the
    diagnostics."""
    from career_dna_service.ingestion.resume_pipeline import (
        _normalize_extraction, _quarantine_unsupported_records,
    )

    normalized = _normalize_extraction(_placeholder_role(), PLACEHOLDER_RESUME)
    correlation = correlate_extraction_to_cv(
        PLACEHOLDER_RESUME, normalized, allow_legacy_import=False
    )
    _, _, dropped = _quarantine_unsupported_records(
        PLACEHOLDER_RESUME, normalized, correlation
    )

    assert len(dropped) == len(set(dropped)), f"passes repeated: {dropped}"


# -- Numeric anchors: the "Skyword 360" case ----------------------------------


NUMERIC_RESUME = (
    "Vishwas Talule\n"
    "Skyword 360 - Content Marketing Platform (Client: Skyword)\n"
    "Architected the system to support execution of more than 30,000 containers.\n"
)


def _numeric_extraction(title):
    return {
        "contract_version": RUNTIME_EXTRACTION_CONTRACT,
        "work_history": [{
            "title_raw": title,
            "employer_raw": "Skyword",
            "description": (
                "Architected the system to support execution of more than "
                "30,000 containers."
            ),
            "source_evidence": [
                "Skyword 360 - Content Marketing Platform (Client: Skyword)",
                "Architected the system to support execution of more than 30,000 containers.",
            ],
        }],
        "education": [], "skills": [], "achievements": [],
        "certifications": [], "additional_evidence": [],
    }


def test_a_number_the_model_quoted_but_did_not_restate_still_counts():
    """"360" lives inside a product name. Requiring it in a claim value made
    acceptance a coin flip: the same resume passed when the model kept
    "Skyword 360" in the title and failed when it shortened it."""
    provenance = correlate_extraction_to_cv(
        NUMERIC_RESUME, _numeric_extraction("Software Engineer"),
        allow_legacy_import=False,
    )
    completeness = provenance["completeness"]

    assert completeness["numeric_anchor_coverage"] == 1.0
    assert "unpreserved_numeric_source_anchors" not in completeness["failure_reasons"]


def test_the_same_resume_passes_whether_or_not_the_title_keeps_the_number():
    """Acceptance must not depend on a wording choice the model makes freshly
    on every run."""
    kept = correlate_extraction_to_cv(
        NUMERIC_RESUME, _numeric_extraction("Software Engineer - Skyword 360"),
        allow_legacy_import=False,
    )["completeness"]["numeric_anchor_coverage"]
    dropped = correlate_extraction_to_cv(
        NUMERIC_RESUME, _numeric_extraction("Software Engineer"),
        allow_legacy_import=False,
    )["completeness"]["numeric_anchor_coverage"]

    assert kept == dropped == 1.0


def test_an_invented_number_is_not_rescued_by_an_invented_quote():
    """A quote is checked against the resume before it can satisfy an anchor."""
    extraction = _numeric_extraction("Software Engineer")
    extraction["work_history"][0]["source_evidence"] = [
        "Delivered 99 projects worth 250 crore",  # nowhere in the resume
    ]
    provenance = correlate_extraction_to_cv(
        NUMERIC_RESUME, extraction, allow_legacy_import=False
    )

    assert provenance["completeness"]["numeric_anchor_coverage"] < 1.0


def test_evidence_never_inflates_the_anti_summarisation_measures():
    """Token and unit coverage must keep ignoring evidence. Folding it in would
    push both to ~100% for free, because evidence is verbatim resume text - and
    that is the whole gate against a model attaching the document to one sparse
    record."""
    thin = {
        "contract_version": RUNTIME_EXTRACTION_CONTRACT,
        "work_history": [{
            "title_raw": "Engineer",
            "employer_raw": "Skyword",
            "source_evidence": [
                "Skyword 360 - Content Marketing Platform (Client: Skyword)",
                "Architected the system to support execution of more than 30,000 containers.",
            ],
        }],
        "education": [], "skills": [], "achievements": [],
        "certifications": [], "additional_evidence": [],
    }
    completeness = correlate_extraction_to_cv(
        NUMERIC_RESUME, thin, allow_legacy_import=False
    )["completeness"]

    assert completeness["source_token_coverage"] < 0.9, (
        "evidence leaked into token coverage"
    )
