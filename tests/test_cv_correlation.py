from __future__ import annotations

import json
from pathlib import Path

from career_dna_service.validation.cv_correlation import (
    correlate_cv_to_career_dna,
    correlate_extraction_to_cv,
)


FIXTURE_DIR = Path(__file__).parent / "fixtures"


def _load_backend_expected() -> dict:
    return json.loads((FIXTURE_DIR / "career_dna" / "backend_engineer_expected.json").read_text())


def _backend_profile() -> dict:
    return {
        "person_id": "golden-backend",
        "roles": [
            {
                "title": "Senior Backend Engineer",
                "title_canonical": "Senior Backend Engineer",
                "company": "FinGrid",
                "employer": "FinGrid",
                "is_current": True,
            }
        ],
        "skills": [
            {"name": "Python"},
            {"name": "FastAPI"},
            {"name": "SQL"},
            {"name": "Redis"},
            {"name": "Docker"},
            {"name": "Neo4j"},
        ],
        "achievements": [
            {
                "description": "Improved API latency by 38%.",
                "metric": "38%",
                "metric_type": "percentage",
                "metric_value": 38,
                "metric_unit": "%",
            }
        ],
        "education": [
            {
                "institution": "National Institute of Technology",
                "degree": "bachelor",
                "degree_aliases": ["B.Tech"],
                "field": "Computer Science",
                "year": "2017",
            }
        ],
        "certifications": [
            {
                "name": "AWS Certified Solutions Architect",
                "issuer": "Amazon Web Services",
                "year": 2022,
            }
        ],
        "additional_evidence": [],
    }


def test_cv_correlation_passes_for_golden_backend_resume_and_profile():
    resume = (FIXTURE_DIR / "resumes" / "backend_engineer.txt").read_text()
    report = (
        "Current: Senior Backend Engineer at FinGrid | "
        "Skills: Python, FastAPI, SQL, Redis, Docker, Neo4j | "
        "Achievements: Improved API latency by 38% | "
        "Education: B.Tech in Computer Science from National Institute of "
        "Technology (2017) | "
        "Certifications: AWS Certified Solutions Architect by Amazon Web Services (2022)"
    )

    result = correlate_cv_to_career_dna(
        resume_text=resume,
        profile=_backend_profile(),
        expected_facts=_load_backend_expected(),
        report_text=report,
    )

    assert result["passed"] is True
    assert result["coverage"] == 100
    assert result["profile_coverage"] == 100
    assert result["report_coverage"] == 100
    assert result["metric_preservation"] == "passed"
    assert result["unsupported_claims"] == []
    assert result["missing_critical_facts"] == []


def test_cv_correlation_fails_when_report_invents_unsupported_claim():
    resume = (FIXTURE_DIR / "resumes" / "backend_engineer.txt").read_text()
    report = "Strong backend profile with Kubernetes and people management experience."

    result = correlate_cv_to_career_dna(
        resume_text=resume,
        profile=_backend_profile(),
        expected_facts=_load_backend_expected(),
        report_text=report,
    )

    assert result["passed"] is False
    assert set(result["unsupported_claims"]) == {"Kubernetes", "people management"}


def test_cv_correlation_fails_when_metric_is_lost_from_profile_and_report():
    resume = (FIXTURE_DIR / "resumes" / "backend_engineer.txt").read_text()
    profile = _backend_profile()
    profile["achievements"][0]["description"] = "Improved API latency."
    profile["achievements"][0].pop("metric")
    profile["achievements"][0].pop("metric_value")
    profile["achievements"][0].pop("metric_unit")

    result = correlate_cv_to_career_dna(
        resume_text=resume,
        profile=profile,
        expected_facts=_load_backend_expected(),
        report_text="Current: Senior Backend Engineer at FinGrid.",
    )

    assert result["passed"] is False
    assert result["metric_preservation"] == "failed"
    assert any(item["label"] == "38%" for item in result["missing_critical_facts"])
    assert result["profile_metric_preservation"] == "failed"
    assert result["report_metric_preservation"] == "failed"


def test_cv_correlation_fails_when_echoed_cv_hides_an_empty_profile():
    resume = (FIXTURE_DIR / "resumes" / "backend_engineer.txt").read_text()

    result = correlate_cv_to_career_dna(
        resume_text=resume,
        profile={},
        expected_facts=_load_backend_expected(),
        report_text=resume,
    )

    assert result["passed"] is False
    assert result["profile_coverage"] == 0
    assert result["report_coverage"] == 100
    assert result["coverage"] == 0
    assert len(result["missing_profile_facts"]) == result["checks_total"]
    assert result["missing_report_facts"] == []
    assert all(item["missing_from"] == ["profile"] for item in result["missing_facts"])


def test_cv_correlation_fails_when_profile_is_complete_but_report_omits_evidence():
    resume = (FIXTURE_DIR / "resumes" / "backend_engineer.txt").read_text()

    result = correlate_cv_to_career_dna(
        resume_text=resume,
        profile=_backend_profile(),
        expected_facts=_load_backend_expected(),
        report_text="Senior Backend Engineer at FinGrid.",
    )

    assert result["passed"] is False
    assert result["profile_coverage"] == 100
    assert result["report_coverage"] < 100
    assert result["missing_profile_facts"] == []
    assert any(item["type"] == "skill" for item in result["missing_report_facts"])
    assert all("report" in item["missing_from"] for item in result["missing_facts"])


def test_cv_correlation_reports_unsupported_claims_by_output_surface():
    resume = (FIXTURE_DIR / "resumes" / "backend_engineer.txt").read_text()
    profile = _backend_profile()
    profile["additional_evidence"] = [{"text": "Managed Kubernetes clusters."}]

    result = correlate_cv_to_career_dna(
        resume_text=resume,
        profile=profile,
        expected_facts=_load_backend_expected(),
        report_text=resume + " Led people management programs.",
    )

    assert result["passed"] is False
    assert result["unsupported_profile_claims"] == ["Kubernetes"]
    assert result["unsupported_report_claims"] == ["people management"]
    assert result["unsupported_claims"] == ["Kubernetes", "people management"]


def test_cv_correlation_requires_related_terms_in_the_same_profile_record():
    resume = "Senior Backend Engineer at FinGrid."
    profile = {
        "roles": [
            {"title": "Senior Backend Engineer", "company": "Other Company"},
            {"title": "Product Manager", "company": "FinGrid"},
        ],
    }
    expected = {
        "roles": [{"title": "Senior Backend Engineer", "company": "FinGrid"}],
    }

    result = correlate_cv_to_career_dna(
        resume_text=resume,
        profile=profile,
        expected_facts=expected,
        report_text=resume,
    )

    assert result["passed"] is False
    assert result["profile_coverage"] == 0
    assert result["report_coverage"] == 100
    assert result["missing_facts"][0]["missing_from"] == ["profile"]


def test_additional_evidence_uses_source_text_not_pipeline_reason_metadata():
    evidence_text = "Maintains an open-source compiler used by the platform team."
    result = correlate_cv_to_career_dna(
        resume_text=evidence_text,
        profile={
            "additional_evidence": [{
                "text": evidence_text,
                "reason": "different_pipeline_reason",
            }],
        },
        expected_facts={
            "additional_evidence": [{
                "text": evidence_text,
                "reason": "unmapped_resume_section",
            }],
        },
        report_text=evidence_text,
    )

    assert result["passed"] is True
    assert result["source_missing"] == []
    assert result["profile_coverage"] == 100
    assert result["report_coverage"] == 100


def test_additional_evidence_still_requires_its_text_in_the_source_cv():
    evidence_text = "Maintains an open-source compiler used by the platform team."
    result = correlate_cv_to_career_dna(
        resume_text="Additional details were classified as unmapped_resume_section.",
        profile={"additional_evidence": [{"text": evidence_text}]},
        expected_facts={
            "additional_evidence": [{
                "text": evidence_text,
                "reason": "unmapped_resume_section",
            }],
        },
        report_text=evidence_text,
    )

    assert result["passed"] is False
    assert [item["type"] for item in result["source_missing"]] == [
        "additional_evidence"
    ]


def test_term_matching_does_not_treat_nosql_as_sql():
    result = correlate_cv_to_career_dna(
        resume_text="Built NoSQL data stores.",
        profile={"skills": [{"name": "NoSQL"}]},
        expected_facts={"skills": ["SQL"]},
        report_text="Skills include NoSQL.",
    )

    assert result["passed"] is False
    assert result["profile_coverage"] == 0
    assert result["report_coverage"] == 0
    assert [item["label"] for item in result["source_missing"]] == ["SQL"]


def test_term_matching_does_not_treat_138_percent_as_38_percent():
    result = correlate_cv_to_career_dna(
        resume_text="Improved throughput by 138%.",
        profile={"achievements": [{"description": "Improved throughput by 138%."}]},
        expected_facts={
            "achievements": [{"description_terms": [], "metric": "38%"}],
        },
        report_text="Improved throughput by 138%.",
    )

    assert result["passed"] is False
    assert result["metric_preservation"] == "failed"
    assert [item["label"] for item in result["source_missing"]] == ["38%"]


def test_term_matching_preserves_phrases_and_punctuation():
    resume = "Built C++ services for SQL-heavy A/B testing and improved latency by 38%."
    profile = {
        "skills": [
            {"name": "C++"},
            {"name": "SQL-heavy systems"},
            {"name": "A/B testing"},
        ],
        "achievements": [{"description": "Improved latency by 38%."}],
    }
    expected = {
        "skills": ["C++", "SQL-heavy", "A/B testing"],
        "achievements": [{"description_terms": [], "metric": "38%"}],
    }

    result = correlate_cv_to_career_dna(
        resume_text=resume,
        profile=profile,
        expected_facts=expected,
        report_text=resume,
    )

    assert result["passed"] is True
    assert result["coverage"] == 100


def test_unsupported_claim_matching_is_token_aware():
    result = correlate_cv_to_career_dna(
        resume_text="No expected facts.",
        profile={},
        expected_facts={"unsupported_claims": ["SQL", "38%"]},
        report_text="Worked with NoSQL and delivered 138% growth.",
    )

    assert result["passed"] is True
    assert result["unsupported_claims"] == []


def test_v2_provenance_rejects_invented_database_and_revenue_metric():
    database_evidence = "Built a PostgreSQL customer database."
    revenue_evidence = "Increased annual revenue by 90%."
    resume_text = f"{database_evidence}\n{revenue_evidence}"
    extraction = {
        "contract_version": "resume_extraction.v2",
        "work_history": [],
        "education": [],
        "skills": [],
        "achievements": [{
            "description": "Increased annual revenue by 900%.",
            "metric_type": "percentage",
            "metric_value": 900,
            "metric_unit": "%",
            "context": "annual revenue",
            "in_role_sequence": 1,
            "source_evidence": [revenue_evidence],
        }],
        "certifications": [],
        "additional_evidence": [{
            "category": "project",
            "text": "Built a quantum database for customer analytics.",
            "details": {
                "database": "quantum database",
                "purpose": "customer analytics",
            },
            "source_evidence": [database_evidence],
        }],
    }

    result = correlate_extraction_to_cv(resume_text, extraction)

    assert result["passed"] is False
    assert result["claims_unsupported"] == 2
    failures = {
        claim["path"]: {
            failure.get("field")
            for failure in claim["evidence_failures"]
            if failure["reason"] == "claim_anchor_not_in_source_evidence"
        }
        for claim in result["unsupported_claims"]
    }
    assert {"description", "metric_value"} <= failures["$.achievements[0]"]
    assert {"text", "details.database"} <= failures[
        "$.additional_evidence[0]"
    ]


def test_v2_provenance_rejects_unsupported_role_fields_dates_and_gpa():
    role_evidence = (
        "Data Engineer at Acme Corp, full-time from January 2021 to June 2023 "
        "in Pune. Built payment APIs."
    )
    education_evidence = (
        "Example University | Bachelor of Science in Computer Science | "
        "2017 to 2021 | GPA 8.1."
    )
    extraction = {
        "contract_version": "resume_extraction.v2",
        "work_history": [{
            "title_raw": "Data Engineer",
            "employer_raw": "Acme Corp",
            "start_date": "2020-01",
            "end_date": "2024-06",
            "is_current": False,
            "employment_type": "full_time",
            "location_raw": "Remote",
            "description": "Built a quantum payments database.",
            "source_evidence": [role_evidence],
        }],
        "education": [{
            "institution_raw": "Example University",
            "degree_type": "bachelor",
            "field": "Computer Science",
            "start_year": 2017,
            "end_year": 2021,
            "gpa": 9.9,
            "source_evidence": [education_evidence],
        }],
        "skills": [],
        "achievements": [],
        "certifications": [],
        "additional_evidence": [],
    }

    result = correlate_extraction_to_cv(
        f"{role_evidence}\n{education_evidence}",
        extraction,
    )

    failures = {
        claim["path"]: {
            failure.get("field")
            for failure in claim["evidence_failures"]
            if failure["reason"] == "claim_anchor_not_in_source_evidence"
        }
        for claim in result["unsupported_claims"]
    }
    assert result["passed"] is False
    assert {"start_date", "end_date", "location_raw", "description"} <= failures[
        "$.work_history[0]"
    ]
    assert "gpa" in failures["$.education[0]"]


def test_v2_provenance_accepts_exact_evidence_for_every_material_field():
    role_evidence = (
        "Senior Data Engineer at Acme Corp | full-time | March 2021 to "
        "June 2024 | Bengaluru | Built a PostgreSQL revenue warehouse."
    )
    education_evidence = (
        "Example University | Master of Science in Computer Science | "
        "2019 to 2021 | GPA 9.1 | Distinction."
    )
    skill_evidence = "Python | 5 years | Built batch pipelines."
    achievement_evidence = "Increased annual revenue by 90%."
    certification_evidence = "Cloud Architect | Example Cloud | 2022."
    project_evidence = (
        "Revenue Ledger uses PostgreSQL at https://example.test/revenue-ledger."
    )
    resume_text = "\n".join((
        role_evidence,
        education_evidence,
        skill_evidence,
        achievement_evidence,
        certification_evidence,
        project_evidence,
    ))
    extraction = {
        "contract_version": "resume_extraction.v2",
        "work_history": [{
            "title_raw": "Senior Data Engineer",
            "title_canonical": "Senior Data Engineer",
            "title_confidence": 0.98,
            "employer_raw": "Acme Corp",
            "employer_canonical": "Acme Corporation",
            "employer_confidence": 0.94,
            "start_date": "2021-03",
            "end_date": "2024-06",
            "is_current": False,
            "employment_type": "full_time",
            "location_raw": "Bengaluru",
            "description": "Built a PostgreSQL revenue warehouse.",
            "source_evidence": [role_evidence],
        }],
        "education": [{
            "institution_raw": "Example University",
            "institution_canonical": "Example University",
            "degree_type": "master",
            "field": "Computer Science",
            "start_year": 2019,
            "end_year": 2021,
            "gpa": 9.1,
            "honors": "Distinction",
            "source_evidence": [education_evidence],
        }],
        "skills": [{
            "skill_raw": "Python",
            "canonical_confidence": 0.99,
            "proficiency_inferred": 0.9,
            "proficiency_confidence": 0.8,
            "years_mentioned": 5,
            "context_snippets": ["Built batch pipelines."],
            "source_evidence": [skill_evidence],
        }],
        "achievements": [{
            "description": "Increased annual revenue by 90%.",
            "metric_type": "percentage",
            "metric_value": 90,
            "metric_unit": "%",
            "context": "annual revenue",
            "in_role_sequence": 1,
            "source_evidence": [achievement_evidence],
        }],
        "certifications": [{
            "name": "Cloud Architect",
            "issuer": "Example Cloud",
            "year": 2022,
            "source_evidence": [certification_evidence],
        }],
        "additional_evidence": [{
            "category": "project",
            "text": "Revenue Ledger uses PostgreSQL",
            "details": {
                "name": "Revenue Ledger",
                "database": "PostgreSQL",
                "url": "https://example.test/revenue-ledger",
            },
            "source_evidence": [project_evidence],
        }],
    }

    result = correlate_extraction_to_cv(resume_text, extraction)

    assert result["passed"] is True
    assert result["status"] == "passed"
    assert result["claims_supported"] == 6
    assert result["claims_unsupported"] == 0


def test_versionless_extraction_requires_explicit_legacy_import_mode():
    extraction = {"skills": [{"skill_raw": "Python"}]}

    strict = correlate_extraction_to_cv("Python", extraction)
    legacy = correlate_extraction_to_cv(
        "Python",
        extraction,
        allow_legacy_import=True,
    )

    assert strict["passed"] is False
    assert strict["mode"] == "strict"
    assert strict["unsupported_claims"][0]["reason"] == "missing_contract_version"
    assert legacy["passed"] is True
    assert legacy["status"] == "legacy_unverified"
    assert legacy["mode"] == "legacy_import"

    forged_legacy = correlate_extraction_to_cv(
        "Senior Engineer",
        {"work_history": [{
            "title_raw": "Senior Engineer",
            "title_canonical": "Chief Executive Officer",
        }]},
        allow_legacy_import=True,
    )
    assert forged_legacy["passed"] is False
    assert forged_legacy["unsupported_claims"][0]["reason"] == (
        "invalid_canonical_identity"
    )


def test_substantive_source_rejects_empty_and_materially_incomplete_extraction():
    empty = {
        "contract_version": "resume_extraction.v2",
        "work_history": [],
        "education": [],
        "skills": [],
        "achievements": [],
        "certifications": [],
        "additional_evidence": [],
    }
    unusual_source = (
        "Quenched niobium resonators for cryogenic measurements.\n"
        "Authored the Helios migration utility for 25 client teams.\n"
        "Spanish: professional working proficiency."
    )

    empty_result = correlate_extraction_to_cv(unusual_source, empty)

    incomplete = dict(empty)
    incomplete["additional_evidence"] = [{
        "category": "other",
        "text": "Quenched niobium resonators for cryogenic measurements.",
        "details": {},
        "source_evidence": [
            "Quenched niobium resonators for cryogenic measurements."
        ],
    }]
    incomplete_result = correlate_extraction_to_cv(unusual_source, incomplete)

    catch_all = dict(empty)
    catch_all["additional_evidence"] = [{
        "category": "other",
        "text": unusual_source,
        "details": {},
        "source_evidence": [unusual_source],
    }]
    catch_all_result = correlate_extraction_to_cv(unusual_source, catch_all)

    assert empty_result["passed"] is False
    assert empty_result["claims_unsupported"] == 0
    assert empty_result["completeness"]["failure_reasons"] == [
        "no_material_records",
        "no_source_facts",
        "insufficient_source_token_coverage",
        "insufficient_source_unit_coverage",
        "unpreserved_numeric_source_anchors",
    ]
    assert incomplete_result["claims_supported"] == 1
    assert incomplete_result["passed"] is False
    assert incomplete_result["completeness"]["method"] == (
        "dynamic_reverse_source_coverage"
    )
    assert "unpreserved_numeric_source_anchors" in incomplete_result[
        "completeness"
    ]["failure_reasons"]
    assert catch_all_result["passed"] is False
    assert catch_all_result["completeness"]["source_token_coverage"] == 1.0
    assert catch_all_result["completeness"]["failure_reasons"] == [
        "overbroad_catch_all_source_fact"
    ]


def test_source_completeness_rejects_omitting_two_of_five_substantive_units():
    units = [
        "Designed the Atlas migration utility.",
        "Mentored the reliability engineering guild.",
        "Published a guide to incident response.",
        "Volunteered with the community coding program.",
        "Maintained the open source Signal Map project.",
    ]
    extraction = {
        "contract_version": "resume_extraction.v2",
        "work_history": [],
        "education": [],
        "skills": [],
        "achievements": [],
        "certifications": [],
        "additional_evidence": [
            {
                "category": "other",
                "text": unit,
                "details": {},
                "source_evidence": [unit],
            }
            for unit in units[:3]
        ],
    }

    result = correlate_extraction_to_cv("\n".join(units), extraction)

    assert result["passed"] is False
    assert result["claims_unsupported"] == 0
    assert result["completeness"]["source_unit_coverage"] == 0.6
    assert result["completeness"]["source_token_coverage"] < 0.8
    assert "insufficient_source_unit_coverage" in result[
        "completeness"
    ]["failure_reasons"]


def test_canonical_identity_substitution_is_rejected_for_every_identity_surface():
    role_evidence = "Staff Software Engineer at Northwind Labs."
    education_evidence = "Riverdale Institute."
    extraction = {
        "contract_version": "resume_extraction.v2",
        "work_history": [{
            "title_raw": "Staff Software Engineer",
            "title_canonical": "Chief Executive Officer",
            "employer_raw": "Northwind Labs",
            "employer_canonical": "Google",
            "source_evidence": [role_evidence],
        }],
        "education": [{
            "institution_raw": "Riverdale Institute",
            "institution_canonical": "Massachusetts Institute of Technology",
            "source_evidence": [education_evidence],
        }],
        "skills": [],
        "achievements": [],
        "certifications": [],
        "additional_evidence": [],
    }

    result = correlate_extraction_to_cv(
        f"{role_evidence}\n{education_evidence}",
        extraction,
    )

    failures = {
        failure["field"]
        for claim in result["unsupported_claims"]
        for failure in claim["evidence_failures"]
        if failure["reason"] == "canonical_identity_not_derived_from_source"
    }
    assert result["passed"] is False
    assert result["claims_unsupported"] == 2
    assert failures == {
        "title_canonical",
        "employer_canonical",
        "institution_canonical",
    }
    assert result["derived_claims"] == []


def test_legitimate_canonical_normalization_is_explicitly_derived_not_source_fact():
    role_evidence = "Sr. SWE at Acme Corp."
    education_evidence = "N.I.T. Example."
    extraction = {
        "contract_version": "resume_extraction.v2",
        "work_history": [{
            "title_raw": "Sr. SWE",
            "title_canonical": "Senior Software Engineer",
            "employer_raw": "Acme Corp",
            "employer_canonical": "Acme Corporation",
            "source_evidence": [role_evidence],
        }],
        "education": [{
            "institution_raw": "N.I.T. Example",
            "institution_canonical": "NIT Example",
            "source_evidence": [education_evidence],
        }],
        "skills": [],
        "achievements": [],
        "certifications": [],
        "additional_evidence": [],
    }

    result = correlate_extraction_to_cv(
        f"{role_evidence}\n{education_evidence}",
        extraction,
    )

    assert result["passed"] is True
    assert result["claims_unsupported"] == 0
    assert result["derived_claims_total"] == 3
    assert {claim["normalization"] for claim in result["derived_claims"]} == {
        "abbreviation_expansion",
    }
    assert all(
        claim["provenance"] == "ai_derived_normalization"
        and claim["source_fact"] is False
        and claim["identity_preserved"] is True
        for claim in result["derived_claims"]
    )


# -- Typography must not read as a fabricated claim ----------------------------
#
# A resume read out of a PDF is typeset with en dashes, curly quotes and
# no-break spaces. A model asked to copy an excerpt verbatim returns the ASCII
# forms instead, and comparing those literally made a real line look invented:
# whole roles were quarantined as ungrounded, and every achievement hanging off
# them went with them. One real resume lost five of its eight entries this way,
# which is also why its owner's experience read as two years.


_EN_DASH_RESUME = (
    "WORK EXPERIENCE\n"
    "Skyword 360 – Content Marketing Platform (Client: Skyword)\n"
    "Architected the system to support more than 30,000 containers.\n"
)


def _role(title, evidence, **extra):
    record = {
        "title_raw": title,
        "title_canonical": title,
        "title_confidence": 0.9,
        "source_evidence": [evidence],
    }
    record.update(extra)
    return record


def _extraction(*roles):
    return {
        "contract_version": "resume_extraction.v2",
        "work_history": list(roles),
        "achievements": [],
        "education": [],
        "skills": [],
        "certifications": [],
        "additional_evidence": [],
    }


def test_an_ascii_dash_still_matches_the_resumes_en_dash():
    """The words are the resume's; only the typesetting differs."""
    result = correlate_extraction_to_cv(
        _EN_DASH_RESUME,
        _extraction(_role(
            "Skyword 360 - Content Marketing Platform",
            "Skyword 360 - Content Marketing Platform (Client: Skyword)",
        )),
    )

    assert result["claims_unsupported"] == 0


def test_curly_quotes_and_no_break_spaces_fold_too():
    resume = "Led the client’s migration to AWS.\n"
    result = correlate_extraction_to_cv(
        resume,
        _extraction(_role("Led the client's migration to AWS",
                          "Led the client's migration to AWS")),
    )

    assert result["claims_unsupported"] == 0


def test_folding_does_not_ground_a_claim_the_resume_never_makes():
    """Punctuation is forgiven. Invented content is not."""
    result = correlate_extraction_to_cv(
        _EN_DASH_RESUME,
        _extraction(_role("Chief Revenue Officer - Global",
                          "Chief Revenue Officer - Global")),
    )

    assert result["claims_unsupported"] >= 1


def test_the_fold_preserves_length_so_spans_stay_valid():
    """Callers compare these offsets against 0 and len(text) and store them."""
    from career_dna_service.validation.cv_correlation import _fold_typography

    for original in (_EN_DASH_RESUME, "a–b’c d", "“quoted”"):
        assert len(_fold_typography(original)) == len(original)
